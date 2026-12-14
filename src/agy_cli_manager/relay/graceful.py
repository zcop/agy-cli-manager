"""Manual and rule-based relay switches at completed turn boundaries."""
from contextlib import contextmanager
from datetime import timedelta
import select
import sys
import time
from uuid import UUID, uuid4

from agy_cli_manager import manager
from agy_cli_manager.quota_policy import timestamp
from . import coordination, quota, rules, switch_pause
from .sessions import TurnBlocked
from .shared import MIGRATION, RESUME, history_home

PENDING = "relay_graceful_pending"
SUPPRESSED = "relay_graceful_suppressed"


def _result(status, message, **fields):
    return {"status": status, "message": message, **fields}


def _refresh_due(paths, state, binary):
    """Only explicitly enabled automatic rules can query usage at turn boundaries."""
    active = state["active"]
    meta = state["accounts"][active]
    now = manager.utc_now()
    age = manager._quota_policy(state.get("quota_policy"))["max_age_seconds"]
    interval = timedelta(seconds=max(60, min(300, age)))
    for key in ("quota_pools_refreshed_at", "relay_graceful_check_at", "relay_quota_check_at"):
        last = timestamp(meta.get(key))
        if last and timedelta() <= now - last < interval:
            return state
    home = manager.account_dir(paths, active)
    check = manager.verify_account(paths, active, meta)
    if not check["has_access_token"] or check["problem_status"] in {"disabled", "cooldown", "logged_out"}:
        return state
    meta["relay_graceful_check_at"] = now.isoformat()
    manager.save_state(paths, state)
    try:
        manager._refresh_native_locked(paths, active, str(binary), quota.CHECK_TIMEOUT,
                                       environment=quota.worker_environment(home, check["proxy"]))
    except (OSError, ValueError):
        pass  # Keep the last reading. The rule independently checks freshness.
    return manager.load_state(paths)


def _observation(state, rule, policy):
    active = state["active"]
    observation = dict(source=active, rule=rule, reading=state["accounts"][active].get("quota_pools_refreshed_at"))
    if policy:
        observation["quota_policy"] = policy
    return observation


def _valid_request(pending):
    """A partial or damaged record cannot authorize a profile change."""
    if not isinstance(pending, dict) or type(pending.get("automatic")) is not bool:
        return False
    if pending.get("quota_family") not in (None, *manager.USAGE_FAMILY_NAMES):
        return False
    try:
        UUID(str(pending.get("request_id")))
        rules.validate(pending.get("rule"))
    except ValueError:
        return False
    return all(isinstance(pending.get(key), str) and pending[key] for key in ("source", "target"))


def _standby_probe(paths, state, binary):
    # All frontends share this throttle, including failed standby checks.
    last = timestamp(state.get("relay_graceful_standby_at"))
    now = manager.utc_now()
    if last and timedelta() <= now - last < timedelta(seconds=quota.CHECK_INTERVAL):
        return None
    state["relay_graceful_standby_at"] = now.isoformat()
    manager.save_state(paths, state)
    return str(binary)


def _advance(paths, group, state, *, manual=False, binary=None):
    """Decide under admission without interrupting or waiting on running turns."""
    active = state.get("active")
    if MIGRATION in state:
        return _result("blocked", RESUME, reason="history_migration")
    paused = switch_pause.status(state)
    if paused and not manual:
        return paused
    pending = state.get(PENDING)
    if PENDING in state and not _valid_request(pending):
        state.pop(PENDING)
        manager.save_state(paths, state)
        return _result("cancelled", "Invalid graceful switch request discarded. No account change was made.")
    rule = rules.get_rule(state)
    decision = rules.decision(state, rule)
    policy = decision.policy
    # Only a verified exhaustion pins a model family across explicit retries.
    # An ordinary request can be retried after changing the selected pools.
    quota_family = pending.get("quota_family") if pending else None
    if paused and paused.get("trigger") == "quota" and paused.get("family") in manager.USAGE_FAMILY_NAMES:
        quota_family = paused["family"]
    automatic = decision.automatic
    auto_refresh = manager._feature_flags(state)["auto-refresh"]
    if pending and (pending["source"] != active or pending.get("quota_policy") != policy or
                    (pending["automatic"] and (not automatic or pending["rule"] != rule))):
        state.pop(PENDING)
        manager.save_state(paths, state)
        return _result("cancelled", "The account or rule changed. The previous switch was cancelled.")
    if not manual and not pending and not automatic:
        return None
    if state.get("pending_relay_switch"):
        return _result("blocked", manager.SWITCH_RECOVERY_MESSAGE)
    if pending:
        rule = pending["rule"]
        decision = rules.decision(state, rule)
    family = quota_family or decision.required_family
    manual_trigger = "quota" if quota_family else "manual"
    if manual and (not active or active not in state["accounts"]
                   or not manager._eligible_switch_candidates(state, exclude=active)):
        return switch_pause.block(paths, state, trigger=manual_trigger, family=family)
    if not active or active not in state["accounts"] or not state.get("shared_conversations"):
        return _result("blocked", "A selected account and shared history are required for a graceful switch.")
    history_home(paths, state, manager.account_dir(paths, active))
    busy = group.busy()
    if pending and busy:
        return _waiting(pending)
    if pending:
        manual = not pending["automatic"]
    probe = None
    if not manual:
        if binary and auto_refresh:
            state = _refresh_due(paths, state, binary)
        if (rules.decision(state, rule).action != "switch"
                or _observation(state, rule, policy) == state.get(SUPPRESSED)):
            if pending:
                state.pop(PENDING, None)
                manager.save_state(paths, state)
                return _result("cancelled", "The quota rule no longer matches. Switch cancelled.")
            return None
        if not pending and auto_refresh and binary:
            probe = _standby_probe(paths, state, binary)
    minimum = 0 if manual or family is None else rule["threshold_percent"]
    state, target, candidates = quota.standby_locked(paths, state, family=family, binary=probe,
                                                     minimum=minimum)
    # Keep the previous hold on disk until the replacement decision is
    # durable. A crash during verification must not release held prompts.
    if pending:
        state.pop(PENDING, None)
    if state.get("active") != active or (target and pending and pending["target"] != target):
        if pending:
            manager.save_state(paths, state)
        return _result("cancelled", "Account selection changed. The previous switch was cancelled.")
    if not manual and rules.decision(state, rule).action != "switch":
        if pending:
            manager.save_state(paths, state)
        return _result("cancelled", "The quota rule no longer matches. Switch cancelled.")
    if not target:
        return switch_pause.block(paths, state, trigger=manual_trigger if manual else "threshold",
                                  family=family, candidates=candidates, minimum=minimum)
    if not pending:
        pending = dict(source=active, target=target, request_id=str(uuid4()), automatic=not manual,
                       rule=rule, quota_policy=policy, quota_family=quota_family,
                       started_at=manager.utc_now().isoformat())
    if busy:
        state.pop(switch_pause.PAUSE, None)
        state[PENDING] = pending
        manager.save_state(paths, state)
        return _waiting(pending)
    try:
        quota.activate_locked(paths, state, target, pending["request_id"], family=family,
                              reason="manual" if manual else "threshold", trigger="relay-graceful",
                              pause_trigger=manual_trigger if manual else "threshold")
    except quota.ActivationError as exc:
        return switch_pause.status(manager.load_state(paths)) or _result("blocked", str(exc))
    return _result("switched", "Graceful switch complete. Chats resume on the next prompt.")


def _waiting(pending):
    wait = pending["rule"]["wait"]
    action = "Holding new prompts." if wait == "hold" else "Still accepting new prompts."
    return _result("waiting", f"Waiting for all running turns to finish. {action} Use /relay switch cancel to cancel.",
                   wait=wait, automatic=pending["automatic"])


def request(paths, *, cancel=False):
    """Request a manual graceful switch or cancel a pending one across workspaces."""
    if not sys.platform.startswith("linux"):
        raise ValueError("Relay switching requires Linux.")
    expected = manager.load_state(paths).get("active")
    with coordination.admission(paths) as group:
        state = manager.load_state(paths)
        manager.require_feature(state, "relay")
        if state.get("pending_relay_switch"):
            return switch_pause.status(state)
        if expected != state.get("active"):
            return _result("cancelled", "The account already changed. No additional switch requested.")
        if not cancel:
            return _advance(paths, group, state, manual=True)
        paused = switch_pause.status(state)
        pending = state.pop(PENDING, None)
        if not pending and not paused:
            return _result("idle", "No graceful switch is waiting.")
        state.pop(switch_pause.PAUSE, None)
        rule = rules.get_rule(state)
        if (rule["mode"] == "auto" and state.get("active") in state["accounts"]
                and (paused or (_valid_request(pending) and pending["source"] == state.get("active")))):
            state[SUPPRESSED] = _observation(state, rule, rules.decision(state, rule).policy)
        manager.save_state(paths, state)
        if paused:
            return _result("cancelled", "Switch cancelled. Send a new prompt when the current account is usable.")
        return _result("cancelled", "Graceful switch cancelled. New prompts are welcome.")


def status(state):
    paused = switch_pause.status(state)
    if paused:
        return paused
    pending = state.get(PENDING)
    if _valid_request(pending) and pending["source"] == state.get("active"):
        return _waiting(pending)
    return _result("idle", "No graceful switch is waiting.")


def _wait_for_change(paths, peer, snapshot):
    # State is atomically replaced on cancellation or switch. Wait outside
    # admission without opening SQLite or recreating the writer lock in a loop.
    # Occasionally recheck the turn lock in case the last owner crashed.
    for _ in range(10):
        if peer is None:
            time.sleep(.2)
        elif select.select([peer], [], [], .2)[0]:
            raise TurnBlocked("Frontend disconnected before generation.")
        if paths.state_file.stat().st_ino != snapshot:
            return


@contextmanager
def admit(paths, binary, turn, peer):
    """Hold only the caller's unstarted prompt, releasing both locks between checks."""
    held = False
    last_stop = None
    while True:
        with coordination.admission(paths) as group:
            if peer is not None and select.select([peer], [], [], 0)[0]:
                raise TurnBlocked("Frontend disconnected before generation.")
            state = manager.load_state(paths)
            manager.require_feature(state, "relay")
            row = turn.db.execute("SELECT back FROM sessions WHERE front=?", (turn.front,)).fetchone()
            previous = row[0] if row else None
            if previous:
                group.claim(previous)
            turn.check_pending()
            if held and last_stop != state.get(switch_pause.LAST_STOP) and not switch_pause.status(state):
                raise TurnBlocked("The switch failed. Your held message stayed local. "
                                  "Check /relay switch status and send a new prompt when ready.")
            result = _advance(paths, group, state, binary=binary)
            if result and result["status"] == "blocked":
                raise TurnBlocked(result["message"] + " Your message stayed local.")
            if not result or result.get("wait") != "hold":
                if result:
                    turn.notice = result["message"]
                source = manager.load_state(paths)["active"] if result else state.get("active")
                try:
                    yield group, previous
                finally:
                    if turn.started:
                        _finish(paths, group, binary, source, turn)
                return
            held = True
            last_stop = state.get(switch_pause.LAST_STOP)
            snapshot = paths.state_file.stat().st_ino
        _wait_for_change(paths, peer, snapshot)


def _finish(paths, group, binary, source, turn):
    """Preserve the original result even when switching fails after completion."""
    try:
        state = manager.load_state(paths)
        if source != state.get("active"):
            turn.notice = None
            return
        if paused := switch_pause.status(state):
            # This worker may have parked after the switch request was refused.
            turn.notice = paused["message"]
            manager._stop_idle_relay_workers(paths)
            return
        result = _advance(paths, group, state, binary=binary)
        if result:
            turn.notice = result["message"]
    except (OSError, ValueError, RuntimeError):
        turn.notice = "Could not finish the graceful switch. Check relay status."
