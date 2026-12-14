"""Relay command compatibility for shared profile history."""
from agy_cli_manager.manager import load_state, manager_lock, require_feature
from agy_cli_manager.profile_history import (
    CONVERSATIONS, MIGRATION, RESUME, history_home, share_history_locked,
)

__all__ = ["CONVERSATIONS", "MIGRATION", "RESUME", "history_home", "share_history"]


def share_history(paths, *, apply=False, detach=False):
    """Keep the relay command gated while the manager owns profile storage."""
    with manager_lock(paths):
        state = load_state(paths)
        require_feature(state, "relay")
        return share_history_locked(paths, state, apply=apply, detach=detach)
