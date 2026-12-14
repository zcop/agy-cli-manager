"""Saved defaults for new foreground relay sessions under one manager root."""
import sys

from agy_cli_manager import manager
from . import coordination


DEFAULTS = {"failover": False, "continuation": "text"}
MODES = ("off", "text", "tools")
REQUIREMENTS = ("Failover needs Auto mode, auto-refresh, an enabled quota policy and shared history. "
                "The manager checks that another account has quota before switching.")


def _valid(values):
    return (isinstance(values, dict) and values.keys() == DEFAULTS.keys()
            and type(values["failover"]) is bool and values["continuation"] in MODES)


def get_settings(state):
    """A partial or malformed record cannot opt a frontend into failover."""
    saved = state.get("relay_settings")
    return (saved if _valid(saved) else DEFAULTS).copy()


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
        else:
            updated = {**get_settings(state), **changes}
            if not _valid(updated):
                raise ValueError("Invalid relay launch settings.")
            state["relay_settings"] = updated
        manager.save_state(paths, state)
        return get_settings(state)
