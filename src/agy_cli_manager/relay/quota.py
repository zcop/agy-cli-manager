"""Report worker quota signals and coordinate the manager-approved switch."""
import stat

from agy_cli_manager import manager, quota_checks
from agy_cli_manager.profile_history import history_home
from agy_cli_manager.watch import iter_live_agy_log_files, parse_quota_log_line
from . import switch_pause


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


def can_resume(paths, state, name):
    if not state.get("shared_conversations"):
        return False
    try:
        history_home(paths, state, manager.account_dir(paths, name))
    except (OSError, ValueError):
        return False
    return True


def verify_locked(paths, home, binary, env, *, request=None, family="gemini", before_switch=None):
    """Ask the manager to verify a limit. Only opted-in sessions may recover."""
    state = manager.load_state(paths)
    paused = switch_pause.status(state)
    if paused:
        return paused["message"]
    result = quota_checks.verify_active_locked(
        paths, state, home.name, binary, family=family, environment=env, check_standby=bool(request),
        can_resume=can_resume, environment_for=worker_environment)
    if result.outcome == "no_candidate":
        return switch_pause.block(paths, result.state, trigger="quota", family=family,
                                  candidates=result.candidates)["message"]
    if result.outcome == "ready":
        try:
            activate_locked(paths, result.state, result.selected, request, family=family, before_switch=before_switch)
        except ActivationError as exc:
            return str(exc)
        return "The manager switched to a verified standby. No work was replayed."
    label = "Gemini" if family == "gemini" else "Claude/GPT"
    return {
        "refresh_required": "Run agy-cli-manager refresh-usage to check the active account.",
        "throttled": "A quota verification was already attempted in the last minute.",
        "failed": "Quota verification failed. Cached usage was preserved.",
        "active_changed": "The active account changed during verification.",
        "unknown_family": "Usage refreshed. This model has no known quota family for automatic switching.",
        "unconfirmed": f"Usage refreshed. The check did not confirm zero {label} quota.",
        "exhausted": f"The active account has no remaining {label} quota. Check agy-cli-manager status.",
        "disabled": "Automatic switching is disabled.",
        "cannot_resume": "Shared history is required for relay failover.",
        "not_triggered": "The selected quota pools do not trigger a switch.",
        "quota_changed": "Quota changed during verification. No switch was made.",
    }[result.outcome]


def failure_message(paths, home, binary, env, kind, *, request=None, family="gemini", before_switch=None):
    if kind == "quota":
        return "AGY reported a quota limit. " + verify_locked(
            paths, home, binary, env, request=request, family=family, before_switch=before_switch)
    return {
        "rate_limit": "AGY reported a rate limit. Wait before sending a new request.",
        "overload": "The model service is temporarily unavailable.",
        "auth": "AGY authentication failed. Check agy-cli-manager status.",
    }.get(kind, "The AGY worker could not complete this turn. Check agy-cli-manager relay doctor.")


def activate_locked(paths, state, selected, request, *, family, reason="quota", trigger="relay",
                    before_switch=None, pause_trigger=None):
    """Pause admission and retire workers before asking the manager to commit."""
    previous_stop = state.get(switch_pause.LAST_STOP)

    def release_held_prompts(committed):
        # This successful switch can release its own prompts. A previous
        # failure must still invalidate any input held before that failure.
        if previous_stop is None:
            committed.pop(switch_pause.LAST_STOP, None)
        else:
            committed[switch_pause.LAST_STOP] = previous_stop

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
        return manager.commit_coordinated_switch_locked(
            paths, state, selected, request_id=request, required_family=family, reason=reason,
            trigger=trigger, prepare_commit=release_held_prompts,
        )
    except (OSError, ValueError, RuntimeError):
        paused = switch_pause.status(manager.load_state(paths))
        if paused:
            raise ActivationError(paused["message"]) from None
        raise ActivationError("Profile activation was blocked or failed. Check agy-cli-manager status.") from None
