from __future__ import annotations

import base64
import errno
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
from contextlib import contextmanager
from uuid import uuid4

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from agy_cli_manager.watch import get_log_watch_snapshot, remember_session_logs
from agy_cli_manager.quota_policy import (
    normalize_policy as _quota_policy, evaluate as evaluate_quota_policy, timestamp as _quota_timestamp,
)


MANAGED_PROFILE_FILES = (
    "antigravity-cli/antigravity-oauth-token",
)
LOGIN_ARTIFACT_SETS = (
    ("antigravity-cli/antigravity-oauth-token",),
)
EMAIL_PATTERN = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
APPLY_AUTH_EMAIL_PATTERN = re.compile(r"applyAuthResult:\s+email=([^,\s]+)", re.IGNORECASE)
DEFAULT_REFRESH_POLICY_SECONDS = 1800
USAGE_WINDOW_NAMES = ("short", "weekly")
USAGE_FAMILY_NAMES = ("gemini", "other")
DEFAULT_SWITCH_MODE = "auto"
VALID_SWITCH_MODES = ("auto", "manual")
DEFAULT_CREDENTIAL_BACKEND = "auto"
VALID_CREDENTIAL_BACKENDS = ("auto", "file", "secret-service")
DEFAULT_REFRESH_FAILURE_SWITCH_THRESHOLD = 2
DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT = 10.0
DEFAULT_GEMINI_SWITCH_THRESHOLD_PERCENT = DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT
DEFAULT_OTHER_SWITCH_THRESHOLD_PERCENT = DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT
DEFAULT_CANDIDATE_STRATEGY = "balanced"
VALID_CANDIDATE_STRATEGIES = ("balanced", "highest-short", "round-robin")
DEFAULT_FAMILY_FALLBACK_STRATEGY = "same-family-first"
VALID_FAMILY_FALLBACK_STRATEGIES = ("same-family-first", "same-account-first", "strict-family")
DEFAULT_SWITCH_DEDUPE_SECONDS = 15
DEFAULT_SWITCH_HISTORY_LIMIT = 20
# agy talks to the daily Cloud Code backend. The prod host answers quota
# requests too, but reports every bucket as full, so usage never shows up.
CODE_ASSIST_BASE_URL = os.environ.get(
    "AGY_CLI_MANAGER_CODE_ASSIST_BASE_URL",
    "https://daily-cloudcode-pa.googleapis.com",
).rstrip("/")
CODE_ASSIST_USER_AGENT = "antigravity"
CODE_ASSIST_LOAD_PATH = "/v1internal:loadCodeAssist"
CODE_ASSIST_QUOTA_PATH = "/v1internal:retrieveUserQuota"
CODE_ASSIST_QUOTA_SUMMARY_PATH = "/v1internal:retrieveUserQuotaSummary"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"


@dataclass
class ManagerPaths:
    root: Path
    accounts_dir: Path
    state_file: Path
    runtime_dir: Path
    lock_file: Path


@dataclass
class RotationResult:
    previous_active: str | None
    active: str | None
    switched_to: str | None
    marked_bad: bool
    reason: str | None
    cooldown_minutes: int
    outcome: str = "unknown"


@dataclass
class UsageRefreshResult:
    account: str
    source_home: str
    project_id: str | None
    plan_type: str | None
    prompt_credits_available: int | float | None
    prompt_credits_monthly: int | float | None
    short_usage_status: str
    short_usage_value: float | None
    short_reset_at: str | None
    weekly_usage_status: str
    weekly_usage_value: float | None
    weekly_reset_at: str | None
    usage_families: dict
    bucket_count: int


@dataclass
class EnsureActiveResult:
    triggered: bool
    switch_mode: str
    previous_active: str | None
    active: str | None
    switched_to: str | None
    reason: str | None
    cooldown_minutes: int
    required_family: str | None = None


@dataclass(frozen=True)
class QuotaDecision:
    """Cached manager decision before checking standby availability or stopping workers."""
    source: str
    policy: dict | None
    low_readings: dict
    required_family: str | None
    automatic: bool

    @property
    def action(self) -> str:
        if not self.low_readings:
            return "stay"
        return "switch" if self.automatic else "warn"


@dataclass
class RouteResult:
    preferred_family: str
    selected_family: str | None
    previous_active: str | None
    active: str | None
    switched_to: str | None
    fallback_strategy: str
    outcome: str
    recommended_account: str | None = None


def _parse_model_label(value: str) -> dict | None:
    label = value.strip()
    if not label:
        return None
    variant = None
    base = label
    match = re.match(r"^(?P<base>.+?) \((?P<variant>[^()]+)\)$", label)
    if match:
        base = match.group("base").strip()
        variant = match.group("variant").strip()
    provider = None
    family = None
    parts = base.split(None, 1)
    if parts:
        provider = parts[0].strip() or None
    if len(parts) > 1:
        family = parts[1].strip() or None
    return {
        "name": label,
        "provider": provider,
        "family": family,
        "variant": variant,
    }


def default_root() -> Path:
    return Path.home() / ".agy-cli-manager"


def default_live_dir() -> Path:
    env_live_dir = os.getenv("AGY_MANAGER_LIVE_DIR", "").strip()
    if env_live_dir:
        return Path(env_live_dir).expanduser()
    return Path.home() / ".gemini"


def build_paths(root: Path) -> ManagerPaths:
    return ManagerPaths(
        root=root,
        accounts_dir=root / "accounts",
        state_file=root / "state.json",
        runtime_dir=root / "runtime",
        lock_file=root / "manager.lock",
    )


def ensure_layout(paths: ManagerPaths) -> None:
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.accounts_dir.mkdir(parents=True, exist_ok=True)
    paths.runtime_dir.mkdir(parents=True, exist_ok=True)
    if not paths.state_file.exists():
        save_state(
            paths,
            {
                "active": None,
                "accounts": {},
                "live_dir": str(default_live_dir()),
                "credential_backend": DEFAULT_CREDENTIAL_BACKEND,
                "switch_mode": DEFAULT_SWITCH_MODE,
                "switch_policy": _default_switch_policy(),
                "switch_runtime": _default_switch_runtime(),
                "switch_history": [],
            },
        )


@contextmanager
def manager_lock(paths: ManagerPaths, *, blocking: bool = True):
    """Acquire exclusive access, raising BlockingIOError on contention if nonblocking."""
    ensure_layout(paths)
    with paths.lock_file.open("a+", encoding="utf-8") as f:
        if os.name == "nt":
            # msvcrt.locking() requires an existing byte at the current
            # position and locks a byte range rather than the whole file.
            if not f.seek(0, os.SEEK_END):
                f.write("0")
                f.flush()
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if not blocking and exc.errno in (errno.EACCES, errno.EDEADLK):
                    raise BlockingIOError(errno.EAGAIN, "Manager lock is busy") from exc
                raise
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            f.seek(0)
            f.truncate()
            f.write(str(os.getpid()))
            f.flush()
            yield
        finally:
            try:
                f.seek(0)
                if os.name == "nt":
                    # Keep the locked byte present until msvcrt releases it.
                    f.write("0")
                    f.truncate(1)
                    f.flush()
                else:
                    f.truncate()
            finally:
                if os.name == "nt":
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)


OPTIONAL_FEATURES = {
    "dashboard": "Account and proxy dashboards",
    "log-watch": "Quota log monitoring",
    "auto-refresh": "Scheduled usage refresh",
    "relay": "Foreground chat relay",
}


def _feature_flags(state: dict) -> dict[str, bool]:
    # Missing settings retain the existing commands and scheduling behavior.
    raw = state.get("features")
    saved = raw if isinstance(raw, dict) else {}
    return {"accounts": True, **{name: saved.get(name, True) is True for name in OPTIONAL_FEATURES}}


def get_features(paths: ManagerPaths) -> dict[str, bool]:
    return _feature_flags(load_state(paths))


def update_features(paths: ManagerPaths, changes: dict[str, bool]) -> dict[str, bool]:
    """Apply a complete set of requested changes atomically, preserving other settings."""
    for name, enabled in changes.items():
        if name == "accounts":
            raise ValueError("Account management is always enabled.")
        if name not in OPTIONAL_FEATURES or type(enabled) is not bool:
            raise ValueError(f"Invalid feature or setting: {name}")
    with manager_lock(paths):
        state = load_state(paths)
        saved = state.get("features")
        if changes.get("relay") is False:
            _stop_idle_relay_workers(paths, state)
            # A previously queued switch must not execute when relay is
            # enabled again. Preserve the credential and migration journals.
            if state.pop("relay_graceful_pending", None) is not None:
                state["relay_last_switch_stop"] = str(uuid4())
        state["features"] = {**(saved if isinstance(saved, dict) else {}), **changes}
        save_state(paths, state)
        return _feature_flags(state)


def require_feature(state: dict, name: str) -> None:
    if not _feature_flags(state)[name]:
        raise ValueError(f"{name} is disabled. Run agy-cli-manager features enable {name}.")


def load_state(paths: ManagerPaths) -> dict:
    ensure_layout(paths)
    return _read_state(paths)


def _read_state(paths: ManagerPaths) -> dict:
    with paths.state_file.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("active", None)
    data.setdefault("accounts", {})
    data.setdefault("live_dir", str(default_live_dir()))
    data["credential_backend"] = _normalize_credential_backend(data.get("credential_backend"))
    data["switch_mode"] = _normalize_switch_mode(data.get("switch_mode"))
    data["switch_policy"] = _normalize_switch_policy(data.get("switch_policy"))
    data["switch_runtime"] = _normalize_switch_runtime(data.get("switch_runtime"))
    data["switch_history"] = _normalize_switch_history(data.get("switch_history"))
    return data


def save_state(paths: ManagerPaths, state: dict) -> None:
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=paths.state_file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, paths.state_file)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _normalize_switch_mode(value: object) -> str:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in VALID_SWITCH_MODES:
            return normalized
    return DEFAULT_SWITCH_MODE


def _normalize_credential_backend(value: object) -> str:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in VALID_CREDENTIAL_BACKENDS:
            return normalized
    return DEFAULT_CREDENTIAL_BACKEND


def get_switch_mode(state: dict) -> str:
    return _normalize_switch_mode(state.get("switch_mode"))


def _default_switch_policy() -> dict:
    return {
        "short_usage_threshold_percent": DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT,
        "family_thresholds": {
            "gemini": DEFAULT_GEMINI_SWITCH_THRESHOLD_PERCENT,
            "other": DEFAULT_OTHER_SWITCH_THRESHOLD_PERCENT,
        },
        "refresh_failure_threshold": DEFAULT_REFRESH_FAILURE_SWITCH_THRESHOLD,
        "candidate_strategy": DEFAULT_CANDIDATE_STRATEGY,
        "family_fallback_strategy": DEFAULT_FAMILY_FALLBACK_STRATEGY,
    }


def _normalize_candidate_strategy(value: object) -> str:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in VALID_CANDIDATE_STRATEGIES:
            return normalized
    return DEFAULT_CANDIDATE_STRATEGY


def _normalize_family_fallback_strategy(value: object) -> str:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in VALID_FAMILY_FALLBACK_STRATEGIES:
            return normalized
    return DEFAULT_FAMILY_FALLBACK_STRATEGY


def _normalize_switch_policy(raw: object) -> dict:
    defaults = _default_switch_policy()
    policy = dict(defaults)
    if isinstance(raw, dict):
        threshold = raw.get("short_usage_threshold_percent")
        try:
            if threshold is not None:
                threshold_value = float(threshold)
                if 0.0 <= threshold_value <= 100.0:
                    policy["short_usage_threshold_percent"] = threshold_value
        except (TypeError, ValueError):
            pass
        shared_threshold = policy["short_usage_threshold_percent"]
        family_thresholds = raw.get("family_thresholds")
        normalized_family_thresholds = {
            "gemini": shared_threshold,
            "other": shared_threshold,
        }
        if isinstance(family_thresholds, dict):
            for family in USAGE_FAMILY_NAMES:
                try:
                    family_value = float(family_thresholds.get(family))
                    if 0.0 <= family_value <= 100.0:
                        normalized_family_thresholds[family] = family_value
                except (TypeError, ValueError):
                    pass
        policy["family_thresholds"] = normalized_family_thresholds
        failure_threshold = raw.get("refresh_failure_threshold")
        try:
            if failure_threshold is not None:
                failure_value = int(failure_threshold)
                if failure_value >= 1:
                    policy["refresh_failure_threshold"] = failure_value
        except (TypeError, ValueError):
            pass
        policy["candidate_strategy"] = _normalize_candidate_strategy(raw.get("candidate_strategy"))
        policy["family_fallback_strategy"] = _normalize_family_fallback_strategy(raw.get("family_fallback_strategy"))
    return policy


def _state_switch_policy(state: dict) -> dict:
    return _normalize_switch_policy(state.get("switch_policy"))


def _normalize_usage_family(value: object, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if isinstance(value, str):
        family = value.strip().lower()
        if family in USAGE_FAMILY_NAMES:
            return family
    raise ValueError(f"Usage family must be one of: {', '.join(USAGE_FAMILY_NAMES)}")


def _default_proxy_config() -> dict:
    return {
        "enabled": False,
        "url": None,
        "label": None,
    }


def _normalize_proxy_config(raw: object) -> dict:
    proxy = _default_proxy_config()
    if isinstance(raw, dict):
        proxy["enabled"] = bool(raw.get("enabled", False))
        url = raw.get("url")
        label = raw.get("label")
        proxy["url"] = str(url).strip() or None if isinstance(url, str) else None
        proxy["label"] = str(label).strip() or None if isinstance(label, str) else None
    if not proxy["url"]:
        proxy["enabled"] = False
    return proxy


def _default_switch_runtime() -> dict:
    return {
        "status": "idle",
        "reason": None,
        "trigger": None,
        "request_id": None,
        "required_family": None,
        "active": None,
        "previous_active": None,
        "last_started_at": None,
        "last_completed_at": None,
    }


def _normalize_switch_runtime(raw: object) -> dict:
    runtime = _default_switch_runtime()
    if isinstance(raw, dict):
        for key in runtime:
            runtime[key] = raw.get(key)
    status = str(runtime.get("status") or "idle").strip().lower()
    if status not in {"idle", "switching", "ready", "no_account", "no_candidate"}:
        status = "idle"
    runtime["status"] = status
    for key in ("reason", "trigger", "request_id", "active", "previous_active", "last_started_at", "last_completed_at"):
        value = runtime.get(key)
        runtime[key] = value if isinstance(value, str) or value is None else str(value)
    return runtime


def _mark_switch_runtime(
    state: dict,
    *,
    status: str,
    reason: str | None = None,
    trigger: str | None = None,
    request_id: str | None = None,
    required_family: str | None = None,
    active: str | None = None,
    previous_active: str | None = None,
    started_at: str | None = None,
    completed_at: str | None = None,
) -> None:
    runtime = _normalize_switch_runtime(state.get("switch_runtime"))
    runtime["status"] = status
    runtime["reason"] = reason
    runtime["trigger"] = trigger
    runtime["request_id"] = request_id
    runtime["required_family"] = required_family
    runtime["active"] = active
    runtime["previous_active"] = previous_active
    if started_at is not None:
        runtime["last_started_at"] = started_at
    if completed_at is not None:
        runtime["last_completed_at"] = completed_at
    state["switch_runtime"] = runtime


def _normalize_switch_history(raw: object) -> list[dict]:
    if not isinstance(raw, list):
        return []
    entries: list[dict] = []
    for item in raw[-DEFAULT_SWITCH_HISTORY_LIMIT:]:
        if not isinstance(item, dict):
            continue
        entries.append(
            {
                "at": item.get("at") if isinstance(item.get("at"), str) or item.get("at") is None else str(item.get("at")),
                "reason": item.get("reason") if isinstance(item.get("reason"), str) or item.get("reason") is None else str(item.get("reason")),
                "trigger": item.get("trigger") if isinstance(item.get("trigger"), str) or item.get("trigger") is None else str(item.get("trigger")),
                "request_id": item.get("request_id") if isinstance(item.get("request_id"), str) or item.get("request_id") is None else str(item.get("request_id")),
                "required_family": item.get("required_family") if item.get("required_family") in USAGE_FAMILY_NAMES else None,
                "previous_active": item.get("previous_active") if isinstance(item.get("previous_active"), str) or item.get("previous_active") is None else str(item.get("previous_active")),
                "active": item.get("active") if isinstance(item.get("active"), str) or item.get("active") is None else str(item.get("active")),
                "switched_to": item.get("switched_to") if isinstance(item.get("switched_to"), str) or item.get("switched_to") is None else str(item.get("switched_to")),
                "outcome": item.get("outcome") if isinstance(item.get("outcome"), str) or item.get("outcome") is None else str(item.get("outcome")),
                "cooldown_minutes": int(item.get("cooldown_minutes", 0) or 0),
            }
        )
    return entries


def _append_switch_history(
    state: dict,
    *,
    reason: str | None,
    trigger: str | None,
    request_id: str | None,
    previous_active: str | None,
    active: str | None,
    switched_to: str | None,
    outcome: str | None,
    cooldown_minutes: int,
    required_family: str | None = None,
    at: str | None = None,
) -> None:
    history = _normalize_switch_history(state.get("switch_history"))
    history.append(
        {
            "at": at or utc_now().isoformat(),
            "reason": reason,
            "trigger": trigger,
            "request_id": request_id,
            "required_family": required_family,
            "previous_active": previous_active,
            "active": active,
            "switched_to": switched_to,
            "outcome": outcome,
            "cooldown_minutes": int(cooldown_minutes or 0),
        }
    )
    state["switch_history"] = history[-DEFAULT_SWITCH_HISTORY_LIMIT:]


def account_dir(paths: ManagerPaths, name: str) -> Path:
    if not isinstance(name, str) or not name.strip() or name in {".", ".."}:
        raise ValueError("Account name must be a non-empty directory name.")
    if "/" in name or "\\" in name or Path(name).name != name:
        raise ValueError("Account name cannot contain path separators.")
    target = paths.accounts_dir / name
    if target.is_symlink():
        raise ValueError(f"Account directory cannot be a symlink: {name}")
    return target


def _clear_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)


def resolve_agy_binary(agy_binary: str | None = None) -> str:
    if agy_binary and agy_binary.strip():
        return agy_binary.strip()

    env_binary = os.getenv("AGY_BINARY", "").strip()
    if env_binary:
        return env_binary

    path_binary = shutil.which("agy")
    if path_binary:
        return path_binary

    install_sibling = Path(__file__).resolve().parents[3] / "agy"
    if install_sibling.is_file() and os.access(install_sibling, os.X_OK):
        return str(install_sibling)

    raise ValueError(
        "agy binary not found. Use --agy-binary, set AGY_BINARY, or put `agy` in PATH."
    )


def _copy_managed_profile_files(source: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name in MANAGED_PROFILE_FILES:
        src = source / name
        dst = target / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(src, dst)
        else:
            dst.unlink(missing_ok=True)


def _remove_managed_profile_files(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name in MANAGED_PROFILE_FILES:
        (target / name).unlink(missing_ok=True)


def _copy_account_profile(source_dir: Path, target_home: Path) -> None:
    profile_source = _resolve_profile_source(source_dir)
    target_profile = target_home / ".gemini"
    _copy_managed_profile_files(profile_source, target_profile)


def _write_private_credential(path: Path, blob: bytes, *, validate: bool = True) -> None:
    payload = bytes(blob)
    if validate:
        from agy_cli_manager.credential_store import validate_antigravity_credential

        payload = validate_antigravity_credential(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".credential-", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _configured_credential_backend(state: dict) -> str:
    return _normalize_credential_backend(state.get("credential_backend"))


def _effective_credential_backend(state: dict) -> str:
    configured = _configured_credential_backend(state)
    if configured == "file":
        return "file"
    from agy_cli_manager.credential_store import (
        linux_secret_service_available,
        read_linux_live_credential,
    )

    available = linux_secret_service_available()
    if configured == "secret-service" and not available:
        from agy_cli_manager.credential_store import CredentialStoreError

        raise CredentialStoreError(
            "The secret-service credential backend is configured but unavailable. "
            "Ensure a D-Bus session exists and install `secret-tool`."
        )
    if configured == "secret-service":
        return "secret-service"
    if not available:
        return "file"
    try:
        return "secret-service" if read_linux_live_credential(required=False) is not None else "file"
    except ValueError:
        return "file"


def _capture_linux_live_credential(profile_dir: Path, state: dict) -> bool:
    if _effective_credential_backend(state) != "secret-service":
        return False
    from agy_cli_manager.credential_store import read_linux_live_credential

    blob = read_linux_live_credential(required=True)
    _write_private_credential(profile_dir / MANAGED_PROFILE_FILES[0], blob)
    return True


def _snapshot_file(path: Path) -> tuple[bool, bytes | None]:
    return (path.is_file(), path.read_bytes() if path.is_file() else None)


def _restore_file(path: Path, snapshot: tuple[bool, bytes | None]) -> None:
    existed, content = snapshot
    if existed and content is not None:
        _write_private_credential(path, content, validate=False)
    else:
        path.unlink(missing_ok=True)


def _agy_processes_running(*, relay_root: Path | None = None) -> list[str]:
    if not sys.platform.startswith("linux"):
        return []
    running: list[str] = []
    proc_root = Path("/proc")
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            name = (entry / "comm").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if name.lower() in {"agy", "agy.exe"}:
            if relay_root is not None:
                from agy_cli_manager.relay.runtime import isolated_frontend

                if isolated_frontend(entry, relay_root):
                    continue
            running.append(f"{name} pid={entry.name}")
    return running


@contextmanager
def _isolated_linux_login_credential(state: dict, login_profile: Path):
    if _effective_credential_backend(state) != "secret-service":
        yield
        return
    if _agy_processes_running():
        raise ValueError("Refusing to start an isolated login while another agy process is running.")
    from agy_cli_manager.credential_store import (
        clear_linux_live_credential,
        read_linux_live_credential,
        restore_linux_live_credential,
    )

    original = read_linux_live_credential(required=False)
    if original is not None:
        clear_linux_live_credential()
    try:
        yield
        captured = read_linux_live_credential(required=True)
        _write_private_credential(login_profile / MANAGED_PROFILE_FILES[0], captured)
    finally:
        restore_linux_live_credential(original)


def _resolve_profile_source(source_dir: Path) -> Path:
    source_dir = source_dir.resolve()
    gemini_dir = source_dir / ".gemini"
    if gemini_dir.is_dir():
        return gemini_dir
    return source_dir


def _resolve_home_source(source_dir: Path) -> Path:
    source_dir = source_dir.resolve()
    if (source_dir / ".gemini").is_dir():
        return source_dir
    if source_dir.name == ".gemini":
        return source_dir.parent
    return source_dir


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        # Python 3.10 does not accept ISO 8601's UTC Z suffix.
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _default_usage_window() -> dict:
    return {
        "status": "unknown",
        "value": None,
        "reset_at": None,
    }


def _default_usage_windows() -> dict:
    return {name: _default_usage_window() for name in USAGE_WINDOW_NAMES}


def _normalize_window_map(raw_windows: object) -> dict:
    windows = _default_usage_windows()
    if not isinstance(raw_windows, dict):
        return windows
    for name in USAGE_WINDOW_NAMES:
        raw = raw_windows.get(name)
        if not isinstance(raw, dict):
            continue
        windows[name] = {
            "status": raw.get("status", "unknown") or "unknown",
            "value": raw.get("value"),
            "reset_at": raw.get("reset_at"),
        }
    return windows


def _normalize_usage_windows(meta: dict) -> dict:
    raw_windows = meta.get("usage_windows")
    windows = _normalize_window_map(raw_windows)

    short_window = windows["short"]
    if short_window.get("value") is None and meta.get("usage_value") is not None:
        short_window["value"] = meta.get("usage_value")
    if short_window.get("status") == "unknown" and meta.get("usage_status") is not None:
        short_window["status"] = meta.get("usage_status") or "unknown"
    if short_window.get("reset_at") is None and meta.get("reset_at") is not None:
        short_window["reset_at"] = meta.get("reset_at")
    return windows


def _default_usage_families() -> dict:
    return {name: _default_usage_windows() for name in USAGE_FAMILY_NAMES}


def _normalize_usage_families(meta: dict) -> dict:
    raw_families = meta.get("usage_families")
    families = _default_usage_families()
    if isinstance(raw_families, dict):
        for name in USAGE_FAMILY_NAMES:
            families[name] = _normalize_window_map(raw_families.get(name))
    if not isinstance(raw_families, dict) or not isinstance(raw_families.get("gemini"), dict):
        families["gemini"] = _normalize_usage_windows(meta)
    return families


def _sync_legacy_usage_fields(meta: dict) -> None:
    families = _normalize_usage_families(meta)
    meta["usage_families"] = families
    windows = families["gemini"]
    meta["usage_windows"] = windows
    short_window = windows["short"]
    meta["usage_status"] = short_window.get("status", "unknown")
    meta["usage_value"] = short_window.get("value")
    meta["reset_at"] = short_window.get("reset_at")


def _normalize_timestamp(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    parsed = parse_timestamp(value)
    if parsed is None:
        raise ValueError(f"Invalid timestamp value: {value}")
    return parsed.astimezone(timezone.utc).isoformat()


def get_live_dir(state: dict) -> Path | None:
    value = state.get("live_dir")
    if not value:
        return None
    return Path(value)


def resolve_runtime_home(live_dir: Path | None = None) -> Path:
    target_live_dir = live_dir or default_live_dir()
    return target_live_dir.parent


def _read_json_if_exists(path: Path) -> dict | list | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return None


def _read_text_if_exists(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _oauth_token_path(home_root: Path) -> Path:
    return home_root / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def _project_id_path(home_root: Path) -> Path:
    return home_root / ".gemini" / "antigravity-cli" / "cache" / "default_project_id.txt"


def _load_antigravity_token_state(home_root: Path) -> dict:
    path = _oauth_token_path(home_root)
    data = _read_json_if_exists(path)
    if not isinstance(data, dict):
        raise ValueError(f"Antigravity token file not found or invalid: {path}")
    token = data.get("token")
    if not isinstance(token, dict):
        raise ValueError(f"Antigravity token payload missing token object: {path}")
    return data


def _extract_access_token(home_root: Path) -> str:
    data = _load_antigravity_token_state(home_root)
    token = data.get("token")
    access_token = token.get("access_token") if isinstance(token, dict) else None
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError("Antigravity access token is missing.")
    return access_token.strip()


def _has_refresh_token(home_root: Path) -> bool:
    data = _load_antigravity_token_state(home_root)
    token = data.get("token")
    refresh_token = token.get("refresh_token") if isinstance(token, dict) else None
    return isinstance(refresh_token, str) and bool(refresh_token.strip())


def _token_expiry_due(home_root: Path, skew_seconds: int = 120) -> bool:
    data = _load_antigravity_token_state(home_root)
    token = data.get("token")
    expiry_raw = token.get("expiry") if isinstance(token, dict) else None
    if not isinstance(expiry_raw, str) or not expiry_raw.strip():
        return False
    expiry = parse_timestamp(expiry_raw.strip().replace("Z", "+00:00"))
    if expiry is None:
        return False
    return expiry <= utc_now() + timedelta(seconds=skew_seconds)


def _persist_project_id(home_root: Path, project_id: str | None) -> None:
    if not project_id:
        return
    path = _project_id_path(home_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(project_id.strip() + "\n", encoding="utf-8")


def _extract_project_id(load_response: dict, home_root: Path) -> str | None:
    project = load_response.get("cloudaicompanionProject")
    if isinstance(project, str) and project.strip():
        _persist_project_id(home_root, project.strip())
        return project.strip()
    if isinstance(project, dict):
        project_id = project.get("id")
        if isinstance(project_id, str) and project_id.strip():
            _persist_project_id(home_root, project_id.strip())
            return project_id.strip()
    cached = _read_text_if_exists(_project_id_path(home_root))
    return cached.strip() if isinstance(cached, str) and cached.strip() else None


def _cloudcode_request(access_token: str, path: str, payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        CODE_ASSIST_BASE_URL + path,
        data=body,
        headers={
            "Authorization": "Bearer " + access_token,
            "Content-Type": "application/json",
            "User-Agent": CODE_ASSIST_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Unexpected Cloud Code response type for {path}")
            return data
    except urllib.error.HTTPError as exc:
        message = ""
        try:
            payload_text = exc.read().decode("utf-8", "replace")
            payload_data = json.loads(payload_text)
            if isinstance(payload_data, dict):
                error_data = payload_data.get("error")
                if isinstance(error_data, dict) and isinstance(error_data.get("message"), str):
                    message = error_data["message"]
        except Exception:
            message = ""
        if exc.code == 401:
            raise PermissionError(message or "Cloud Code authentication failed.") from exc
        raise ValueError(message or f"Cloud Code request failed with HTTP {exc.code}.") from exc


def _google_userinfo_request(access_token: str) -> dict:
    req = urllib.request.Request(
        GOOGLE_USERINFO_URL,
        headers={
            "Authorization": "Bearer " + access_token,
            "User-Agent": CODE_ASSIST_USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Unexpected Google userinfo response type.")
            return data
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise PermissionError("Google userinfo authentication failed.") from exc
        raise ValueError(f"Google userinfo request failed with HTTP {exc.code}.") from exc


def _run_agy_warmup(home_root: Path, agy_binary: str | None, timeout_seconds: int) -> None:
    resolved_binary = resolve_agy_binary(agy_binary)
    env = os.environ.copy()
    env["HOME"] = str(home_root)
    env["PATH"] = env.get("PATH", "/bin:/usr/bin:/usr/local/bin")
    if sys.platform.startswith("linux"):
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/agy-cli-manager-isolated-no-keyring"
    proc = subprocess.run(
        [
            resolved_binary,
            "--dangerously-skip-permissions",
            "-p",
            "reply with one word: pong",
        ],
        cwd=home_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=max(10, timeout_seconds),
        check=False,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        stdout = (proc.stdout or "").strip()
        detail = stderr or stdout or f"exit {proc.returncode}"
        raise ValueError(f"agy warmup failed: {detail[:200]}")


def _parse_summary_bucket(bucket: dict) -> dict:
    remaining = bucket.get("remainingFraction")
    reset_raw = bucket.get("resetTime")
    reset_at = None
    if isinstance(reset_raw, str):
        reset_at = _normalize_timestamp(reset_raw.replace("Z", "+00:00"))
    return {
        "status": "known" if isinstance(remaining, (int, float)) or reset_at else "unknown",
        "value": round(float(remaining) * 100, 2) if isinstance(remaining, (int, float)) else None,
        "reset_at": reset_at,
    }


def _select_quota_summary_group(summary_response: dict) -> dict | None:
    groups = summary_response.get("groups")
    if not isinstance(groups, list):
        return None
    normalized = [group for group in groups if isinstance(group, dict)]
    if not normalized:
        return None
    for group in normalized:
        display_name = group.get("displayName")
        if isinstance(display_name, str) and "gemini" in display_name.lower():
            return group
    return normalized[0]


def _quota_group_family(group: dict) -> str | None:
    buckets = group.get("buckets")
    if isinstance(buckets, list):
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bucket_id = str(bucket.get("bucketId") or "").lower()
            if bucket_id.startswith("gemini-"):
                return "gemini"
            if bucket_id.startswith("3p-"):
                return "other"
    label = " ".join(
        str(group.get(key) or "") for key in ("displayName", "description")
    ).lower()
    if "gemini" in label:
        return "gemini"
    if "claude" in label or "gpt" in label:
        return "other"
    return None


def _parse_quota_families_from_summary(summary_response: dict) -> tuple[dict, int]:
    families = _default_usage_families()
    groups = summary_response.get("groups")
    if not isinstance(groups, list):
        return families, 0
    bucket_count = 0
    for group in groups:
        if not isinstance(group, dict):
            continue
        family = _quota_group_family(group)
        buckets = group.get("buckets")
        if family not in USAGE_FAMILY_NAMES or not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bucket_count += 1
            window_name = bucket.get("window")
            if window_name == "5h":
                families[family]["short"] = _parse_summary_bucket(bucket)
            elif window_name == "weekly":
                families[family]["weekly"] = _parse_summary_bucket(bucket)
    return families, bucket_count


def _model_quota_family(model_id: str) -> str | None:
    lowered = model_id.lower()
    if lowered.startswith("gemini-"):
        return "gemini"
    if lowered.startswith(("claude-", "gpt-")):
        return "other"
    return None


def _model_window_priority(window: dict, now: datetime) -> tuple[bool, float, float]:
    """Sort key that puts the per-model window blocking a family longest first.

    A window whose reset already passed no longer blocks, so every current
    window outranks it. Among the rest the lowest remaining value wins, and on
    a tie the later reset wins (a missing reset counts as latest, matching
    `_is_usage_window_exhausted`), so bucket order never decides the result.
    """
    reset_at = parse_timestamp(window.get("reset_at"))
    expired = reset_at is not None and reset_at <= now
    reset_key = reset_at.timestamp() if reset_at is not None else math.inf
    return (expired, window["value"], -reset_key)


def _parse_quota_families_from_model_buckets(
    quota_response: dict,
    now: datetime | None = None,
) -> tuple[dict, int]:
    """Derive per-family 5h windows from retrieveUserQuota per-model buckets.

    The quota summary only lists some model groups (currently Claude/GPT), so
    Gemini usage is visible only per model. Models in one family share a pool;
    the current bucket with the lowest remaining fraction is the one that
    blocks requests. Expired buckets are kept only when nothing current exists.
    """
    current = now or utc_now()
    families = _default_usage_families()
    buckets = quota_response.get("buckets")
    if not isinstance(buckets, list):
        return families, 0
    candidates: dict[tuple[str, str], list[dict]] = {}
    bucket_count = 0
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        family = _model_quota_family(str(bucket.get("modelId") or ""))
        if family is None or not isinstance(bucket.get("remainingFraction"), (int, float)):
            continue
        bucket_count += 1
        try:
            window = _parse_summary_bucket(bucket)
        except ValueError:
            # An unreadable reset must not hide this bucket's fraction; without a
            # reset it keeps blocking until the next refresh.
            window = _parse_summary_bucket({**bucket, "resetTime": None})
        kind = bucket.get("window")
        if kind not in (None, "5h", "weekly"):
            continue
        reset = parse_timestamp(window["reset_at"])
        if kind is None and reset and reset > current + timedelta(hours=5):
            # An unlabeled multi-day reset cannot describe a five-hour limit.
            continue
        key = "weekly" if kind == "weekly" else "short"
        candidates.setdefault((family, key), []).append(window)
    for (family, key), windows in candidates.items():
        families[family][key] = min(
            windows,
            key=lambda window: _model_window_priority(window, current),
        )
    return families, bucket_count


def _merge_missing_usage_windows(primary: dict, fallback: dict) -> dict:
    merged = {family: dict(windows) for family, windows in primary.items()}
    for family, windows in fallback.items():
        target = merged.setdefault(family, _default_usage_windows())
        for window_name, window in windows.items():
            if target.get(window_name, {}).get("status") != "known" and window.get("status") == "known":
                target[window_name] = window
    return merged


def _parse_quota_windows_from_summary(summary_response: dict) -> tuple[dict, dict, int]:
    families, bucket_count = _parse_quota_families_from_summary(summary_response)
    return families["gemini"]["short"], families["gemini"]["weekly"], bucket_count


def _resolve_usage_refresh_target(paths: ManagerPaths, state: dict, name: str | None) -> tuple[str, Path]:
    account_name = name or state.get("active")
    if not account_name:
        raise ValueError("No active account is set.")
    if account_name not in state["accounts"]:
        raise ValueError(f"Account not found: {account_name}")
    if name is None:
        live_dir = get_live_dir(state)
        if live_dir is not None:
            return account_name, live_dir.parent
        return account_name, paths.runtime_dir
    return account_name, account_dir(paths, account_name)


def _run_agy_models_command(
    runtime_home: Path,
    agy_binary: str | None = None,
    timeout_seconds: int = 30,
) -> list[dict]:
    from .model_catalog import parse_catalog

    resolved_binary = resolve_agy_binary(agy_binary)
    env = os.environ.copy()
    env["HOME"] = str(runtime_home)
    env["PATH"] = env.get("PATH", "/bin:/usr/bin:/usr/local/bin")
    if sys.platform.startswith("linux"):
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/agy-cli-manager-isolated-no-keyring"
    try:
        proc = subprocess.run(
            [resolved_binary, "models"],
            cwd=runtime_home,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=max(10, timeout_seconds),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("agy models timed out.") from None
    if proc.returncode != 0:
        raise ValueError(f"agy models failed with exit code {proc.returncode}.")
    # AGY 1.5.31 supplies a model ID and display name. Older versions
    # output labels only. Never guess an ID from the human-readable label.
    rows = (parse_catalog(proc.stdout).items() if "\t" in proc.stdout else
            ((None, line) for line in proc.stdout.splitlines()))
    models: list[dict] = []
    for model_id, line in rows:
        parsed = _parse_model_label(line)
        if parsed:
            if model_id is not None:
                parsed["id"] = model_id
            models.append(parsed)
    if not models:
        raise ValueError("agy models returned no usable model entries.")
    return models


def _account_due_for_refresh(meta: dict, now: datetime | None = None) -> bool:
    current = now or utc_now()
    if not isinstance(meta, dict):
        return False
    if not meta.get("enabled", True):
        return False
    status = meta.get("status") or "standby"
    if status in {"disabled", "cooldown"}:
        return False
    last_check = parse_timestamp(meta.get("last_live_check_at"))
    # A pre-unification Cloud Code check could schedule a full interval
    # without ever obtaining the weekly limit. Upgrade that cache once.
    if (last_check and last_check <= current and not meta.get("usage_source")
            and not meta.get("last_live_check_error") and not meta.get("refresh_fail_count")
            and _normalize_usage_windows(meta)["weekly"]["value"] is None
            and int(meta.get("refresh_policy_seconds", DEFAULT_REFRESH_POLICY_SECONDS)) > 0):
        return True
    next_check = parse_timestamp(meta.get("next_live_check_at"))
    if next_check is not None:
        return next_check <= current
    policy = int(meta.get("refresh_policy_seconds", DEFAULT_REFRESH_POLICY_SECONDS) or DEFAULT_REFRESH_POLICY_SECONDS)
    if policy <= 0:
        return False
    if last_check is None:
        return True
    return last_check + timedelta(seconds=policy) <= current


def _eligible_switch_candidates(state: dict, exclude: str | None = None) -> list[str]:
    # Relay turns and log watches can use the saved snapshot directly.
    # Its display status can outlive the cooldown that produced it.
    now = utc_now()
    return [
        name
        for name, meta in sorted(state["accounts"].items())
        if name != exclude
        and meta.get("enabled", True)
        and ((until := _quota_timestamp(meta.get("cooldown_until"))) is None or until <= now)
    ]


def _usage_windows_for_family(meta: dict, family: str) -> dict:
    normalized_family = _normalize_usage_family(family)
    families = _normalize_usage_families(meta)
    return families[normalized_family]


def _is_short_window_exhausted(
    meta: dict,
    now: datetime | None = None,
    *,
    threshold_percent: float = DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT,
    family: str = "gemini",
) -> bool:
    return _is_usage_window_exhausted(
        meta,
        "short",
        now,
        threshold_percent=threshold_percent,
        family=family,
    )


def _is_usage_window_exhausted(
    meta: dict,
    window_name: str,
    now: datetime | None = None,
    *,
    threshold_percent: float = DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT,
    family: str = "gemini",
) -> bool:
    current = now or utc_now()
    windows = _usage_windows_for_family(meta, family)
    window = windows.get(window_name, {})
    if window.get("status") != "known":
        return False
    value = _coerce_usage_value(window.get("value"))
    if value is None or value > threshold_percent:
        return False
    if window.get("reset_at") is None:
        return True
    reset_at = _quota_timestamp(window["reset_at"])
    return reset_at is not None and reset_at > current


def _is_family_quota_exhausted(
    meta: dict,
    now: datetime | None = None,
    *,
    threshold_percent: float = DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT,
    family: str = "gemini",
) -> bool:
    return any(
        _is_usage_window_exhausted(
            meta,
            window_name,
            now,
            threshold_percent=threshold_percent,
            family=family,
        )
        for window_name in USAGE_WINDOW_NAMES
    )


def _cooldown_minutes_from_family_quota(
    meta: dict,
    now: datetime | None = None,
    *,
    threshold_percent: float = DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT,
    family: str = "gemini",
) -> int:
    current = now or utc_now()
    windows = _usage_windows_for_family(meta, family)
    blocking_resets = [
        reset_at
        for window_name in USAGE_WINDOW_NAMES
        if _is_usage_window_exhausted(
            meta,
            window_name,
            current,
            threshold_percent=threshold_percent,
            family=family,
        )
        for reset_at in [parse_timestamp(windows.get(window_name, {}).get("reset_at"))]
        if reset_at is not None and reset_at > current
    ]
    if not blocking_resets:
        return 60
    delta_seconds = max(60.0, (max(blocking_resets) - current).total_seconds())
    return max(1, int(math.ceil(delta_seconds / 60.0)))


def _refresh_failure_threshold_reached(meta: dict, threshold: int = DEFAULT_REFRESH_FAILURE_SWITCH_THRESHOLD) -> bool:
    return int(meta.get("refresh_fail_count", 0) or 0) >= threshold


def _coerce_usage_value(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if 0 <= number <= 100 else None


def _candidate_usage_value(meta: dict, window_name: str, *, family: str = "gemini") -> float | None:
    windows = _usage_windows_for_family(meta, family)
    window = windows.get(window_name, {})
    if not isinstance(window, dict):
        return None
    return _coerce_usage_value(window.get("value"))


def _candidate_health_priority(health: str) -> int:
    order = {
        "healthy": 0,
        "ready": 1,
        "stale": 2,
        "refresh_failed": 3,
        "auth_expired": 4,
        "auth_missing": 5,
        "cooldown": 6,
        "disabled": 7,
    }
    return order.get(health, 8)


def _family_cooldown_active(meta: dict, family: str | None, now: datetime | None = None) -> bool:
    cooldowns = meta.get("family_cooldowns")
    if not family or not isinstance(cooldowns, dict):
        return False
    until = parse_timestamp(cooldowns.get(family))
    return until is not None and until > (now or utc_now())


def _best_switch_candidate(
    paths: ManagerPaths,
    state: dict,
    *,
    exclude: str | None = None,
    required_family: str | None = None,
    ignore_pools: bool = False,
    considered: list[str] | None = None,
) -> str | None:
    policy = _state_switch_policy(state)
    strategy = policy["candidate_strategy"]
    family = _normalize_usage_family(required_family, allow_none=True)
    pool_policy = _quota_policy(state.get("quota_policy"))
    use_pools = pool_policy["configured"] and pool_policy["enabled"] and not ignore_pools
    if family is None and not use_pools and pool_policy["enabled"]:
        family = "gemini"
    threshold_percent = policy["family_thresholds"][family or "gemini"]
    candidates = _eligible_switch_candidates(state, exclude=exclude)
    if not candidates:
        return None

    ranked: list[tuple[tuple[object, ...], str]] = []
    current = utc_now()
    for name in candidates:
        meta = state["accounts"].get(name)
        if not isinstance(meta, dict):
            continue
        health = _derive_health_status(paths, name, meta)
        if health in {"auth_missing", "auth_expired", "disabled", "cooldown"}:
            continue
        if family is not None and _family_cooldown_active(meta, family, current):
            continue
        if considered is not None:
            considered.append(name)
        if use_pools and not _pool_replacement_ready(meta, pool_policy, current):
            continue
        if family and not _quota_current(meta, pool_policy, current, allow_legacy=True):
            continue

        short_value = _candidate_usage_value(meta, "short", family=family or "gemini")
        weekly_value = _candidate_usage_value(meta, "weekly", family=family or "gemini")
        short_known = short_value is not None
        quota_low = _is_family_quota_exhausted(
            meta,
            current,
            threshold_percent=threshold_percent,
            family=family or "gemini",
        )
        weekly_known = weekly_value is not None

        # When a caller names the family it needs, never fail over onto an
        # account already known to be exhausted for that same family. Unknown
        # quota remains eligible, but ranks behind known usable quota.
        if family is not None and quota_low:
            continue

        if strategy == "highest-short":
            score = (
                0 if short_known else 1,
                -(short_value if short_value is not None else -1.0),
                _candidate_health_priority(health),
                int(meta.get("refresh_fail_count", 0) or 0),
                int(meta.get("fail_count", 0) or 0),
                str(meta.get("created_at") or ""),
                name.lower(),
            )
        elif strategy == "round-robin":
            score = (
                _candidate_health_priority(health),
                0 if short_known and not quota_low else 1,
                str(meta.get("created_at") or ""),
                name.lower(),
            )
        else:
            score = (
                _candidate_health_priority(health),
                0 if short_known and not quota_low else 1,
                0 if short_known else 1,
                -(short_value if short_value is not None else -1.0),
                0 if weekly_known else 1,
                -(weekly_value if weekly_value is not None else -1.0),
                int(meta.get("refresh_fail_count", 0) or 0),
                int(meta.get("fail_count", 0) or 0),
                str(meta.get("created_at") or ""),
                name.lower(),
            )
        ranked.append((score, name))

    if not ranked:
        return None

    ranked.sort(key=lambda item: item[0])
    return ranked[0][1]


def _account_can_serve_family(
    paths: ManagerPaths,
    name: str,
    meta: dict,
    family: str,
    policy: dict,
    now: datetime,
) -> bool:
    health = _derive_health_status(paths, name, meta)
    if health in {"auth_missing", "auth_expired", "disabled", "cooldown"}:
        return False
    if _family_cooldown_active(meta, family, now):
        return False
    threshold = float(policy["family_thresholds"][family])
    return not _is_family_quota_exhausted(meta, now, threshold_percent=threshold, family=family)


def resolve_route(
    paths: ManagerPaths,
    preferred_family: str,
    *,
    fallback_strategy: str | None = None,
    force_switch: bool = False,
) -> RouteResult:
    """Resolve and apply an account/family route for an external caller.

    The manager applies an account switch when policy permits it, but only
    returns the selected family. The caller remains responsible for selecting
    a concrete model from that family.
    """
    family = _normalize_usage_family(preferred_family)
    alternate = "other" if family == "gemini" else "gemini"
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        policy = _state_switch_policy(state)
        strategy = (
            _normalize_family_fallback_strategy(fallback_strategy)
            if fallback_strategy is not None
            else policy["family_fallback_strategy"]
        )
        if fallback_strategy is not None and strategy != fallback_strategy.strip().lower():
            raise ValueError(f"Unsupported family fallback strategy: {fallback_strategy}")

        previous = state.get("active")
        current_meta = state["accounts"].get(previous) if previous else None
        now = utc_now()
        if isinstance(current_meta, dict) and _account_can_serve_family(
            paths, previous, current_meta, family, policy, now
        ):
            return RouteResult(family, family, previous, previous, None, strategy, "active_ready")

        same_family_account = _best_switch_candidate(
            paths, state, exclude=previous, required_family=family
        )
        alternate_current = (
            previous
            if isinstance(current_meta, dict)
            and strategy != "strict-family"
            and _account_can_serve_family(paths, previous, current_meta, alternate, policy, now)
            else None
        )
        alternate_account = (
            _best_switch_candidate(paths, state, exclude=previous, required_family=alternate)
            if strategy != "strict-family"
            else None
        )

        if strategy == "same-account-first":
            choices = ((alternate_current, alternate), (same_family_account, family), (alternate_account, alternate))
        elif strategy == "strict-family":
            choices = ((same_family_account, family),)
        else:
            choices = ((same_family_account, family), (alternate_current, alternate), (alternate_account, alternate))

        selected_account = None
        selected_family = None
        for account_name, candidate_family in choices:
            if account_name:
                selected_account = account_name
                selected_family = candidate_family
                break
        if selected_account is None or selected_family is None:
            return RouteResult(family, None, previous, previous, None, strategy, "no_route")

        if selected_account == previous:
            return RouteResult(family, selected_family, previous, previous, None, strategy, "family_fallback")
        quota = _quota_policy(state.get("quota_policy"))
        needs_approval = get_switch_mode(state) != "auto" or _relay_has_sessions(paths, state)
        if current_meta and _derive_health_status(paths, previous, current_meta) not in {
            "auth_missing", "auth_expired", "disabled", "cooldown"
        }:
            # Routing preferences cannot authorize automatic rotation from
            # stale evidence or override an unmatched account-wide rule.
            if (not quota["enabled"] or not _quota_current(current_meta, quota, now, allow_legacy=True)
                    or (quota["configured"] and not decide_quota_failover(state, now=now).low_readings)):
                needs_approval = True
        if not force_switch and needs_approval:
            return RouteResult(family, selected_family, previous, previous, None, strategy, "switch_required", selected_account)

        _activate_account_locked(paths, state, selected_account, commit=True)
        outcome = "account_switch" if selected_family == family else "account_and_family_fallback"
        return RouteResult(family, selected_family, previous, selected_account, selected_account, strategy, outcome)


def _pick_auto_refresh_target(snapshot: dict, now: datetime, backoff=None) -> tuple[str | None, dict | None]:
    """Share active-first scheduling between the dashboard and detached monitor."""
    if not _feature_flags(snapshot)["auto-refresh"]:
        return None, None
    active_name = snapshot.get("active")
    accounts = snapshot.get("accounts", {})
    for name in sorted(accounts, key=lambda name: (name != active_name, name)):
        if backoff and backoff.get(name, 0) > now.timestamp():
            continue
        meta = accounts[name]
        if _account_due_for_refresh(meta, now):
            return name, meta
    return None, None


def pick_due_refresh_account(paths: ManagerPaths) -> str | None:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        return _pick_auto_refresh_target(state, utc_now())[0]


def ensure_active_account(
    paths: ManagerPaths,
    *,
    force: bool = False,
    required_family: str | None = None,
) -> EnsureActiveResult:
    from .failover import plan, execute_locked

    family = _normalize_usage_family(required_family, allow_none=True)
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        mode = get_switch_mode(state)
        if not force and mode != "auto":
            active = state.get("active")
            return EnsureActiveResult(False, mode, active, active, None, None, 0, family)
        decision = plan(paths, state, family=family, force=force)
        result = execute_locked(paths, state, decision)
        reason = result.reason
        if result.outcome == "not_triggered":
            reason = None
        elif result.outcome == "no_candidate" and not result.marked_bad and decision.source == "family":
            reason = "no_candidate"
        return EnsureActiveResult(bool(result.switched_to or result.marked_bad), mode, result.previous_active,
                                  result.active, result.switched_to, reason, result.cooldown_minutes, family)


def preview_failover(paths: ManagerPaths, *, required_family: str | None = None, force: bool = False) -> dict:
    """Explain ensure-active from a local snapshot, without writing state or probing AGY."""
    from .failover import plan

    family = _normalize_usage_family(required_family, allow_none=True)
    # Don't initialize a new manager or truncate its lock file on a preview.
    state = {"accounts": {}, "active": None}
    if paths.state_file.is_file() and paths.accounts_dir.is_dir():
        state = sync_state_from_disk(paths, _read_state(paths))
    result = asdict(plan(paths, state, family=family, force=force))
    if result["source"] == "pools":
        policy = _quota_policy(state.get("quota_policy"))
        result.update(match=policy["match"], threshold_percent=policy["threshold_percent"])
    elif result["source"] == "family":
        result["threshold_percent"] = _state_switch_policy(state)["family_thresholds"][family or "gemini"]
    return result


def apply_quota_event_locked(paths, state, *, force=False, cooldown_minutes=60) -> RotationResult:
    """Apply a new standalone AGY quota event while holding the manager lock."""
    from .failover import plan, execute_locked

    if cooldown_minutes < 0:
        raise ValueError("Cooldown minutes must be non-negative.")
    state = sync_state_from_disk(paths, state)
    decision = plan(paths, state, family=None, force=force, log_cooldown=cooldown_minutes)
    return execute_locked(paths, state, decision, trigger="log-watch")


def refresh_due_account(
    paths: ManagerPaths,
    *,
    agy_binary: str | None = None,
    warmup_timeout_seconds: int = 45,
) -> UsageRefreshResult | None:
    if not get_features(paths)["auto-refresh"]:
        return None
    ensure_active_account(paths)
    target = pick_due_refresh_account(paths)
    if target is None:
        return None
    return _refresh_usage(
        paths,
        target,
        scheduled=True,
        agy_binary=agy_binary,
        warmup_timeout_seconds=warmup_timeout_seconds,
    )


def list_models(
    paths: ManagerPaths,
    name: str | None = None,
    *,
    agy_binary: str | None = None,
    timeout_seconds: int = 30,
) -> dict:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        account_name, source_home = _resolve_usage_refresh_target(paths, state, name)
    if not profile_has_login_artifacts(_resolve_profile_source(source_home)):
        fallback_home = account_dir(paths, account_name)
        if name is None and profile_has_login_artifacts(_resolve_profile_source(fallback_home)):
            source_home = fallback_home
        else:
            raise ValueError(f"Profile source is missing required auth files: {_resolve_profile_source(source_home)}")

    models = _run_agy_models_command(source_home, agy_binary=agy_binary, timeout_seconds=timeout_seconds)
    return {
        "account": account_name,
        "source_home": str(source_home),
        "models": models,
        "count": len(models),
    }


def _persist_refresh_failure(paths: ManagerPaths, account_name: str, error: str) -> None:
    failed_at = utc_now()
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        meta = state["accounts"].get(account_name)
        if meta is None:
            return
        meta["health_status"] = "refresh_failed"
        meta["last_live_check_error"] = error
        meta["refresh_fail_count"] = int(meta.get("refresh_fail_count", 0) or 0) + 1
        meta["next_live_check_at"] = _normalize_timestamp(failed_at + timedelta(minutes=5))
        save_state(paths, state)


def refresh_account_usage(
    paths: ManagerPaths,
    name: str | None = None,
    *,
    agy_binary: str | None = None,
    warmup_timeout_seconds: int = 45,
) -> UsageRefreshResult:
    """An explicit refresh always runs, even when the cached result is fresh."""
    result = _refresh_usage(paths, name, scheduled=False, agy_binary=agy_binary,
                            warmup_timeout_seconds=warmup_timeout_seconds)
    assert result is not None
    return result


def _still_due(state: dict, name: str | None) -> bool:
    # A relay turn can update quota while a scheduler waits for manager_lock.
    return (name in state["accounts"] and _feature_flags(state)["auto-refresh"]
            and _account_due_for_refresh(state["accounts"][name]))


def _refresh_usage(
    paths: ManagerPaths, name: str | None, *, scheduled: bool,
    agy_binary: str | None = None, warmup_timeout_seconds: int = 45,
) -> UsageRefreshResult | None:
    try:
        binary = resolve_agy_binary(agy_binary)
    except ValueError:
        # Library users may have saved OAuth credentials but no local agy.
        return _refresh_cloud_usage(paths, name, scheduled=scheduled, agy_binary=agy_binary,
                                    warmup_timeout_seconds=warmup_timeout_seconds)
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        if scheduled and not _still_due(state, name):
            return None
        account_name, _ = _resolve_usage_refresh_target(paths, state, name)
        source_home = account_dir(paths, account_name)
        live_dir = get_live_dir(state) if name is None else None
        live_token = _oauth_token_path(live_dir.parent) if live_dir else None
        initial = None
        if live_token and live_token.is_file():
            initial = live_token.read_bytes()
            _copy_managed_profile_files(_resolve_profile_source(live_dir.parent), source_home / ".gemini")
        try:
            result = _refresh_native_locked(paths, account_name, binary, warmup_timeout_seconds)
        except ValueError as exc:
            error = exc
        else:
            error = None
            saved_token = _oauth_token_path(source_home)
            if (initial is not None and live_token.is_file() and saved_token.is_file()
                    and live_token.read_bytes() == initial):
                shutil.copy2(saved_token, live_token)
    if error is not None:
        _persist_refresh_failure(paths, account_name, str(error))
        try:
            ensure_active_account(paths)
        except ValueError:
            pass
        raise error
    ensure_active_account(paths)
    return result


def _refresh_cloud_usage(
    paths: ManagerPaths, name: str | None, *, scheduled: bool, agy_binary: str | None, warmup_timeout_seconds: int,
) -> UsageRefreshResult | None:
    live_home = None
    initial_live_token = None
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        if scheduled and not _still_due(state, name):
            return None
        account_name, _ = _resolve_usage_refresh_target(paths, state, name)
        source_home = account_dir(paths, account_name)
        if name is None and state.get("active") == account_name:
            live_dir = get_live_dir(state)
            if live_dir is not None:
                live_home = live_dir.parent
                live_token = _oauth_token_path(live_home)
                if live_token.is_file():
                    initial_live_token = live_token.read_bytes()
                    _copy_managed_profile_files(_resolve_profile_source(live_home), source_home / ".gemini")
    try:
        needs_warmup = False
        try:
            access_token = _extract_access_token(source_home)
            needs_warmup = _token_expiry_due(source_home)
        except ValueError:
            needs_warmup = True
            access_token = None

        if needs_warmup:
            _run_agy_warmup(source_home, agy_binary, warmup_timeout_seconds)
            access_token = _extract_access_token(source_home)

        try:
            load_response = _cloudcode_request(
                access_token,
                CODE_ASSIST_LOAD_PATH,
                {
                    "metadata": {
                        "ideType": "ANTIGRAVITY",
                        "platform": "PLATFORM_UNSPECIFIED",
                        "pluginType": "GEMINI",
                    }
                },
            )
        except PermissionError:
            _run_agy_warmup(source_home, agy_binary, warmup_timeout_seconds)
            access_token = _extract_access_token(source_home)
            load_response = _cloudcode_request(
                access_token,
                CODE_ASSIST_LOAD_PATH,
                {
                    "metadata": {
                        "ideType": "ANTIGRAVITY",
                        "platform": "PLATFORM_UNSPECIFIED",
                        "pluginType": "GEMINI",
                    }
                },
            )

        project_id = _extract_project_id(load_response, source_home)
        if not project_id:
            raise ValueError("Cloud Code project id is unavailable.")

        quota_response = _cloudcode_request(access_token, CODE_ASSIST_QUOTA_SUMMARY_PATH, {"project": project_id})
        usage_families, bucket_count = _parse_quota_families_from_summary(quota_response)
        if any(windows["short"].get("status") != "known" for windows in usage_families.values()):
            try:
                model_quota = _cloudcode_request(access_token, CODE_ASSIST_QUOTA_PATH, {"project": project_id})
            except (OSError, ValueError):
                model_quota = None
            if isinstance(model_quota, dict):
                model_families, model_bucket_count = _parse_quota_families_from_model_buckets(model_quota)
                usage_families = _merge_missing_usage_windows(usage_families, model_families)
                bucket_count += model_bucket_count
        short_window = usage_families["gemini"]["short"]
        weekly_window = usage_families["gemini"]["weekly"]
        plan_info = load_response.get("planInfo")
        plan_type = plan_info.get("planType") if isinstance(plan_info, dict) else None
        monthly = plan_info.get("monthlyPromptCredits") if isinstance(plan_info, dict) else None
        available = load_response.get("availablePromptCredits")

        result = UsageRefreshResult(
            account=account_name,
            source_home=str(source_home),
            project_id=project_id,
            plan_type=plan_type if isinstance(plan_type, str) else None,
            prompt_credits_available=available if isinstance(available, (int, float)) else None,
            prompt_credits_monthly=monthly if isinstance(monthly, (int, float)) else None,
            short_usage_status=short_window.get("status", "unknown"),
            short_usage_value=short_window.get("value"),
            short_reset_at=short_window.get("reset_at"),
            weekly_usage_status=weekly_window.get("status", "unknown"),
            weekly_usage_value=weekly_window.get("value"),
            weekly_reset_at=weekly_window.get("reset_at"),
            usage_families=usage_families,
            bucket_count=bucket_count,
        )

        refreshed_at = utc_now()
        refreshed_identity = detect_profile_identity(account_dir(paths, account_name))
        if not refreshed_identity.get("account_name") and isinstance(access_token, str) and access_token.strip():
            try:
                live_identity = _best_effort_live_identity(access_token.strip())
                if live_identity:
                    refreshed_identity = live_identity
            except (PermissionError, ValueError):
                pass
        with manager_lock(paths):
            state = sync_state_from_disk(paths, load_state(paths))
            meta = state["accounts"].get(account_name)
            if meta is None:
                raise ValueError(f"Account not found: {account_name}")
            # A warmup may refresh the saved token. Publish it only if the
            # same account is still active and agy has not updated live auth.
            if live_home is not None and initial_live_token is not None and state.get("active") == account_name:
                live_token = _oauth_token_path(live_home)
                saved_token = _oauth_token_path(source_home)
                if live_token.is_file() and saved_token.is_file() and live_token.read_bytes() == initial_live_token:
                    shutil.copy2(saved_token, live_token)
            meta["usage_families"] = result.usage_families
            meta["usage_source"] = "cloud_code"
            meta["health_status"] = "healthy"
            meta["last_live_check_at"] = _normalize_timestamp(refreshed_at)
            meta["last_live_check_error"] = None
            meta["refresh_fail_count"] = 0
            policy_seconds = int(meta.get("refresh_policy_seconds", DEFAULT_REFRESH_POLICY_SECONDS) or DEFAULT_REFRESH_POLICY_SECONDS)
            meta["next_live_check_at"] = _normalize_timestamp(refreshed_at + timedelta(seconds=policy_seconds))
            meta["identity"] = refreshed_identity
            _sync_legacy_usage_fields(meta)
            save_state(paths, state)

        ensure_active_account(paths)
        return result
    except Exception as exc:
        _persist_refresh_failure(paths, account_name, str(exc))
        try:
            ensure_active_account(paths)
        except ValueError:
            pass
        raise


def _decode_jwt_payload(token: str) -> dict | None:
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload + padding)
        return json.loads(decoded.decode("utf-8"))
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _identity_from_payload(payload: dict, source: str) -> dict | None:
    if not isinstance(payload, dict):
        return None
    email = payload.get("email")
    name = payload.get("name")
    subject = payload.get("sub") or payload.get("id")
    account_name = None
    if isinstance(email, str) and email.strip():
        account_name = email.strip()
    elif isinstance(name, str) and name.strip():
        account_name = name.strip()
    elif isinstance(subject, str) and subject.strip():
        account_name = subject.strip()
    if not account_name:
        return None
    identity = {
        "account_name": account_name,
        "source": source,
    }
    if isinstance(email, str) and email.strip():
        identity["email"] = email.strip()
    if isinstance(name, str) and name.strip():
        identity["display_name"] = name.strip()
    if isinstance(subject, str) and subject.strip():
        identity["subject"] = subject.strip()
    return identity


def _identity_from_google_accounts(google_accounts: dict | list) -> dict | None:
    if isinstance(google_accounts, dict):
        active = google_accounts.get("active")
        if isinstance(active, str) and active.strip():
            identity = {
                "account_name": active.strip(),
                "source": "google_accounts.json.active",
            }
            if "@" in active:
                identity["email"] = active.strip()
            return identity
        accounts = google_accounts.get("accounts") or google_accounts.get("old")
        if isinstance(accounts, list):
            for entry in accounts:
                if isinstance(entry, str) and entry.strip() and "@" in entry:
                    return {
                        "account_name": entry.strip(),
                        "email": entry.strip(),
                        "source": "google_accounts.json.accounts",
                    }
                if isinstance(entry, dict):
                    identity = _identity_from_payload(entry, "google_accounts.json.accounts")
                    if identity:
                        return identity
    elif isinstance(google_accounts, list):
        for entry in google_accounts:
            if isinstance(entry, dict):
                identity = _identity_from_payload(entry, "google_accounts.json")
                if identity:
                    return identity
            elif isinstance(entry, str) and entry.strip() and "@" in entry:
                return {
                    "account_name": entry.strip(),
                    "email": entry.strip(),
                    "source": "google_accounts.json",
                }
    return None


def _identity_from_oauth_creds(oauth_creds: dict) -> dict | None:
    if not isinstance(oauth_creds, dict):
        return None
    direct_identity = _identity_from_payload(oauth_creds, "oauth_creds.json")
    if direct_identity:
        return direct_identity
    for key in ("user", "user_info", "userinfo", "profile"):
        nested = oauth_creds.get(key)
        if isinstance(nested, dict):
            nested_identity = _identity_from_payload(nested, f"oauth_creds.json.{key}")
            if nested_identity:
                return nested_identity
    for token_key in ("id_token", "token", "access_token"):
        token_value = oauth_creds.get(token_key)
        if isinstance(token_value, str) and token_value.strip() and token_value.count(".") >= 2:
            payload = _decode_jwt_payload(token_value.strip())
            identity = _identity_from_payload(payload or {}, f"oauth_creds.json.{token_key}")
            if identity:
                return identity
    return None


def _identity_from_antigravity_token(token_state: dict) -> dict | None:
    if not isinstance(token_state, dict):
        return None
    direct_identity = _identity_from_payload(token_state, "antigravity-oauth-token")
    if direct_identity:
        return direct_identity
    token = token_state.get("token")
    if isinstance(token, dict):
        token_identity = _identity_from_payload(token, "antigravity-oauth-token.token")
        if token_identity:
            return token_identity
        for token_key in ("id_token", "access_token"):
            token_value = token.get(token_key)
            if isinstance(token_value, str) and token_value.strip() and token_value.count(".") >= 2:
                payload = _decode_jwt_payload(token_value.strip())
                identity = _identity_from_payload(payload or {}, f"antigravity-oauth-token.token.{token_key}")
                if identity:
                    return identity
    return None


def _iter_antigravity_log_files(home_root: Path) -> list[Path]:
    base_dir = home_root / ".gemini" / "antigravity-cli"
    candidates: list[Path] = []
    cli_log = base_dir / "cli.log"
    if cli_log.is_file():
        candidates.append(cli_log)
    log_dir = base_dir / "log"
    if log_dir.is_dir():
        try:
            log_files = sorted(
                (path for path in log_dir.iterdir() if path.is_file()),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            log_files = []
        candidates.extend(log_files)
    return candidates


def _identity_from_antigravity_logs(source_dir: Path) -> dict | None:
    home_root = _resolve_home_source(source_dir)
    for path in _iter_antigravity_log_files(home_root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in reversed(text.splitlines()):
            match = APPLY_AUTH_EMAIL_PATTERN.search(line)
            if match:
                email = match.group(1).strip()
                if email:
                    return {
                        "account_name": email,
                        "email": email,
                        "source": f"antigravity-cli.log:{path.name}",
                    }
            if "Cache(userInfo)" in line:
                match = EMAIL_PATTERN.search(line)
                if match:
                    email = match.group(0).strip()
                    if email:
                        return {
                            "account_name": email,
                            "email": email,
                            "source": f"antigravity-cli.log:{path.name}",
                        }
    return None


def _best_effort_live_identity(access_token: str) -> dict | None:
    userinfo = _google_userinfo_request(access_token)
    return _identity_from_payload(userinfo, "google_userinfo")


def _best_effort_saved_profile_identity(source_dir: Path) -> dict:
    identity = detect_profile_identity(source_dir)
    if identity.get("account_name"):
        return identity
    log_identity = _identity_from_antigravity_logs(source_dir)
    if log_identity:
        return log_identity
    home_source = _resolve_home_source(source_dir)
    try:
        access_token = _extract_access_token(home_source)
    except ValueError:
        return identity
    if not isinstance(access_token, str) or not access_token.strip():
        return identity
    try:
        live_identity = _best_effort_live_identity(access_token.strip())
    except (PermissionError, ValueError, urllib.error.URLError):
        return identity
    return live_identity or identity


def detect_profile_identity(source_dir: Path) -> dict:
    profile_source = _resolve_profile_source(source_dir)
    google_accounts = _read_json_if_exists(profile_source / "google_accounts.json")
    if google_accounts is not None:
        identity = _identity_from_google_accounts(google_accounts)
        if identity:
            return identity

    google_account_id = _read_text_if_exists(profile_source / "google_account_id")
    if google_account_id:
        identity = {
            "account_name": google_account_id,
            "source": "google_account_id",
        }
        if "@" in google_account_id:
            identity["email"] = google_account_id
        return identity

    oauth_creds = _read_json_if_exists(profile_source / "oauth_creds.json")
    if isinstance(oauth_creds, dict):
        identity = _identity_from_oauth_creds(oauth_creds)
        if identity:
            return identity

    try:
        token_state = _load_antigravity_token_state(_resolve_home_source(source_dir))
    except ValueError:
        token_state = None
    if isinstance(token_state, dict):
        identity = _identity_from_antigravity_token(token_state)
        if identity:
            return identity
    identity = _identity_from_antigravity_logs(source_dir)
    if identity:
        return identity

    return {
        "account_name": None,
        "source": "unavailable",
    }


def normalize_account_storage_name(value: str) -> str:
    cleaned = value.strip().replace("/", "_").replace("\\", "_")
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        raise ValueError("Detected account name is empty.")
    if cleaned in {".", ".."}:
        raise ValueError("Detected account name is not usable as a storage path.")
    return cleaned


def next_available_account_name(paths: ManagerPaths, base_name: str) -> str:
    candidate = base_name
    suffix = 2
    while account_dir(paths, candidate).exists():
        candidate = f"{base_name}.{suffix}"
        suffix += 1
    return candidate


def _update_account_identity(state: dict, name: str, identity: dict) -> None:
    meta = state["accounts"].setdefault(name, {})
    meta["identity"] = identity


def refresh_account_identity(paths: ManagerPaths, name: str) -> dict:
    identity = _best_effort_saved_profile_identity(account_dir(paths, name))
    if not identity.get("account_name"):
        try:
            live_dir = get_live_dir(load_state(paths))
            probe = probe_profile_identity_via_usage(
                account_dir(paths, name),
                live_dir=live_dir,
            )
            if probe.get("account_name"):
                identity = probe
        except (ValueError, subprocess.TimeoutExpired):
            pass
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        if name not in state["accounts"]:
            raise ValueError(f"Account not found: {name}")
        _update_account_identity(state, name, identity)
        save_state(paths, state)
    return identity


def get_account_identity(paths: ManagerPaths, name: str | None = None) -> tuple[str, dict]:
    state = sync_state_from_disk(paths, load_state(paths))
    resolved_name = name or state.get("active")
    if not resolved_name:
        raise ValueError("No active account is set.")
    if resolved_name not in state["accounts"]:
        raise ValueError(f"Account not found: {resolved_name}")
    cached = state["accounts"][resolved_name].get("identity")
    if isinstance(cached, dict) and cached.get("account_name"):
        return resolved_name, cached
    return resolved_name, refresh_account_identity(paths, resolved_name)


def _usage_rows(output: str):
    """Read structured quota buckets or legacy tab-separated limits."""
    if output.lstrip().startswith("{"):
        data = json.loads(output)
        for key in ("command", "data", "groups"):
            data = data.get(key) if isinstance(data, dict) else None
        for group in data if isinstance(data, list) else []:
            if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
                continue
            for bucket in group["buckets"]:
                if not isinstance(bucket, dict):
                    continue
                fraction = bucket.get("remaining_fraction")
                if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                    continue
                yield (group.get("name"), bucket.get("name") or bucket.get("window"),
                       round(fraction * 100, 6), bucket.get("reset_time"), bucket.get("window"))
        return
    for line in output.splitlines():
        fields = line.split("\t")  # An empty final column means no reset was supplied.
        if len(fields) != 4:
            continue
        pool, label, remaining, reset = (field.strip() for field in fields)
        if not pool or not label or not re.fullmatch(r"\d+(?:\.\d+)?%", remaining):
            continue
        yield pool, label, float(remaining[:-1]), reset, None


def _parse_usage_pools(output: str) -> dict:
    pools: dict = {}
    for pool, label, value, reset, window in _usage_rows(output):
        if not all(isinstance(s, str) and s.strip() for s in (pool, label)) or not 0 <= value <= 100:
            continue
        if reset is not None and not isinstance(reset, str):
            continue
        try:
            reset_at = _normalize_timestamp(reset or None)
        except (ValueError, OverflowError):
            continue
        if not window:
            lowered = label.casefold()
            if "weekly" in lowered:
                window = "weekly"
            elif "five hour" in lowered or lowered == "5h":
                window = "5h"
        pools.setdefault(pool, []).append({
            "label": label, "remaining_percent": value, "reset_at": reset_at,
            **({"window": window} if isinstance(window, str) else {}),
        })
    if not pools:
        raise ValueError("agy /usage returned no recognized quota rows; cached quotas were preserved.")
    return pools


def _pool_family(name):
    return {"gemini models": "gemini", "claude and gpt models": "other"}.get(name.casefold())


def _pool_replacement_ready(meta, policy, now):
    """Apply family cooldowns to known pools without disabling independent pools."""
    evaluation = evaluate_quota_policy(meta, policy, now)
    if not evaluation["replacement_usable"]:
        return False
    usable = (status == "available" and not _family_cooldown_active(meta, _pool_family(name), now)
              for name, status in evaluation["pools"].items())
    return all(usable) if policy["match"] == "any" else any(usable)


def _families_from_pools(pools: dict) -> dict:
    """Project only the two shared pools into the compatibility API."""
    families = _default_usage_families()
    for pool, limits in pools.items():
        family = _pool_family(pool)
        if not family:
            continue
        for limit in limits:
            key = {"5h": "short", "weekly": "weekly"}.get(limit.get("window"))
            if key:
                families[family][key] = {
                    "status": "known", "value": limit["remaining_percent"], "reset_at": limit["reset_at"],
                }
    return families


def get_quota_policy(paths: ManagerPaths) -> dict:
    return _quota_policy(load_state(paths).get("quota_policy"))


def decide_quota_failover(
    state: dict, *, family: str = "gemini", window: str = "either",
    threshold_percent: float | None = None,
    allow_automatic: bool = True, exhaustion: bool = False, now: datetime | None = None,
    allow_legacy: bool = False,
) -> QuotaDecision:
    """Evaluate cached evidence without changing accounts, making requests or taking locks.

    Manager Manual mode always requires approval. Callers can also opt out
    of automatic switching. Family checks use the saved threshold unless
    explicitly overridden. Standalone checks can accept untimed legacy
    metadata. Named pools and verified exhaustion always require fresh data.
    Exhaustion additionally requires zero quota for the model in use and
    requires that same family on the replacement.
    """
    family = _normalize_usage_family(family)
    if window not in ("either", *USAGE_WINDOW_NAMES):
        raise ValueError("Invalid quota window.")
    if threshold_percent is None:
        threshold_percent = _state_switch_policy(state)["family_thresholds"][family]
    if type(threshold_percent) not in (int, float) or not 0 <= threshold_percent <= 100:
        raise ValueError("Invalid quota threshold.")
    policy = _quota_policy(state.get("quota_policy"))
    if not policy["enabled"]:
        return QuotaDecision("disabled", policy, {}, family, False)
    pools = policy["configured"]
    source = "pools" if pools else "family"
    automatic = (allow_automatic is True and get_switch_mode(state) == "auto"
                 and (not pools or bool(policy["pools"])))
    readings = {}
    active, accounts = state.get("active"), state.get("accounts")
    meta = accounts.get(active) if isinstance(active, str) and active and isinstance(accounts, dict) else None
    now = now or utc_now()
    legacy = (allow_legacy and not pools and not exhaustion and isinstance(meta, dict)
              and meta.get("quota_pools_refreshed_at") is None)
    if isinstance(meta, dict) and now.tzinfo and _quota_current(meta, policy, now, allow_legacy=legacy):
        if pools:
            result = evaluate_quota_policy(meta, policy, now)
            if result["triggered"]:
                readings = result["limiting"]
        elif not exhaustion:
            readings = _family_quota_readings(meta, family, window, threshold_percent, now, allow_legacy=legacy)
        if exhaustion:
            if not _is_family_quota_exhausted(meta, now, threshold_percent=0, family=family):
                readings = {}
            elif not pools:
                # A verified zero still blocks the model even without a reported reset.
                label = "Gemini" if family == "gemini" else "Claude/GPT"
                readings = {label: {"window": None, "remaining_percent": 0}}
    return QuotaDecision(source, policy if pools else None, readings,
                         family if exhaustion or not pools else None, automatic)


def _quota_current(meta, policy, now, *, allow_legacy=False):
    value = meta.get("quota_pools_refreshed_at")
    if allow_legacy and value is None:
        # Family-only callers may provide untimed legacy windows. Never
        # treat a malformed, future or stale timestamp as an untimed one.
        value = meta.get("last_live_check_at")
        if value is None:
            return True
    checked = _quota_timestamp(value)
    return checked is not None and 0 <= (now - checked).total_seconds() <= policy["max_age_seconds"]


def _family_quota_readings(meta, family, window, threshold, now, *, allow_legacy=False):
    lowest = None
    for name, reading in _usage_windows_for_family(meta, family).items():
        if window not in ("either", name):
            continue
        value = _coerce_usage_value(reading["value"]) if allow_legacy else reading["value"]
        reset = _quota_timestamp(reading["reset_at"])
        if (reading["status"] == "known" and type(value) in (int, float) and 0 <= value <= threshold
                and ((reset and reset > now) or (allow_legacy and reading["reset_at"] is None))):
            if lowest is None or value < lowest[1]:
                lowest = name, value
    if lowest is None:
        return {}
    label = "Gemini" if family == "gemini" else "Claude/GPT"
    return {label: {"window": "weekly" if lowest[0] == "weekly" else "5h",
                    "remaining_percent": lowest[1]}}


def update_quota_policy(paths: ManagerPaths, **changes) -> dict:
    allowed = {"enabled", "pools", "match", "threshold_percent", "max_age_seconds"}
    if set(changes) - allowed:
        raise ValueError("Unknown quota policy field.")
    with manager_lock(paths):
        state = load_state(paths)
        raw = {**_quota_policy(state.get("quota_policy")), **changes}
        # Toggling failover alone must preserve the family or named-pool rule.
        if set(changes) - {"enabled"}:
            raw["configured"] = True
        policy = _quota_policy(raw)
        for key in changes:
            if raw[key] != policy[key] and key != "pools":
                raise ValueError(f"Invalid quota policy field: {key}")
        if "pools" in changes and (not isinstance(changes["pools"], list) or
                                   any(not isinstance(x, str) or not x.strip() for x in changes["pools"])):
            raise ValueError("Pools must be a list of nonempty names.")
        if policy["configured"] and policy["enabled"] and not policy["pools"]:
            raise ValueError("Select at least one quota pool before enabling quota failover.")
        state["quota_policy"] = policy
        save_state(paths, state)
    return policy


def _family_standby_ready(meta, family, threshold, now):
    for window in _usage_windows_for_family(meta, family).values():
        reset = _quota_timestamp(window.get("reset_at"))
        value = _coerce_usage_value(window.get("value"))
        if (window.get("status") != "known" or value is None or not threshold < value <= 100
                or not reset or reset <= now):
            return False
    return True


def _select_quota_standby(paths, state, *, required_family=None, minimum=0, can_resume=None):
    """Choose a verified replacement and, if needed, a single standby to refresh.

    A session owner may veto a profile that cannot resume its history. Account
    eligibility, quota checks and ranking always belong to the manager.
    """
    policy = _quota_policy(state.get("quota_policy"))
    family = required_family
    threshold = max(minimum, _state_switch_policy(state)["family_thresholds"][family]) if family else 0
    now = utc_now()
    candidates, verified = [], []
    stale = None
    for name in _eligible_switch_candidates(state, exclude=state.get("active")):
        meta = state["accounts"][name]
        if family and _family_cooldown_active(meta, family, now):
            continue
        if can_resume is not None:
            check = verify_account(paths, name, meta)
            if (not check["has_access_token"] or check["problem_status"] in {"disabled", "cooldown", "logged_out"}
                    or not can_resume(name)):
                continue
        elif _derive_health_status(paths, name, meta) in {"auth_missing", "auth_expired", "disabled", "cooldown"}:
            continue
        candidates.append(name)
        if not _quota_current(meta, policy, now):
            if stale is None:
                stale = name
            continue
        if policy["enabled"] and policy["configured"]:
            if not _pool_replacement_ready(meta, policy, now):
                continue
        elif family is None:
            continue
        if family is None or _family_standby_ready(meta, family, threshold, now):
            verified.append(name)
    ranked = dict(state, accounts={name: state["accounts"][name] for name in verified})
    selected = _best_switch_candidate(paths, ranked, required_family=family) if verified else None
    return selected, candidates, None if selected else stale


def _pool_shortfall(state, candidates):
    policy = _quota_policy(state.get("quota_policy"))
    # ANY needs every pool to recover. ALL needs just one available pool.
    any_low = policy["match"] == "any"
    zero_blocks = any if any_low else all
    ready_at = max if any_low else min
    now = utc_now()
    resets = []
    exhausted = True
    for name in candidates:
        result = evaluate_quota_policy(state["accounts"][name], policy, now)
        if not result["triggered"]:
            return "unverified", None
        limits = result["limiting"].values()
        exhausted = exhausted and zero_blocks(row["remaining_percent"] == 0 for row in limits)
        resets.append(ready_at(_quota_timestamp(row["last_reset_at"]) for row in limits))
    return ("no_quota" if exhausted else "low_quota"), min(resets).isoformat()


def _standby_shortfall(state, candidates, family, minimum, *, allow_legacy=False):
    """Explain a rejected selection without treating unknown usage as exhaustion."""
    if not state["accounts"]:
        return "no_account", None
    if state.get("active") not in state["accounts"]:
        return "no_selection", None
    if not candidates:
        return "no_standby", None
    if family is None:
        return _pool_shortfall(state, candidates)
    threshold = max(minimum, _state_switch_policy(state)["family_thresholds"][family])
    policy = _quota_policy(state.get("quota_policy"))
    now = utc_now()
    resets = []
    exhausted = True
    for name in candidates:
        meta = state["accounts"][name]
        if not _quota_current(meta, policy, now, allow_legacy=allow_legacy):
            return "unverified", None
        limits = []
        for window in _usage_windows_for_family(meta, family).values():
            value = window.get("value")
            reset = _quota_timestamp(window.get("reset_at"))
            if (window.get("status") == "known" and type(value) in (int, float)
                    and 0 <= value <= threshold and reset and reset > now):
                limits.append((value, reset))
        if not limits:
            return "unverified", None
        exhausted = exhausted and any(value == 0 for value, _ in limits)
        # Each standby needs all of its limiting windows to reset.
        resets.append(max(reset for _, reset in limits))
    return ("no_quota" if exhausted else "low_quota"), min(resets).isoformat()


def _relay_has_sessions(paths: ManagerPaths, state: dict) -> bool:
    """A live registration requires worker coordination before automatic changes.

    Called under the manager lock. A disabled feature, stale directory or
    registration belonging to a different manager cannot hold up failover.
    """
    if not _feature_flags(state)["relay"] or not sys.platform.startswith("linux"):
        return False
    root = paths.root / "relay"
    if not root.is_dir():
        return False
    from agy_cli_manager.relay.runtime import registrations

    return any(registrations(run.parent) for run in root.glob("*/running"))


def get_account_quota_pools(paths: ManagerPaths, name: str | None = None) -> dict:
    state = sync_state_from_disk(paths, load_state(paths))
    account_name, _source = _resolve_usage_refresh_target(paths, state, name)
    meta = state["accounts"][account_name]
    return {
        "account": account_name,
        "pools": meta.get("quota_pools", {}),
        "refreshed_at": meta.get("quota_pools_refreshed_at"),
        "source": "agy /usage" if meta.get("quota_pools_refreshed_at") else None,
        "evaluation": evaluate_quota_policy(meta, state.get("quota_policy")),
    }


def refresh_account_quota_pools(
    paths: ManagerPaths, name: str | None = None,
    agy_binary: str | None = None, timeout_seconds: int = 30,
) -> dict:
    """Explicit non-PTY refresh; distinct pools do not change routing policy."""
    if timeout_seconds <= 0:
        raise ValueError("Quota refresh timeout must be positive.")
    resolved_binary = resolve_agy_binary(agy_binary)
    # Serialize against replacing/removing this profile while agy uses its home.
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        account_name, _source = _resolve_usage_refresh_target(paths, state, name)
        _refresh_native_locked(paths, account_name, resolved_binary, timeout_seconds)
    ensure_active_account(paths)
    return get_account_quota_pools(paths, account_name)


def _refresh_native_locked(
    paths: ManagerPaths, account_name: str, resolved_binary: str, timeout_seconds: int,
    *, environment: dict | None = None,
) -> UsageRefreshResult:
    """Save a single agy response for the table, pool view and both policy modes."""
    source_home = account_dir(paths, account_name)
    if not profile_has_login_artifacts(source_home / ".gemini"):
        raise ValueError(f"Saved account has no usable credential: {account_name}")
    env = (os.environ if environment is None else environment).copy()
    env["HOME"] = str(source_home)
    for variable, directory in (
        ("XDG_CONFIG_HOME", ".config"), ("XDG_DATA_HOME", ".local/share"),
        ("XDG_CACHE_HOME", ".cache"), ("XDG_STATE_HOME", ".local/state"),
    ):
        env[variable] = str(source_home / directory)
    if sys.platform.startswith("linux"):
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/agy-cli-manager-isolated-no-keyring"
    try:
        deadline = time.monotonic() + timeout_seconds

        def run(*args):
            return subprocess.run(
                [resolved_binary, *args], cwd=source_home, env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=max(0, deadline - time.monotonic()), check=False,
            )

        # Older agy builds may interpret "usage" as a prompt. Probe only
        # the local version, never repeat a live request on failure.
        version = run("--version")
        match = re.search(r"\bv?(\d+)\.(\d+)\.(\d+)\b", version.stdout) if version.returncode == 0 else None
        if match and tuple(map(int, match.groups())) >= (1, 5, 22):
            proc = run("usage", "--json")
        else:
            proc = run("-p", "/usage")
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"agy /usage timed out after {timeout_seconds} seconds.") from exc
    except OSError as exc:
        raise ValueError("Unable to launch agy /usage.") from exc
    if proc.returncode != 0:
        raise ValueError(f"agy /usage failed with exit code {proc.returncode}; cached quotas were preserved.")
    pools = _parse_usage_pools(proc.stdout)
    # Reload because the profile's token may have been refreshed by agy.
    state = sync_state_from_disk(paths, load_state(paths))
    meta = state["accounts"][account_name]
    meta["quota_pools"] = pools
    now = utc_now()
    meta["quota_pools_refreshed_at"] = now.isoformat()
    meta["usage_source"] = "agy"
    families = _families_from_pools(pools)
    meta["usage_families"] = families
    _sync_legacy_usage_fields(meta)
    meta["health_status"] = "healthy"
    meta["last_live_check_at"] = now.isoformat()
    meta["last_live_check_error"] = None
    meta["refresh_fail_count"] = 0
    seconds = int(meta.get("refresh_policy_seconds") or DEFAULT_REFRESH_POLICY_SECONDS)
    meta["next_live_check_at"] = (now + timedelta(seconds=seconds)).isoformat()
    save_state(paths, state)
    short, weekly = families["gemini"]["short"], families["gemini"]["weekly"]
    return UsageRefreshResult(
        account=account_name, source_home=str(source_home), project_id=_extract_project_id({}, source_home),
        plan_type=None, prompt_credits_available=None, prompt_credits_monthly=None,
        short_usage_status=short["status"], short_usage_value=short["value"], short_reset_at=short["reset_at"],
        weekly_usage_status=weekly["status"], weekly_usage_value=weekly["value"], weekly_reset_at=weekly["reset_at"],
        usage_families=families, bucket_count=sum(map(len, pools.values())),
    )


def probe_profile_identity_via_usage(
    source_dir: Path,
    agy_binary: str | None = None,
    timeout_seconds: int = 30,
    live_dir: Path | None = None,
) -> dict:
    resolved_binary = resolve_agy_binary(agy_binary)
    source_home = _resolve_home_source(source_dir)
    profile_source = _resolve_profile_source(source_dir)
    if not profile_has_login_artifacts(profile_source):
        raise ValueError(f"Profile source is missing required auth files: {profile_source}")
    # Each saved account is already a complete home. Probing it directly keeps
    # the shared live home and the manager runtime untouched during switches.
    del live_dir
    env = os.environ.copy()
    env["HOME"] = str(source_home)
    env["PATH"] = env.get("PATH", "/bin:/usr/bin:/usr/local/bin")
    if sys.platform.startswith("linux"):
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/agy-cli-manager-isolated-no-keyring"

    proc = subprocess.run(
        [resolved_binary, "-p", "/usage"],
        cwd=source_home,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    output = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
    if proc.returncode != 0:
        tail = "\n".join(output.splitlines()[-8:]) if output else "no output"
        raise ValueError(f"agy /usage failed with exit code {proc.returncode}: {tail}")

    match = EMAIL_PATTERN.search(output)
    if match:
        return {
            "account_name": match.group(0),
            "source": "agy:/usage",
        }
    return {
        "account_name": None,
        "source": "agy:/usage",
        "raw_hint": "\n".join(output.splitlines()[:8]),
    }


def resolve_login_profile_identity(
    source_dir: Path,
    agy_binary: str | None = None,
    live_dir: Path | None = None,
) -> dict:
    identity = _best_effort_saved_profile_identity(source_dir)
    if identity.get("account_name"):
        return identity
    try:
        probe = probe_profile_identity_via_usage(
            source_dir,
            agy_binary=agy_binary,
            timeout_seconds=30,
            live_dir=live_dir,
        )
    except (ValueError, subprocess.TimeoutExpired):
        return identity
    if probe.get("account_name"):
        return probe
    return identity


def profile_has_login_artifacts(profile_dir: Path) -> bool:
    return any(
        all((profile_dir / name).is_file() for name in artifact_set)
        for artifact_set in LOGIN_ARTIFACT_SETS
    )


def _derive_health_status(paths: ManagerPaths, name: str, meta: dict) -> str:
    if not meta.get("enabled", True):
        return "disabled"
    cooldown_until = parse_timestamp(meta.get("cooldown_until"))
    if cooldown_until and cooldown_until > utc_now():
        return "cooldown"
    account_path = account_dir(paths, name)
    profile_source = _resolve_profile_source(account_path)
    if not profile_has_login_artifacts(profile_source):
        return "auth_missing"
    try:
        source_home = _resolve_home_source(account_path)
        _extract_access_token(source_home)
        if _token_expiry_due(source_home):
            if not _has_refresh_token(source_home):
                return "auth_expired"
            return "stale"
    except ValueError:
        return "auth_missing"
    if meta.get("last_live_check_error"):
        return "refresh_failed"
    next_live_check_at = parse_timestamp(meta.get("next_live_check_at"))
    if next_live_check_at and next_live_check_at <= utc_now():
        return "stale"
    if meta.get("last_live_check_at"):
        return "healthy"
    return "ready"


def verify_account(paths: ManagerPaths, name: str, meta: dict) -> dict:
    account_path = account_dir(paths, name)
    profile_source = _resolve_profile_source(account_path)
    source_home = _resolve_home_source(account_path)
    enabled = bool(meta.get("enabled", True))
    cooldown_until = parse_timestamp(meta.get("cooldown_until"))
    has_artifacts = profile_has_login_artifacts(profile_source)
    has_access_token = False
    has_refresh_token = False
    access_token_expired = False

    if has_artifacts:
        try:
            _extract_access_token(source_home)
            has_access_token = True
        except ValueError:
            has_access_token = False
        try:
            has_refresh_token = _has_refresh_token(source_home)
        except ValueError:
            has_refresh_token = False
        try:
            access_token_expired = _token_expiry_due(source_home)
        except ValueError:
            access_token_expired = False

    health_status = _derive_health_status(paths, name, meta)
    problem_status = "ok"
    recommended_action = "none"
    summary = "Ready for use."

    if not enabled:
        problem_status = "disabled"
        recommended_action = "enable"
        summary = "Account is disabled."
    elif cooldown_until and cooldown_until > utc_now():
        problem_status = "cooldown"
        recommended_action = "wait"
        summary = f"Account is in cooldown until {cooldown_until.isoformat()}."
    elif not has_artifacts or not has_access_token:
        problem_status = "missing_auth"
        recommended_action = "relogin"
        summary = "Managed credentials are missing or invalid."
    elif health_status == "auth_expired" or (has_access_token and access_token_expired and not has_refresh_token):
        problem_status = "logged_out"
        recommended_action = "relogin"
        summary = "Access token is expired and no refresh token is available."
    elif meta.get("last_live_check_error"):
        problem_status = "refresh_failed"
        recommended_action = "refresh"
        summary = f"Last live check failed: {meta.get('last_live_check_error')}"
    elif health_status == "stale":
        problem_status = "stale"
        recommended_action = "refresh"
        summary = "Cached live status is stale; refresh is recommended."

    return {
        "name": name,
        "problem_status": problem_status,
        "recommended_action": recommended_action,
        "summary": summary,
        "health_status": health_status,
        "enabled": enabled,
        "has_login_artifacts": has_artifacts,
        "has_access_token": has_access_token,
        "has_refresh_token": has_refresh_token,
        "access_token_expired": access_token_expired,
        "cooldown_until": meta.get("cooldown_until"),
        "last_live_check_error": meta.get("last_live_check_error"),
        "proxy": _normalize_proxy_config(meta.get("proxy")),
    }


def verify_accounts(paths: ManagerPaths) -> dict:
    state = sync_state_from_disk(paths, load_state(paths))
    accounts = {}
    for name, meta in sorted(state["accounts"].items()):
        accounts[name] = verify_account(paths, name, meta)
    return {
        "active": state.get("active"),
        "switch_mode": get_switch_mode(state),
        "accounts": accounts,
    }


def sync_state_from_disk(paths: ManagerPaths, state: dict) -> dict:
    disk_accounts = {p.name for p in paths.accounts_dir.iterdir() if p.is_dir()}
    tracked = state["accounts"]

    for name in sorted(disk_accounts):
        account_path = paths.accounts_dir / name
        try:
            created_at = datetime.fromtimestamp(account_path.stat().st_mtime, timezone.utc).isoformat()
        except OSError:
            created_at = utc_now().isoformat()
        tracked.setdefault(
            name,
            {
                "enabled": True,
                "status": "standby",
                "last_error": None,
                "cooldown_until": None,
                "fail_count": 0,
                "created_at": created_at,
                "usage_windows": _default_usage_windows(),
                "usage_status": "unknown",
                "usage_value": None,
                "reset_at": None,
                "health_status": "unknown",
                "last_live_check_at": None,
                "last_live_check_error": None,
                "refresh_fail_count": 0,
                "next_live_check_at": None,
                "refresh_policy_seconds": DEFAULT_REFRESH_POLICY_SECONDS,
                "proxy": _default_proxy_config(),
            },
        )
        meta = tracked[name]
        meta.setdefault("created_at", created_at)
        meta.setdefault("usage_windows", _default_usage_windows())
        meta.setdefault("health_status", "unknown")
        meta.setdefault("last_live_check_at", None)
        meta.setdefault("last_live_check_error", None)
        meta.setdefault("refresh_fail_count", 0)
        meta.setdefault("next_live_check_at", None)
        meta.setdefault("refresh_policy_seconds", DEFAULT_REFRESH_POLICY_SECONDS)
        meta["proxy"] = _normalize_proxy_config(meta.get("proxy"))
        _sync_legacy_usage_fields(meta)
    for name in list(tracked):
        if name not in disk_accounts:
            tracked.pop(name, None)
            if state.get("active") == name:
                state["active"] = None

    active = state.get("active")
    for name, meta in tracked.items():
        cooldown_until = parse_timestamp(meta.get("cooldown_until"))
        in_cooldown = bool(cooldown_until and cooldown_until > utc_now())
        if name == active:
            meta["status"] = "active"
        elif not meta.get("enabled", True):
            meta["status"] = "disabled"
        elif in_cooldown:
            meta["status"] = "cooldown"
        else:
            meta["status"] = "standby"
    return state


def save_account_profile(paths: ManagerPaths, name: str, source_dir: Path, overwrite: bool = False) -> None:
    if not name.strip():
        raise ValueError("Account name cannot be empty.")
    source_dir = source_dir.resolve()
    if not source_dir.is_dir():
        raise ValueError(f"Source directory does not exist: {source_dir}")

    home_source = _resolve_home_source(source_dir)
    profile_source = _resolve_profile_source(source_dir)
    if not profile_source.exists() or not profile_source.is_dir():
        raise ValueError(f"Usable profile source not found in {source_dir}")
    if not profile_has_login_artifacts(profile_source):
        raise ValueError(f"Profile source is missing required auth files: {profile_source}")

    target = account_dir(paths, name)
    with manager_lock(paths):
        state = load_state(paths)
        _require_confirmed_profile(state)
        _require_stable_history(state)
        target_exists = target.exists()
        if target_exists:
            if not overwrite:
                raise ValueError(f"Account already exists: {name}")
            if state.get("active") == name:
                _stop_idle_relay_workers(paths, state)
            _clear_directory(target)
        else:
            target.mkdir(parents=True, exist_ok=False)
        _copy_account_profile(home_source, target)
        identity = _best_effort_saved_profile_identity(target)

        state = sync_state_from_disk(paths, state)
        if state.get("shared_conversations"):
            from agy_cli_manager.profile_history import history_home

            history_home(paths, state, target, create=True)
        previous_meta = state["accounts"].get(name, {})
        state["accounts"][name] = {
            "enabled": previous_meta.get("enabled", True),
            "status": previous_meta.get("status", "standby"),
            "last_error": None if overwrite else previous_meta.get("last_error"),
            "cooldown_until": None if overwrite else previous_meta.get("cooldown_until"),
            "fail_count": 0 if overwrite else previous_meta.get("fail_count", 0),
            "refresh_fail_count": 0 if overwrite else previous_meta.get("refresh_fail_count", 0),
            "created_at": previous_meta.get("created_at") or utc_now().isoformat(),
            "usage_families": _normalize_usage_families(previous_meta),
            "usage_windows": _normalize_usage_windows(previous_meta),
            "usage_status": previous_meta.get("usage_status", "unknown"),
            "usage_value": previous_meta.get("usage_value"),
            "reset_at": previous_meta.get("reset_at"),
            "health_status": previous_meta.get("health_status", "unknown"),
            "last_live_check_at": previous_meta.get("last_live_check_at"),
            "last_live_check_error": previous_meta.get("last_live_check_error"),
            "next_live_check_at": previous_meta.get("next_live_check_at"),
            "refresh_policy_seconds": int(previous_meta.get("refresh_policy_seconds", DEFAULT_REFRESH_POLICY_SECONDS) or DEFAULT_REFRESH_POLICY_SECONDS),
            "identity": identity,
            "proxy": _normalize_proxy_config(previous_meta.get("proxy")),
            "family_cooldowns": dict(previous_meta.get("family_cooldowns", {}))
            if isinstance(previous_meta.get("family_cooldowns"), dict)
            else {},
        }
        _sync_legacy_usage_fields(state["accounts"][name])
        if overwrite and state.get("active") == name:
            state = _activate_account_locked(paths, state, name)
        if not state.get("active"):
            try:
                state = _activate_account_locked(paths, state, name)
            except BaseException:
                state["accounts"].pop(name, None)
                if not target_exists:
                    shutil.rmtree(target, ignore_errors=True)
                raise
            save_state(paths, state)
        else:
            save_state(paths, state)


def add_account(paths: ManagerPaths, name: str, source_dir: Path) -> None:
    save_account_profile(paths, name, source_dir, overwrite=False)


def import_current(paths: ManagerPaths, name: str, source_dir: Path | None = None) -> None:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        _require_confirmed_profile(state)
        _require_stable_history(state)
        live_dir = source_dir or get_live_dir(state)
        if live_dir is None:
            raise ValueError("No source_dir provided and no live_dir configured.")
        profile_source = _resolve_profile_source(live_dir)
        configured_live = get_live_dir(state)
        is_live_source = configured_live is not None and profile_source.resolve() == configured_live.resolve()
        if not profile_has_login_artifacts(profile_source) and is_live_source:
            _capture_linux_live_credential(profile_source, state)
    add_account(paths, name, live_dir)


def _copy_active_runtime(paths: ManagerPaths, name: str) -> None:
    src = account_dir(paths, name)
    if not src.exists():
        raise ValueError(f"Account not found: {name}")
    if not profile_has_login_artifacts(_resolve_profile_source(src)):
        raise ValueError(f"Account {name} is missing required auth files")

    paths.runtime_dir.mkdir(parents=True, exist_ok=True)
    _copy_account_profile(src, paths.runtime_dir)


SWITCH_RECOVERY_MESSAGE = (
    "An interrupted relay switch left credentials unconfirmed. "
    "Run agy-cli-manager switch NAME to reapply the intended profile."
)


def _require_confirmed_profile(state: dict) -> None:
    if state.get("pending_relay_switch"):
        raise ValueError(SWITCH_RECOVERY_MESSAGE)


def _require_stable_history(state: dict) -> None:
    """Preserve the inputs needed to resume an interrupted history migration."""
    from agy_cli_manager.profile_history import MIGRATION, RESUME

    if MIGRATION in state:
        raise ValueError(RESUME)


def _sync_runtime_to_live_dir(paths: ManagerPaths, state: dict) -> None:
    live_dir = get_live_dir(state)
    if live_dir is None:
        return
    _copy_account_profile(paths.runtime_dir, live_dir.parent)


def _stop_idle_relay_workers(paths: ManagerPaths, state: dict) -> None:
    """Before replacing credentials, let each relay reap its own idle worker."""
    if (_feature_flags(state)["relay"] and sys.platform.startswith("linux")
            and (paths.root / "relay/idle").is_dir()):
        from agy_cli_manager.relay.persistent import retire_idle

        try:
            retire_idle(paths.root)
        except OSError as exc:
            raise ValueError("Could not confirm idle relay worker shutdown. Retry the switch.") from exc


def _activate_account_locked(paths: ManagerPaths, state: dict, name: str, *, relay_switch=None, commit=False) -> dict:
    _require_confirmed_profile(state)
    source_home = account_dir(paths, name)
    source_profile = _resolve_profile_source(source_home)
    if not source_home.exists() or not profile_has_login_artifacts(source_profile):
        raise ValueError(f"Account {name} is missing required auth files")

    _stop_idle_relay_workers(paths, state)
    live_dir = get_live_dir(state)
    backend = _effective_credential_backend(state)
    relay_root = paths.root if _feature_flags(state)["relay"] else None
    if backend == "secret-service" and _agy_processes_running(relay_root=relay_root):
        raise ValueError(
            "Refusing to switch the Linux Secret Service credential while agy is running. "
            "Close independent or unverified agy sessions and retry."
        )

    source_token = source_profile / MANAGED_PROFILE_FILES[0]
    live_token = live_dir / MANAGED_PROFILE_FILES[0] if live_dir is not None else None
    runtime_token = paths.runtime_dir / ".gemini" / MANAGED_PROFILE_FILES[0]
    live_snapshot = _snapshot_file(live_token) if live_token is not None else None
    runtime_snapshot = _snapshot_file(runtime_token)
    secret_snapshot = None

    if backend == "secret-service" and live_dir is not None:
        from agy_cli_manager.credential_store import (
            read_linux_live_credential,
            validate_antigravity_credential,
        )

        source_blob = validate_antigravity_credential(source_token.read_bytes())
        secret_snapshot = read_linux_live_credential(required=False)
    else:
        source_blob = None

    if state.get("active") != name and _feature_flags(state)["log-watch"]:
        remember_session_logs(paths.root, live_dir)
    # Publish intent only after preflight. The final state replacement commits
    # the new account and removes the marker together. No token is journaled.
    if relay_switch is not None:
        save_state(paths, dict(state, pending_relay_switch=relay_switch))
    # Log cursors belong to the credentials under which AGY started.
    publishing = False
    activation_id = str(uuid4()) if state.get("active") != name else state.get("activation_id")
    try:
        if source_blob is not None:
            from agy_cli_manager.credential_store import write_linux_live_credential

            write_linux_live_credential(source_blob)
        if live_dir is not None:
            _copy_account_profile(source_home, live_dir.parent)
        _copy_account_profile(source_home, paths.runtime_dir)
        activated = dict(state, active=name, activation_id=activation_id)
        # A request to leave the old profile cannot authorize a later switch.
        activated.pop("relay_graceful_pending", None)
        activated.pop("relay_switch_pause", None)
        activated = sync_state_from_disk(paths, activated)
        if commit:
            publishing = True
            save_state(paths, activated)
        return activated
    except BaseException:
        # An interrupt after os.replace has already committed this activation.
        if publishing and _read_state(paths).get("activation_id") == activation_id:
            raise
        restored = True
        if backend == "secret-service" and live_dir is not None:
            from agy_cli_manager.credential_store import restore_linux_live_credential

            try:
                restore_linux_live_credential(secret_snapshot)
            except BaseException:
                restored = False
        if live_token is not None and live_snapshot is not None:
            _restore_file(live_token, live_snapshot)
        _restore_file(runtime_token, runtime_snapshot)
        if relay_switch is not None and restored:
            save_state(paths, state)
        raise


def _record_coordinated_switch(state, intent, *, trigger, outcome):
    active = state["active"]
    previous = intent["previous_active"]
    details = dict(reason=intent.get("reason", "quota"), trigger=trigger, request_id=intent["request_id"],
                   required_family=intent["required_family"], previous_active=previous, active=active)
    _mark_switch_runtime(state, status="ready", started_at=intent["started_at"],
                         completed_at=utc_now().isoformat(), **details)
    _append_switch_history(state, outcome=outcome, cooldown_minutes=0,
                           switched_to=active if active != previous else None, **details)


def commit_coordinated_switch_locked(
    paths: ManagerPaths, state: dict, selected: str, *, request_id: str, required_family: str | None,
    reason: str, trigger: str, prepare_commit=None,
) -> dict:
    """Commit a verified selection after workers stop, under the caller's existing locks.

    The caller may update admission metadata in memory for the same atomic
    commit. The manager owns the credential journal, audit and rollback.
    """
    previous = state["active"]
    intent = dict(previous_active=previous, target=selected, request_id=request_id,
                  required_family=required_family, started_at=utc_now().isoformat(), reason=reason)
    state = _activate_account_locked(paths, state, selected, relay_switch=intent)
    try:
        if prepare_commit is not None:
            prepare_commit(state)
        _record_coordinated_switch(state, intent, trigger=trigger, outcome="switched")
        save_state(paths, state)
    except BaseException:
        # An interruption after atomic replacement already committed the switch.
        # Otherwise restore credentials without clearing the saved admission pause.
        saved = load_state(paths)
        if saved.get("pending_relay_switch") == intent:
            saved.pop("pending_relay_switch")
            _activate_account_locked(paths, dict(saved), previous)
            save_state(paths, saved)
        raise
    return state


def switch_account(paths: ManagerPaths, name: str) -> str:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        meta = state["accounts"].get(name)
        if meta is None:
            raise ValueError(f"Account not found: {name}")
        if not meta.get("enabled", True):
            raise ValueError(f"Account is disabled: {name}")
        cooldown_until = parse_timestamp(meta.get("cooldown_until"))
        if cooldown_until and cooldown_until > utc_now():
            raise ValueError(f"Account is in cooldown until {cooldown_until.isoformat()}: {name}")

        previous = state.get("active")
        # Only an explicit selection resolves an interrupted relay activation.
        # A failed retry leaves the on-disk marker in place.
        pending = state.pop("pending_relay_switch", None)
        state = _activate_account_locked(paths, state, name)
        if pending:
            _record_coordinated_switch(state, pending, trigger="relay-recovery", outcome="recovered")
        save_state(paths, state)
        return previous or ""


def switch_next(paths: ManagerPaths) -> str:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        candidates = _eligible_switch_candidates(state)
        if not candidates:
            raise ValueError("No enabled non-cooldown accounts available.")

        current = state.get("active")
        target = _best_switch_candidate(paths, state, exclude=current)
        if target is None and current in candidates and len(candidates) == 1:
            target = current
        if target is None:
            raise ValueError("No eligible standby account is available.")
        if len(candidates) == 1 and current == target:
            raise ValueError("Only one eligible account is available.")
        _activate_account_locked(paths, state, target, commit=True)
        return target


def get_status_snapshot(paths: ManagerPaths) -> dict:
    state = sync_state_from_disk(paths, load_state(paths))
    snapshot_accounts = {}
    for name, meta in sorted(state["accounts"].items()):
        derived_health_status = _derive_health_status(paths, name, meta)
        snapshot_accounts[name] = {
            "enabled": bool(meta.get("enabled", True)),
            "status": meta.get("status", "standby"),
            "last_error": meta.get("last_error"),
            "cooldown_until": meta.get("cooldown_until"),
            "fail_count": int(meta.get("fail_count", 0) or 0),
            "refresh_fail_count": int(meta.get("refresh_fail_count", 0) or 0),
            "created_at": meta.get("created_at"),
            "usage_families": _normalize_usage_families(meta),
            "usage_source": meta.get("usage_source"),
            "quota_pools": meta.get("quota_pools", {}),
            "quota_pools_refreshed_at": meta.get("quota_pools_refreshed_at"),
            "quota_evaluation": evaluate_quota_policy(meta, state.get("quota_policy")),
            "usage_windows": _normalize_usage_windows(meta),
            "usage_status": meta.get("usage_status", "unknown"),
            "usage_value": meta.get("usage_value"),
            "reset_at": meta.get("reset_at"),
            "health_status": derived_health_status,
            "stored_health_status": meta.get("health_status", "unknown"),
            "last_live_check_at": meta.get("last_live_check_at"),
            "last_live_check_error": meta.get("last_live_check_error"),
            "next_live_check_at": meta.get("next_live_check_at"),
            "refresh_policy_seconds": int(meta.get("refresh_policy_seconds", DEFAULT_REFRESH_POLICY_SECONDS) or DEFAULT_REFRESH_POLICY_SECONDS),
            "identity": meta.get("identity") if isinstance(meta.get("identity"), dict) else None,
            "proxy": _normalize_proxy_config(meta.get("proxy")),
            "family_cooldowns": dict(meta.get("family_cooldowns", {}))
            if isinstance(meta.get("family_cooldowns"), dict)
            else {},
        }
    active_name = state.get("active")
    active_meta = state["accounts"].get(active_name) if active_name else None
    return {
        "features": _feature_flags(state),
        "root": str(paths.root),
        "runtime_dir": str(paths.runtime_dir),
        "lock_file": str(paths.lock_file),
        "live_dir": state.get("live_dir"),
        "credential_backend": _configured_credential_backend(state),
        "active": active_name,
        "active_proxy": _normalize_proxy_config(active_meta.get("proxy")) if isinstance(active_meta, dict) else _default_proxy_config(),
        "switch_mode": get_switch_mode(state),
        "switch_policy": _state_switch_policy(state),
        "quota_policy": _quota_policy(state.get("quota_policy")),
        "switch_runtime": _normalize_switch_runtime(state.get("switch_runtime")),
        "pending_relay_switch": state.get("pending_relay_switch"),
        "switch_history": _normalize_switch_history(state.get("switch_history")),
        "log_watch": get_log_watch_snapshot(paths),
        "accounts": snapshot_accounts,
    }


def get_switch_policy(paths: ManagerPaths) -> dict:
    state = sync_state_from_disk(paths, load_state(paths))
    return dict(_state_switch_policy(state))


def get_credential_status(paths: ManagerPaths) -> dict:
    state = sync_state_from_disk(paths, load_state(paths))
    configured = _configured_credential_backend(state)
    from agy_cli_manager.credential_store import linux_secret_service_available

    available = linux_secret_service_available()
    effective = "file"
    error = None
    try:
        effective = _effective_credential_backend(state)
    except ValueError as exc:
        error = str(exc)
    return {
        "configured": configured,
        "effective": effective,
        "secret_service_available": available,
        "error": error,
    }


def set_credential_backend(paths: ManagerPaths, backend: str) -> dict:
    normalized = _normalize_credential_backend(backend)
    if normalized != backend.strip().lower():
        raise ValueError(f"Unsupported credential backend: {backend}")
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        _require_confirmed_profile(state)
        state["credential_backend"] = normalized
        save_state(paths, state)
    return get_credential_status(paths)


def capture_active_credential(paths: ManagerPaths) -> str:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        _require_confirmed_profile(state)
        active = state.get("active")
        if not active:
            raise ValueError("No active account is set.")
        if _effective_credential_backend(state) != "secret-service":
            raise ValueError("The effective credential backend is not secret-service.")
        if _agy_processes_running():
            raise ValueError("Refusing to capture credentials while agy is running.")
        target_profile = _resolve_profile_source(account_dir(paths, active))
        _capture_linux_live_credential(target_profile, state)
        _copy_account_profile(account_dir(paths, active), paths.runtime_dir)
        return active


def get_account_proxy(paths: ManagerPaths, name: str | None = None) -> tuple[str, dict]:
    state = sync_state_from_disk(paths, load_state(paths))
    resolved_name = name or state.get("active")
    if not resolved_name:
        raise ValueError("No active account.")
    meta = state["accounts"].get(resolved_name)
    if meta is None:
        raise ValueError(f"Unknown account: {resolved_name}")
    return resolved_name, _normalize_proxy_config(meta.get("proxy"))


def list_account_proxies(paths: ManagerPaths) -> dict:
    state = sync_state_from_disk(paths, load_state(paths))
    accounts = {}
    for name, meta in sorted(state["accounts"].items()):
        accounts[name] = {
            "active": name == state.get("active"),
            "status": meta.get("status", "standby"),
            "enabled": bool(meta.get("enabled", True)),
            "proxy": _normalize_proxy_config(meta.get("proxy")),
        }
    return {
        "active": state.get("active"),
        "accounts": accounts,
    }


def set_account_proxy(
    paths: ManagerPaths,
    name: str,
    *,
    url: str,
    label: str | None = None,
    enabled: bool = True,
) -> dict:
    proxy_url = str(url).strip()
    if not proxy_url:
        raise ValueError("Proxy URL cannot be empty.")
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        meta = state["accounts"].get(name)
        if meta is None:
            raise ValueError(f"Unknown account: {name}")
        if state.get("active") == name:
            _stop_idle_relay_workers(paths, state)
        meta["proxy"] = _normalize_proxy_config(
            {
                "enabled": enabled,
                "url": proxy_url,
                "label": label,
            }
        )
        save_state(paths, state)
        return dict(meta["proxy"])


def clear_account_proxy(paths: ManagerPaths, name: str) -> None:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        meta = state["accounts"].get(name)
        if meta is None:
            raise ValueError(f"Unknown account: {name}")
        if state.get("active") == name:
            _stop_idle_relay_workers(paths, state)
        meta["proxy"] = _default_proxy_config()
        save_state(paths, state)


def set_switch_mode(paths: ManagerPaths, mode: str) -> str:
    normalized = _normalize_switch_mode(mode)
    if normalized != mode.strip().lower():
        raise ValueError(f"Unsupported switch mode: {mode}")
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        state["switch_mode"] = normalized
        save_state(paths, state)
        return normalized


def update_switch_policy(
    paths: ManagerPaths,
    *,
    short_usage_threshold_percent: float | None = None,
    gemini_usage_threshold_percent: float | None = None,
    other_usage_threshold_percent: float | None = None,
    refresh_failure_threshold: int | None = None,
    candidate_strategy: str | None = None,
    family_fallback_strategy: str | None = None,
) -> dict:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        policy = _state_switch_policy(state)
        if short_usage_threshold_percent is not None:
            value = float(short_usage_threshold_percent)
            if value < 0.0 or value > 100.0:
                raise ValueError("short_usage_threshold_percent must be between 0 and 100.")
            policy["short_usage_threshold_percent"] = value
            policy["family_thresholds"] = {family: value for family in USAGE_FAMILY_NAMES}
        for family, requested_value in (
            ("gemini", gemini_usage_threshold_percent),
            ("other", other_usage_threshold_percent),
        ):
            if requested_value is None:
                continue
            value = float(requested_value)
            if value < 0.0 or value > 100.0:
                raise ValueError(f"{family}_usage_threshold_percent must be between 0 and 100.")
            policy["family_thresholds"][family] = value
        if refresh_failure_threshold is not None:
            value = int(refresh_failure_threshold)
            if value < 1:
                raise ValueError("refresh_failure_threshold must be at least 1.")
            policy["refresh_failure_threshold"] = value
        if candidate_strategy is not None:
            normalized_strategy = _normalize_candidate_strategy(candidate_strategy)
            if normalized_strategy != candidate_strategy.strip().lower():
                raise ValueError(f"Unsupported candidate strategy: {candidate_strategy}")
            policy["candidate_strategy"] = normalized_strategy
        if family_fallback_strategy is not None:
            normalized_fallback = _normalize_family_fallback_strategy(family_fallback_strategy)
            if normalized_fallback != family_fallback_strategy.strip().lower():
                raise ValueError(f"Unsupported family fallback strategy: {family_fallback_strategy}")
            policy["family_fallback_strategy"] = normalized_fallback
        state["switch_policy"] = policy
        save_state(paths, state)
        return dict(policy)


def remove_account(paths: ManagerPaths, name: str) -> dict:
    """Remove a standby profile with a private recovery copy outside accounts/."""
    with manager_lock(paths):
        target = account_dir(paths, name)
        state = sync_state_from_disk(paths, load_state(paths))
        _require_stable_history(state)
        if name not in state["accounts"] or not target.is_dir():
            raise ValueError(f"Account not found: {name}")
        if state.get("active") == name:
            raise ValueError("Cannot remove the active account. Switch to another account first.")
        live_dir = get_live_dir(state)
        protected = [paths.runtime_dir.resolve()]
        if live_dir is not None:
            protected.append(live_dir.resolve())
        if any(path == target.resolve() or target.resolve() in path.parents for path in protected):
            raise ValueError("Cannot remove an account used as the live or runtime directory.")
        recovery = paths.root / "removed-accounts"
        if recovery.is_symlink():
            raise ValueError("Recovery directory cannot be a symlink.")
        recovery.mkdir(mode=0o700, exist_ok=True)
        recovery.chmod(0o700)
        archived = Path(tempfile.mkdtemp(prefix="removed-", dir=recovery)) / "profile"
        target.rename(archived)
        del state["accounts"][name]
        try:
            save_state(paths, state)
        except BaseException:
            archived.rename(target)
            archived.parent.rmdir()
            raise
        return {"account": name, "removed": True, "recovery_path": str(archived)}


def set_enabled(paths: ManagerPaths, name: str, enabled: bool) -> None:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        meta = state["accounts"].get(name)
        if meta is None:
            raise ValueError(f"Account not found: {name}")
        meta["enabled"] = enabled
        if not enabled and state.get("active") == name:
            _stop_idle_relay_workers(paths, state)
            state["active"] = None
        state = sync_state_from_disk(paths, state)
        save_state(paths, state)


def mark_bad(paths: ManagerPaths, name: str, reason: str, cooldown_minutes: int) -> None:
    if cooldown_minutes < 0:
        raise ValueError("Cooldown minutes must be non-negative.")
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        meta = state["accounts"].get(name)
        if meta is None:
            raise ValueError(f"Account not found: {name}")
        meta["last_error"] = reason
        meta["fail_count"] = int(meta.get("fail_count", 0)) + 1
        if cooldown_minutes > 0:
            meta["cooldown_until"] = (utc_now() + timedelta(minutes=cooldown_minutes)).isoformat()
        else:
            meta["cooldown_until"] = None
        if state.get("active") == name:
            state["active"] = None
        state = sync_state_from_disk(paths, state)
        save_state(paths, state)


def clear_bad(paths: ManagerPaths, name: str) -> None:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        meta = state["accounts"].get(name)
        if meta is None:
            raise ValueError(f"Account not found: {name}")
        meta["last_error"] = None
        meta["cooldown_until"] = None
        meta["refresh_fail_count"] = 0
        meta["last_live_check_error"] = None
        state = sync_state_from_disk(paths, state)
        save_state(paths, state)


def update_account_runtime_metadata(
    paths: ManagerPaths,
    name: str,
    *,
    usage_status: str | None = None,
    usage_value: str | int | float | None = None,
    reset_at: datetime | str | None = None,
    short_usage_status: str | None = None,
    short_usage_value: str | int | float | None = None,
    short_reset_at: datetime | str | None = None,
    weekly_usage_status: str | None = None,
    weekly_usage_value: str | int | float | None = None,
    weekly_reset_at: datetime | str | None = None,
    health_status: str | None = None,
    last_live_check_at: datetime | str | None = None,
    last_live_check_error: str | None = None,
    next_live_check_at: datetime | str | None = None,
    refresh_policy_seconds: int | None = None,
) -> dict:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        meta = state["accounts"].get(name)
        if meta is None:
            raise ValueError(f"Account not found: {name}")
        # Write the canonical family first. A metadata edit is independent of
        # the last native pool refresh and cannot make that reading fresh.
        windows = meta["usage_families"]["gemini"]
        for key, status, value, reset in (
            ("short", short_usage_status if short_usage_status is not None else usage_status,
             short_usage_value if short_usage_value is not None else usage_value,
             short_reset_at if short_reset_at is not None else reset_at),
            ("weekly", weekly_usage_status, weekly_usage_value, weekly_reset_at),
        ):
            if status is not None:
                windows[key]["status"] = status
            if value is not None:
                remaining = _coerce_usage_value(value)
                if remaining is None:
                    raise ValueError(f"{key} usage must be a percentage between 0 and 100.")
                windows[key]["value"] = remaining
            if reset is not None:
                windows[key]["reset_at"] = _normalize_timestamp(reset)
        _sync_legacy_usage_fields(meta)
        if health_status is not None:
            meta["health_status"] = health_status
        if last_live_check_at is not None:
            meta["last_live_check_at"] = _normalize_timestamp(last_live_check_at)
        if last_live_check_error is not None:
            meta["last_live_check_error"] = last_live_check_error
        if next_live_check_at is not None:
            meta["next_live_check_at"] = _normalize_timestamp(next_live_check_at)
        if refresh_policy_seconds is not None:
            if refresh_policy_seconds <= 0:
                raise ValueError("refresh_policy_seconds must be positive.")
            meta["refresh_policy_seconds"] = int(refresh_policy_seconds)
        save_state(paths, state)
        return get_status_snapshot(paths)["accounts"][name]


def set_live_dir(paths: ManagerPaths, live_dir: Path | None) -> None:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        _require_confirmed_profile(state)
        _require_stable_history(state)
        state["live_dir"] = str(live_dir.resolve()) if live_dir else None
        if state.get("active"):
            _sync_runtime_to_live_dir(paths, state)
        save_state(paths, state)


def apply_active(paths: ManagerPaths) -> str:
    with manager_lock(paths):
        state = sync_state_from_disk(paths, load_state(paths))
        active = state.get("active")
        if not active:
            raise ValueError("No active account is set.")
        state = _activate_account_locked(paths, state, active)
        save_state(paths, state)
        return active


def rotate_after_failure(
    paths: ManagerPaths,
    reason: str,
    cooldown_minutes: int = 60,
    live_dir: Path | None = None,
    force_switch: bool = False,
    dedupe_seconds: int = DEFAULT_SWITCH_DEDUPE_SECONDS,
    trigger: str = "unknown",
    request_id: str | None = None,
    required_family: str | None = None,
) -> RotationResult:
    if cooldown_minutes < 0:
        raise ValueError("Cooldown minutes must be non-negative.")

    with manager_lock(paths):
        return rotate_after_failure_locked(
            paths,
            reason,
            cooldown_minutes=cooldown_minutes,
            live_dir=live_dir,
            force_switch=force_switch,
            dedupe_seconds=dedupe_seconds,
            trigger=trigger,
            request_id=request_id,
            required_family=required_family,
        )


def rotate_after_failure_locked(
    paths: ManagerPaths,
    reason: str,
    cooldown_minutes: int = 60,
    live_dir: Path | None = None,
    force_switch: bool = False,
    dedupe_seconds: int = DEFAULT_SWITCH_DEDUPE_SECONDS,
    trigger: str = "unknown",
    request_id: str | None = None,
    required_family: str | None = None,
) -> RotationResult:
    if cooldown_minutes < 0:
        raise ValueError("Cooldown minutes must be non-negative.")

    family = _normalize_usage_family(required_family, allow_none=True)
    state = sync_state_from_disk(paths, load_state(paths))
    _require_confirmed_profile(state)
    # Defer before mutating credentials, health, cooldowns or history. The
    # caller must explicitly force a switch to bypass session coordination.
    if not force_switch and _relay_has_sessions(paths, state):
        previous = state.get("active")
        return RotationResult(previous, previous, None, False, "awaiting_relay", 0, "awaiting_relay")
    if live_dir is not None:
        state["live_dir"] = str(live_dir.resolve())
    switch_mode = get_switch_mode(state)
    runtime = _normalize_switch_runtime(state.get("switch_runtime"))
    now = utc_now()

    last_completed_at = parse_timestamp(runtime.get("last_completed_at"))
    if (
        dedupe_seconds > 0
        and runtime.get("status") == "ready"
        and runtime.get("active") == state.get("active")
        and runtime.get("reason") == reason
        and runtime.get("required_family") == family
        and last_completed_at is not None
        and 0 <= (now - last_completed_at).total_seconds() <= dedupe_seconds
        and state.get("active")
    ):
        _mark_switch_runtime(
            state,
            status="ready",
            reason=reason,
            trigger=trigger,
            request_id=request_id,
            required_family=family,
            active=state.get("active"),
            previous_active=runtime.get("previous_active"),
            started_at=runtime.get("last_started_at"),
            completed_at=runtime.get("last_completed_at"),
        )
        _append_switch_history(
            state,
            reason=reason,
            trigger=trigger,
            request_id=request_id,
            previous_active=runtime.get("previous_active"),
            active=state.get("active"),
            switched_to=None,
            outcome="already_switched",
            cooldown_minutes=0,
            required_family=family,
            at=runtime.get("last_completed_at"),
        )
        save_state(paths, state)
        return RotationResult(
            previous_active=runtime.get("previous_active"),
            active=state.get("active"),
            switched_to=None,
            marked_bad=False,
            reason=reason,
            cooldown_minutes=0,
            outcome="already_switched",
        )

    previous = state.get("active")
    if previous and reason == "quota" and not force_switch and switch_mode == "auto":
        # An external error report carries its own cooldown and request ID.
        # Automatic selection still obeys the same rule as a native log event.
        from .failover import plan

        decision = plan(paths, state, family=family, force=False, log_cooldown=cooldown_minutes)
        if decision.action == "stay":
            return RotationResult(previous, previous, None, False, decision.reason, 0, "not_triggered")
        if decision.action == "await_relay":
            return RotationResult(previous, previous, None, False, decision.reason, 0, "awaiting_relay")
        if decision.source == "pools" and decision.candidate is None:
            return RotationResult(previous, previous, None, False, reason, 0, "no_candidate")
        return _commit_rotation_locked(paths, state, decision.candidate, reason=reason, trigger=trigger,
                                       family=family, request_id=request_id, mark_bad=True,
                                       cooldown_minutes=cooldown_minutes)
    selected = None
    if previous and (force_switch or switch_mode == "auto"):
        selected = _best_switch_candidate(paths, state, exclude=previous, required_family=family)
    return _commit_rotation_locked(paths, state, selected, reason=reason, trigger=trigger, family=family,
                                   request_id=request_id, mark_bad=True, cooldown_minutes=cooldown_minutes)


def _commit_rotation_locked(paths, state, selected, *, reason, trigger, family=None, request_id=None,
                            mark_bad=False, cooldown_minutes=0) -> RotationResult:
    """Commit the chosen candidate and failure metadata together under the manager lock."""
    _require_confirmed_profile(state)
    previous = state.get("active")
    meta = state["accounts"].get(previous)
    now = utc_now()
    if not previous or meta is None:
        return RotationResult(previous, previous, None, False, reason, 0,
                              "active_missing" if previous else "no_active")
    if mark_bad:
        meta["last_error"] = reason
        meta["fail_count"] = int(meta.get("fail_count", 0)) + 1
        until = (now + timedelta(minutes=cooldown_minutes)).isoformat() if cooldown_minutes > 0 else None
        if family is not None:
            if not isinstance(meta.get("family_cooldowns"), dict):
                meta["family_cooldowns"] = {}
            meta["family_cooldowns"][family] = until
            meta["cooldown_until"] = None
        else:
            meta["cooldown_until"] = until

    # A rotation either publishes credentials and metadata together or
    # restores the original files. No transient cooldown is persisted.
    active = selected or (None if mark_bad else previous)
    outcome = "switched" if selected else "no_candidate"
    details = dict(reason=reason, trigger=trigger, request_id=request_id, previous_active=previous,
                   active=active, required_family=family)
    status = "ready" if selected else ("no_account" if mark_bad else "no_candidate")
    _mark_switch_runtime(state, status=status, started_at=now.isoformat(), completed_at=utc_now().isoformat(),
                         **details)
    _append_switch_history(state, switched_to=selected, outcome=outcome, cooldown_minutes=cooldown_minutes, **details)
    if selected:
        _activate_account_locked(paths, state, selected, commit=True)
    else:
        state["active"] = active
        save_state(paths, sync_state_from_disk(paths, state))
    return RotationResult(previous, active, selected, mark_bad, reason, cooldown_minutes, outcome)


def _run_interactive_agy_login(
    runtime_home: Path, resolved_binary: str, timeout_seconds: int, *, isolate_keyring: bool = False
) -> None:
    env = os.environ.copy()
    env["HOME"] = str(runtime_home)
    for variable, directory in (
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_DATA_HOME", ".local/share"),
        ("XDG_CACHE_HOME", ".cache"),
        ("XDG_STATE_HOME", ".local/state"),
    ):
        env[variable] = str(runtime_home / directory)
    if isolate_keyring and sys.platform.startswith("linux"):
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/agy-cli-manager-isolated-no-keyring"
    env["PATH"] = env.get("PATH", "/bin:/usr/bin:/usr/local/bin")
    try:
        proc = subprocess.Popen(
            [resolved_binary],
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
            cwd=runtime_home,
            env=env,
            close_fds=True,
        )
    except FileNotFoundError as exc:
        raise ValueError(f"agy binary not found: {resolved_binary}") from exc

    start_time = time.time()
    print("Launching real agy login session.")
    print("Complete onboarding/login there, then exit agy to save the profile.")
    sys.stdout.flush()
    try:
        while True:
            if proc.poll() is not None:
                break
            if time.time() - start_time > timeout_seconds:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise ValueError(f"Login timed out after {timeout_seconds} seconds.")
            time.sleep(0.2)
    except KeyboardInterrupt:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        raise


def login_account(
    paths: ManagerPaths,
    name: str,
    agy_binary: str | None,
    timeout_seconds: int = 600,
) -> str | None:
    if not name.strip():
        raise ValueError("Account name cannot be empty.")
    if not os.isatty(sys.stdin.fileno()):
        raise ValueError("Interactive login requires a TTY.")

    resolved_binary = resolve_agy_binary(agy_binary)
    ensure_layout(paths)
    with tempfile.TemporaryDirectory(prefix="login-", dir=paths.root) as home_string:
        runtime_home = Path(home_string)
        login_dir = runtime_home / ".gemini"
        login_dir.mkdir()

        # The desktop credential slot is shared: no switch/capture may run
        # between its snapshot and restoration, including a failed login.
        with manager_lock(paths):
            login_state = sync_state_from_disk(paths, load_state(paths))
            _require_confirmed_profile(login_state)
            _require_stable_history(login_state)
            login_state["credential_backend"] = _effective_credential_backend(login_state)
            isolate_keyring = login_state["credential_backend"] == "file"
            with _isolated_linux_login_credential(login_state, login_dir):
                _run_interactive_agy_login(
                    runtime_home, resolved_binary, timeout_seconds, isolate_keyring=isolate_keyring
                )

        if not profile_has_login_artifacts(login_dir):
            raise ValueError("agy login did not produce a usable auth profile.")

        identity = resolve_login_profile_identity(login_dir, agy_binary=resolved_binary, live_dir=login_dir)
        detected_name = identity.get("account_name")
        # The caller's name is the stable profile label. Keep detected identity
        # as metadata so multiple profiles never collapse onto one directory.
        storage_name = normalize_account_storage_name(name)
        if detected_name and storage_name != name:
            print(f"detected-account: {detected_name}")
            print(f"storage-name: {storage_name}")

        overwrite = False
        if account_dir(paths, storage_name).exists():
            prompt = f"Account '{storage_name}' already exists. Overwrite it? [y/N]: "
            answer = input(prompt).strip().lower()
            if answer not in {"y", "yes"}:
                storage_name = next_available_account_name(paths, storage_name)
                print(f"saving-as: {storage_name}")
            else:
                overwrite = True

        save_account_profile(paths, storage_name, runtime_home, overwrite=overwrite)
        return storage_name


def format_status(paths: ManagerPaths) -> str:
    state = sync_state_from_disk(paths, load_state(paths))
    switch_runtime = _normalize_switch_runtime(state.get("switch_runtime"))
    switch_history = _normalize_switch_history(state.get("switch_history"))
    lines = [
        f"root: {paths.root}",
        f"runtime: {paths.runtime_dir}",
        f"lock: {paths.lock_file}",
        f"live_dir: {state.get('live_dir') or '-'}",
        f"active: {state.get('active') or '-'}",
        f"active_proxy: {_normalize_proxy_config(state['accounts'].get(state.get('active'), {}).get('proxy') if state.get('active') else None).get('label') or (_normalize_proxy_config(state['accounts'].get(state.get('active'), {}).get('proxy') if state.get('active') else None).get('url') or '-')}",
        f"switch_mode: {get_switch_mode(state)}",
        (
            "switch_runtime: "
            f"{switch_runtime.get('status') or 'idle'}"
            f" reason={switch_runtime.get('reason') or '-'}"
            f" trigger={switch_runtime.get('trigger') or '-'}"
            f" active={switch_runtime.get('active') or '-'}"
            f" previous={switch_runtime.get('previous_active') or '-'}"
        ),
        (
            "last_switch: "
            f"{(switch_history[-1].get('outcome') if switch_history else '-')}"
            f" reason={(switch_history[-1].get('reason') if switch_history else '-')}"
            f" trigger={(switch_history[-1].get('trigger') if switch_history else '-')}"
            f" at={(switch_history[-1].get('at') if switch_history else '-')}"
        ),
        "accounts:",
    ]
    if state.get("pending_relay_switch"):
        lines.insert(0, SWITCH_RECOVERY_MESSAGE)
    for name, meta in sorted(state["accounts"].items()):
        flag = "enabled" if meta.get("enabled", True) else "disabled"
        extra = []
        identity = meta.get("identity")
        if isinstance(identity, dict) and identity.get("account_name"):
            extra.append(f"account_name={identity['account_name']}")
            if identity.get("source"):
                extra.append(f"identity_source={identity['source']}")
        if meta.get("cooldown_until"):
            extra.append(f"cooldown_until={meta['cooldown_until']}")
        if meta.get("fail_count"):
            extra.append(f"fail_count={meta['fail_count']}")
        if meta.get("refresh_fail_count"):
            extra.append(f"refresh_fail_count={meta['refresh_fail_count']}")
        if meta.get("last_error"):
            extra.append(f"last_error={meta['last_error']}")
        proxy = _normalize_proxy_config(meta.get("proxy"))
        if proxy.get("url"):
            extra.append(f"proxy_label={proxy.get('label') or '-'}")
            extra.append(f"proxy_enabled={proxy.get('enabled', False)}")
        suffix = f" [{' ; '.join(extra)}]" if extra else ""
        lines.append(f"  - {name}: {meta.get('status', 'standby')} ({flag}){suffix}")
    if not state["accounts"]:
        lines.append("  - none")
    return "\n".join(lines)
