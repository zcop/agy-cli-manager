"""Bounded manager quota checks for callers already holding the state lock.

These checks update cached readings and recommend a standby. Callers coordinate
any active sessions before committing a switch. Keep the original timestamp
keys so upgrades retain the limits on live requests.
"""
from dataclasses import dataclass, field

from . import manager
from .account_readiness import AccountBlock, active_account
from .quota_policy import timestamp


CHECK_INTERVAL = 60
CHECK_TIMEOUT = 15


@dataclass(frozen=True)
class Verification:
    state: dict = field(repr=False)
    outcome: str
    selected: str | None = None
    candidates: tuple[str, ...] = ()


def _recent(value, now, interval=CHECK_INTERVAL):
    last = timestamp(value)
    return last is not None and 0 <= (now - last).total_seconds() < interval


def refresh_locked(paths, name, binary, environment):
    """Refresh one saved profile under the caller's lock. Never trigger a switch."""
    try:
        manager._refresh_native_locked(paths, name, str(binary), CHECK_TIMEOUT, environment=environment)
    except (OSError, ValueError):
        return False
    return True


def refresh_due_locked(paths, state, binary, *, environment_for=None):
    """Check the active profile at an opted-in policy boundary, at most every 1–5 minutes."""
    active = state.get("active")
    if not binary or not manager._feature_flags(state)["auto-refresh"] or active not in state["accounts"]:
        return state
    meta = state["accounts"][active]
    now = manager.utc_now()
    age = manager._quota_policy(state.get("quota_policy"))["max_age_seconds"]
    interval = max(CHECK_INTERVAL, min(300, age))
    if any(_recent(meta.get(key), now, interval) for key in
           ("quota_pools_refreshed_at", "relay_graceful_check_at", "relay_quota_check_at")):
        return state
    account = active_account(paths, state)
    if isinstance(account, AccountBlock):
        return state
    env = environment_for(account.home, account.proxy) if environment_for else None
    meta["relay_graceful_check_at"] = now.isoformat()
    manager.save_state(paths, state)
    refresh_locked(paths, active, binary, env)
    return manager.load_state(paths)


def select_standby_locked(paths, state, *, family, minimum=0, binary=None, exhaustion=False,
                          can_resume=None, environment_for=None):
    """Use cached candidates first. An optional binary permits at most one stale probe."""
    active = state["active"]

    def select(current):
        eligible = (lambda name: can_resume(paths, current, name)) if can_resume else None
        return manager._select_quota_standby(
            paths, current, required_family=family, minimum=minimum, can_resume=eligible)

    selected, candidates, stale = select(state)
    if not stale or not binary or not manager._feature_flags(state)["auto-refresh"]:
        return state, selected, candidates

    # A verified exhaustion has its own per-account throttle. Do not let a
    # recent threshold probe prevent recovery from a real quota error.
    now = manager.utc_now()
    if not exhaustion and _recent(state.get("relay_graceful_standby_at"), now):
        return state, None, candidates
    env = None
    if environment_for:
        proxy = manager._normalize_proxy_config(state["accounts"][stale].get("proxy"))
        env = environment_for(manager.account_dir(paths, stale), proxy)
    if not exhaustion:
        state["relay_graceful_standby_at"] = now.isoformat()
        manager.save_state(paths, state)
    if not refresh_locked(paths, stale, binary, env):
        return state, None, candidates
    state = manager.load_state(paths)
    if state.get("active") != active:
        return state, None, []
    selected, candidates, _ = select(state)
    return state, selected, candidates


def verify_active_locked(paths, state, name, binary, *, family, environment=None, check_standby=False,
                         can_resume=None, environment_for=None) -> Verification:
    """Verify a reported limit, overriding a healthy cached reading once per minute."""
    if (state.get("active") != name or name not in state["accounts"]
            or not binary or not manager._feature_flags(state)["auto-refresh"]):
        return Verification(state, "refresh_required")
    meta = state["accounts"][name]
    now = manager.utc_now()
    if _recent(meta.get("relay_quota_check_at"), now):
        return Verification(state, "throttled")
    meta["relay_quota_check_at"] = now.isoformat()
    manager.save_state(paths, state)
    if not refresh_locked(paths, name, binary, environment):
        return Verification(state, "failed")
    state = manager.load_state(paths)
    if state.get("active") != name:
        return Verification(state, "active_changed")
    if not family:
        return Verification(state, "unknown_family")
    if not manager._is_family_quota_exhausted(state["accounts"][name], threshold_percent=0, family=family):
        return Verification(state, "unconfirmed")
    if not check_standby:
        return Verification(state, "exhausted")

    decision = manager.decide_quota_failover(state, family=family, exhaustion=True)
    if not decision.automatic:
        return Verification(state, "disabled")
    if can_resume and not can_resume(paths, state, name):
        return Verification(state, "cannot_resume")
    if decision.action != "switch":
        return Verification(state, "not_triggered")
    state, selected, candidates = select_standby_locked(
        paths, state, family=decision.required_family, binary=binary, exhaustion=True,
        can_resume=can_resume, environment_for=environment_for)
    if state.get("active") != name:
        return Verification(state, "active_changed")
    if manager.decide_quota_failover(state, family=family, exhaustion=True).action != "switch":
        return Verification(state, "quota_changed")
    return Verification(state, "ready" if selected else "no_candidate", selected, tuple(candidates))
