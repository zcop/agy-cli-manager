"""Local active profile checks, independent of switching policy and relay sessions."""
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import manager


@dataclass(frozen=True)
class ReadyAccount:
    home: Path
    proxy: dict = field(repr=False)


@dataclass(frozen=True)
class AccountBlock:
    reason: str
    reset_at: datetime | None = None


def cached_quota_block(accounts: dict, active: str, family: str) -> AccountBlock | None:
    """Only a known zero in the requested family blocks use, regardless of switch thresholds."""
    now = manager.utc_now()

    def exhausted(meta):
        windows = manager._usage_windows_for_family(meta, family)
        return [manager.parse_timestamp(window.get("reset_at")) for name, window in windows.items()
                if manager._is_usage_window_exhausted(meta, name, now, threshold_percent=0, family=family)]

    active_limits = exhausted(accounts[active])
    if not active_limits:
        return None
    resets = []
    for name, meta in accounts.items():
        if not meta.get("enabled", True):
            continue
        blocked = active_limits if name == active else exhausted(meta)
        if not blocked:
            return AccountBlock("quota_exhausted")
        # The first usable profile needs all of its limiting windows to reset.
        if None not in blocked:
            resets.append(max(blocked))
    return AccountBlock("all_quota_exhausted", min(resets, default=None))


def active_account(paths: manager.ManagerPaths, state: dict, *, family: str | None = None,
                   check_quota: bool = True) -> ReadyAccount | AccountBlock:
    """Check a caller's locked snapshot without refreshing or switching accounts.

    Omit family for profile-only access. Skipping quota verification still honors
    account and family cooldowns.
    """
    accounts = state["accounts"]
    active = state.get("active")
    if not accounts:
        return AccountBlock("empty_pool")
    if not active or active not in accounts:
        return AccountBlock("no_active_account")
    meta = accounts[active]
    if meta.get("enabled") is not True:
        return AccountBlock("disabled")
    if family and check_quota:
        block = cached_quota_block(accounts, active, family)
        if block:
            return block
    check = manager.verify_account(paths, active, meta)
    if check["problem_status"] == "cooldown" or (family and manager._family_cooldown_active(meta, family)):
        return AccountBlock("cooldown")
    home = manager.account_dir(paths, active)
    if (not check["has_access_token"] or check["problem_status"] == "logged_out"
            or not (home / ".gemini").is_dir()):
        return AccountBlock("invalid_credential")
    return ReadyAccount(home, check["proxy"])
