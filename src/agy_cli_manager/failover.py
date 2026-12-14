"""Plan standalone manager actions from local evidence, then execute under lock.

Refreshes, CLI callers and the log watcher share this path. A running relay
coordinates its own workers using the manager's quota and standby checks.
"""
from dataclasses import dataclass, field

from . import manager as m


@dataclass(frozen=True)
class Plan:
    active: str | None
    source: str
    action: str
    reason: str
    required_family: str | None = None
    candidate: str | None = None
    low_readings: dict = field(default_factory=dict)
    blocked_reason: str | None = None
    reset_at: str | None = None
    mark_bad: bool = False
    cooldown_minutes: int = 0


def plan(paths, state, *, family, force, log_cooldown=None) -> Plan:
    """Plan a cached check or a real log event. Never refresh or change profiles here."""
    active = state.get("active")
    meta = state["accounts"].get(active)
    policy = m._quota_policy(state.get("quota_policy"))
    switch = m._state_switch_policy(state)
    automatic = force or m.get_switch_mode(state) == "auto"
    event = log_cooldown is not None
    now = m.utc_now()
    source = "pools" if policy["configured"] else "family"
    if state.get("pending_relay_switch"):
        return Plan(active, "selection", "blocked", "unconfirmed", blocked_reason="unconfirmed")
    if not meta:
        reason = "active_missing" if active else "no_active_account"
        if event:
            return Plan(active, "selection", "blocked", reason, family)
        target = m._best_switch_candidate(paths, state, exclude=active, required_family=family)
        if not target:
            return Plan(active, "selection", "blocked", reason, family, blocked_reason="no_standby")
        if not automatic:
            return Plan(active, "selection", "warn", reason, family, target, blocked_reason="manual_mode")
        if not force and m._relay_has_sessions(paths, state):
            return Plan(active, "selection", "await_relay", "awaiting_relay", family)
        return Plan(active, "selection", "switch", reason, family, target)

    # Authentication and repeated refresh failures are independent health
    # policies. A log line alone never reports either kind of failure.
    health = m._derive_health_status(paths, active, meta) if not event else None
    failed = not event and m._refresh_failure_threshold_reached(meta, switch["refresh_failure_threshold"])
    requested = family or "gemini"
    readings = {}
    mark_bad = True
    if health in ("auth_missing", "auth_expired"):
        source, reason, cooldown = "health", health, 60
    elif failed and (policy["configured"] or not policy["enabled"]):
        source, reason, cooldown = "health", "refresh_failed", 10
    elif not policy["enabled"]:
        return Plan(active, source, "stay", "quota_disabled", family)
    elif event and not policy["configured"]:
        # A native quota banner is stronger evidence than the cached percentage.
        reason, cooldown = "quota", log_cooldown
    else:
        # A forced family check explicitly targets that family. Automatic
        # checks still require the saved ANY/ALL rule before rotating.
        evidence = state
        if family and force and policy["configured"]:
            evidence = dict(state, quota_policy=dict(policy, configured=False))
        decision = m.decide_quota_failover(evidence, family=requested, now=now, allow_legacy=True)
        readings = decision.low_readings
        source = decision.source
        if not readings:
            if failed:
                source, reason, cooldown = "health", "refresh_failed", 10
            elif (family and automatic and not force and source == "pools"
                  and m._quota_current(meta, policy, now, allow_legacy=True)
                  and m._is_family_quota_exhausted(meta, now, family=family,
                                                  threshold_percent=switch["family_thresholds"][family])
                  and m._relay_has_sessions(paths, state)):
                # A low requested model can need session coordination even
                # when a separate account-wide pool rule does not match.
                return Plan(active, source, "await_relay", "awaiting_relay", family)
            else:
                fresh = m._quota_current(meta, policy, now, allow_legacy=source == "family")
                reason = "rule_not_matched" if fresh else "usage_not_current"
                return Plan(active, source, "stay", reason, family)
        elif source == "pools":
            reason, cooldown, mark_bad = "pool_quota_exhausted", 0, False
        else:
            reason = f"{family}_quota_exhausted" if family else "quota_exhausted"
            cooldown = m._cooldown_minutes_from_family_quota(
                meta, now, threshold_percent=switch["family_thresholds"][requested], family=requested)

    if automatic and not force and m._relay_has_sessions(paths, state):
        return Plan(active, source, "await_relay", "awaiting_relay", family, low_readings=readings)

    blocked, reset = None, None
    if source == "pools":
        target, candidates, _ = m._select_quota_standby(paths, state, required_family=family)
        if not target:
            blocked, reset = m._standby_shortfall(state, candidates, family, 0)
    else:
        considered = []
        target = m._best_switch_candidate(paths, state, exclude=active, required_family=family,
                                          ignore_pools=bool(force and family), considered=considered)
        if not target:
            blocked, reset = m._standby_shortfall(state, considered, requested, 0, allow_legacy=True)
            # A threshold warning is not a failed request. Keep the usable
            # balance when there is nowhere better to send the next turn.
            if source == "family" and not event and not m._is_family_quota_exhausted(
                meta, now, threshold_percent=0, family=requested
            ):
                mark_bad, cooldown = False, 0

    if not automatic:
        return Plan(active, source, "warn", reason, family, target, readings, "manual_mode", reset)
    return Plan(active, source, "switch" if target else "blocked", reason, family, target,
                readings, blocked, reset, mark_bad, cooldown)


def execute_locked(paths, state, decision, *, trigger=None):
    """Apply exactly the manager's selection under the same lock as the decision."""
    previous = decision.active
    if decision.reason == "unconfirmed":
        m._require_confirmed_profile(state)
    if decision.action in ("stay", "warn", "await_relay"):
        outcome = "awaiting_relay" if decision.action == "await_relay" else "not_triggered"
        return m.RotationResult(previous, previous, None, False, decision.reason, 0, outcome)
    if decision.source == "selection":
        if decision.candidate:
            state = m._activate_account_locked(paths, state, decision.candidate, commit=True)
        return m.RotationResult(previous, state.get("active"), decision.candidate, False,
                                decision.reason, 0, "switched" if decision.candidate else "no_active")
    return m._commit_rotation_locked(
        paths, state, decision.candidate, reason=decision.reason, family=decision.required_family,
        trigger=trigger or ("quota-policy" if decision.source == "pools" else "ensure-active"),
        mark_bad=decision.mark_bad, cooldown_minutes=decision.cooldown_minutes,
    )
