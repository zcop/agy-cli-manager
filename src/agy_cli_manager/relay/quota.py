"""Bounded verification of failed turns. Caller holds the manager lock."""
import stat

from agy_cli_manager import manager
from agy_cli_manager.watch import iter_live_agy_log_files, parse_quota_log_line
from . import switch_pause

CHECK_INTERVAL = 60
CHECK_TIMEOUT = 15


class WorkerFailure(ValueError):
    """Carry only the failure class, never raw upstream messages."""


class ActivationError(ValueError):
    """A profile activation failed. The message is safe to show in chat."""


def classify(error):
    if isinstance(error, dict):
        message = " ".join(str(error.get(field, "")) for field in ("code", "status", "message", "reason"))
    elif isinstance(error, str):
        message = error
    else:
        return "unknown"
    message = message.lower()
    if parse_quota_log_line(message):
        return "quota"
    if any(word in message for word in ("unauthenticated", "invalid_grant", "401")):
        return "auth"
    if any(word in message for word in ("overloaded", "unavailable", "503")):
        return "overload"
    if "429" in message or "resource_exhausted" in message:
        return "rate_limit"
    return "unknown"


def log_offsets(home):
    result = {}
    try:
        for path in iter_live_agy_log_files(home / ".gemini"):
            info = path.stat()
            if stat.S_ISREG(info.st_mode) and path.resolve().is_relative_to(home.resolve()):
                result[(info.st_dev, info.st_ino)] = (path, info.st_size)
    except OSError:
        pass
    return result


def new_quota_event(home, before):
    if before is None:
        return False
    for key, (path, size) in log_offsets(home).items():
        offset = before.get(key, (None, 0))[1]
        if size == offset:
            continue
        try:
            with path.open("rb") as log:
                log.seek(max(offset if size >= offset else 0, size - 65536))
                lines = log.read(65536).decode(errors="replace").splitlines()
            if any(parse_quota_log_line(line) for line in lines):
                return True
        except OSError:
            continue
    return False


def worker_environment(home, proxy):
    env = {"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin",
           "DBUS_SESSION_BUS_ADDRESS": "disabled:", "LANG": "C.UTF-8"}
    if proxy.get("enabled") and proxy.get("url"):
        env.update(HTTP_PROXY=proxy["url"], HTTPS_PROXY=proxy["url"])
    return env


def verify_locked(paths, home, binary, env, *, request=None, family="gemini", before_switch=None):
    """A fresh quota banner may override a cached healthy reading, once per minute."""
    state = manager.load_state(paths)
    name = home.name
    paused = switch_pause.status(state)
    if paused:
        return paused["message"]
    if state.get("active") != name or not manager._feature_flags(state)["auto-refresh"]:
        return "Run agy-cli-manager refresh-usage to check the active account."
    meta = state["accounts"][name]
    now = manager.utc_now()
    last = manager.parse_timestamp(meta.get("relay_quota_check_at"))
    if last and 0 <= (now - last).total_seconds() < CHECK_INTERVAL:
        return "A quota verification was already attempted in the last minute."
    meta["relay_quota_check_at"] = now.isoformat()
    manager.save_state(paths, state)
    try:
        manager._refresh_native_locked(paths, name, str(binary), CHECK_TIMEOUT, environment=env)
    except (OSError, ValueError):
        return "Quota verification failed. Cached usage was preserved."
    fresh = manager.load_state(paths)
    meta = fresh["accounts"][name]
    if not family:
        return "Usage refreshed. This model has no known quota family for automatic switching."
    label = "Gemini" if family == "gemini" else "Claude/GPT"
    if fresh.get("active") == name and manager._is_family_quota_exhausted(meta, threshold_percent=0, family=family):
        if request:
            return switch_verified_locked(paths, fresh, binary, request, family=family, before_switch=before_switch)
        return f"The active account has no remaining {label} quota. Check agy-cli-manager status."
    return f"Usage refreshed. The check did not confirm zero {label} quota."


def failure_message(paths, home, binary, env, kind, *, request=None, family="gemini", before_switch=None):
    if kind == "quota":
        return "AGY reported a quota limit. " + verify_locked(
            paths, home, binary, env, request=request, family=family, before_switch=before_switch)
    return {
        "rate_limit": "AGY reported a rate limit. Wait before sending a new request.",
        "overload": "The model service is temporarily unavailable.",
        "auth": "AGY authentication failed. Check agy-cli-manager status.",
    }.get(kind, "The AGY worker could not complete this turn. Check agy-cli-manager relay doctor.")


def switch_verified_locked(paths, state, binary, request, *, family="gemini", before_switch=None):
    """Opt-in, single-active recovery. Only run after the failed worker exits."""
    active = state["active"]
    decision = manager.decide_quota_failover(state, family=family, exhaustion=True)
    if not decision.automatic:
        return "Automatic switching is disabled."
    if not state.get("shared_conversations"):
        return "Shared history is required for relay failover."
    if decision.action != "switch":
        return "The selected quota pools do not trigger a switch."
    family = decision.required_family
    state, selected, candidates = standby_locked(paths, state, family=family, binary=binary)
    if state.get("active") != active:
        return "The active account changed during verification."
    if manager.decide_quota_failover(state, family=family, exhaustion=True).action != "switch":
        return "Quota changed during verification. No switch was made."
    if not selected:
        return switch_pause.block(paths, state, trigger="quota", family=family,
                                  candidates=candidates)["message"]
    try:
        activate_locked(paths, state, selected, request, family=family, before_switch=before_switch)
    except ActivationError as exc:
        return str(exc)
    return "The manager switched to a verified standby. No work was replayed."


def standby_locked(paths, state, *, family, binary=None, minimum=0):
    """Return state, selection and candidates checked. Omit binary for a cache-only lookup."""
    from .shared import history_home

    active = state["active"]

    def can_resume(name):
        try:
            history_home(paths, state, manager.account_dir(paths, name))
        except (OSError, ValueError):
            return False
        return True

    def select_standby():
        return manager._select_quota_standby(
            paths, state, required_family=family, minimum=minimum, can_resume=can_resume)

    selected, candidates, stale = select_standby()
    if stale and binary is not None:
        # Probe only the standby requested by the manager, then ask it again.
        home = manager.account_dir(paths, stale)
        env = worker_environment(home, manager._normalize_proxy_config(state["accounts"][stale].get("proxy")))
        try:
            manager._refresh_native_locked(paths, stale, str(binary), CHECK_TIMEOUT, environment=env)
        except (OSError, ValueError):
            return state, None, candidates
        state = manager.load_state(paths)
        if state.get("active") != active:
            return state, None, []
        selected, candidates, _ = select_standby()
    return state, selected, candidates


def activate_locked(paths, state, selected, request, *, family, reason="quota", trigger="relay",
                    before_switch=None, pause_trigger=None):
    """Commit a verified switch, keeping failed attempts paused even through rollback."""
    active = state["active"]
    previous_stop = state.get(switch_pause.LAST_STOP)
    intent = dict(previous_active=active, target=selected, request_id=request,
                  required_family=family, started_at=manager.utc_now().isoformat(), reason=reason)
    try:
        # Close admission durably before shutdown or credential preflight can
        # fail. The manager's credential journal takes precedence once written.
        switch_pause.record_stop(paths, state, trigger=pause_trigger or reason, family=family,
                                 reason="activation_failed")
        if before_switch:
            try:
                before_switch(request)
            except (ValueError, OSError):
                state[switch_pause.PAUSE]["reason"] = "shutdown_failed"
                manager.save_state(paths, state)
                raise
        state = manager._activate_account_locked(paths, state, selected, relay_switch=intent)
        # Only the successful commit may let the prompts held for this switch
        # through. A previous failure still invalidates any older held input.
        if previous_stop is None:
            state.pop(switch_pause.LAST_STOP, None)
        else:
            state[switch_pause.LAST_STOP] = previous_stop
        details = dict(reason=reason, trigger=trigger, request_id=request, required_family=family,
                       active=selected, previous_active=active)
        manager._mark_switch_runtime(state, status="ready", started_at=intent["started_at"],
                                     completed_at=manager.utc_now().isoformat(), **details)
        manager._append_switch_history(state, switched_to=selected, outcome="switched",
                                       cooldown_minutes=0, **details)
        try:
            manager.save_state(paths, state)
        except BaseException:
            # An interruption after atomic replacement already committed the switch.
            # Otherwise restore the previous profile and retain the marker on failure.
            saved = manager.load_state(paths)
            if saved.get("pending_relay_switch") == intent:
                saved.pop("pending_relay_switch")
                # Restoring credentials must not clear the admission pause.
                manager._activate_account_locked(paths, dict(saved), active)
                manager.save_state(paths, saved)
            raise
    except (OSError, ValueError, RuntimeError):
        paused = switch_pause.status(manager.load_state(paths))
        if paused:
            raise ActivationError(paused["message"]) from None
        raise ActivationError("Profile activation was blocked or failed. Check agy-cli-manager status.") from None
    return state
