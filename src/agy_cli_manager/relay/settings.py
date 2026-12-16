"""Saved defaults for new foreground relay sessions under one manager root."""
import sys
from threading import TIMEOUT_MAX

from agy_cli_manager import manager
from . import coordination


DEFAULTS = {"failover": False, "continuation": "text"}
DEFAULT_STREAM = "compact"
FOLLOW_UP_CHOICES = ("queue", "immediate")
DEFAULT_FOLLOW_UP = "queue"
_OPTIONS = {"task_timeout_seconds", "stream", "follow_up"}
MODES = ("off", "text", "tools")
REQUIREMENTS = ("Failover needs Auto mode, auto-refresh, an enabled quota policy and shared history. "
                "The manager checks that another account has quota before switching.")


def validate_task_timeout(seconds):
    if type(seconds) is not int or not 0 <= seconds <= TIMEOUT_MAX:
        raise ValueError(f"Use a whole number of seconds from 0 to {int(TIMEOUT_MAX)}. Use 0 for no time limit.")
    return seconds


def validate_stream(stream):
    if stream not in ("compact", "chat", "full"):
        raise ValueError("Choose compact, chat or full for the chat stream.")
    return stream


def validate_follow_up(mode):
    if mode not in FOLLOW_UP_CHOICES:
        raise ValueError("Choose queue or immediate for follow-up messages.")
    return mode


def _validated(values):
    if (not isinstance(values, dict) or values.keys() - _OPTIONS != DEFAULTS.keys()
            or type(values["failover"]) is not bool or values["continuation"] not in MODES):
        raise ValueError("Invalid relay launch settings.")
    result = values.copy()
    # Keep the original on-disk and JSON format for the default choices.
    if not validate_task_timeout(result.get("task_timeout_seconds", 0)):
        result.pop("task_timeout_seconds", None)
    if validate_stream(result.get("stream", DEFAULT_STREAM)) == DEFAULT_STREAM:
        result.pop("stream", None)
    if validate_follow_up(result.get("follow_up", DEFAULT_FOLLOW_UP)) == DEFAULT_FOLLOW_UP:
        result.pop("follow_up", None)
    return result


def get_settings(state):
    """A partial or malformed record cannot opt a frontend into failover."""
    try:
        saved = _validated(state.get("relay_settings", DEFAULTS))
    except ValueError:
        return DEFAULTS.copy()
    options = state.get("relay_options", {})
    if isinstance(options, dict) and options.keys() <= _OPTIONS:
        try:
            return _validated({**saved, **options})
        except ValueError:
            pass
    return saved


def store_settings(state, values):
    # Beta 2 ignores failover if relay_settings contains any extra keys.
    # Read older inline time limits above and move them on the next save.
    saved = _validated(values)
    state["relay_settings"] = {key: saved.pop(key) for key in DEFAULTS}
    if saved:
        state["relay_options"] = saved
    else:
        state.pop("relay_options", None)


def configure(paths, *, reset=False, expected=None, **changes):
    """Merge edits with the latest state, without waiting for active turns to finish."""
    if reset and changes:
        raise ValueError("--reset cannot be combined with other relay settings.")
    if not reset and not changes:
        state = manager.load_state(paths)
        manager.require_feature(state, "relay")
        return get_settings(state)
    lock = coordination.admission if sys.platform.startswith("linux") else manager.manager_lock
    with lock(paths):
        state = manager.load_state(paths)
        manager.require_feature(state, "relay")
        if expected is not None and get_settings(state) != expected:
            raise ValueError("Relay settings changed elsewhere. Reopen with L before saving.")
        if reset:
            state.pop("relay_settings", None)
            state.pop("relay_options", None)
        else:
            store_settings(state, {**get_settings(state), **changes})
        manager.save_state(paths, state)
        return get_settings(state)
