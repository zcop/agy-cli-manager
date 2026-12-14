"""Keep backend work paused across workspaces until a switch is resolved."""
from uuid import uuid4

from agy_cli_manager import manager
from agy_cli_manager.quota_policy import timestamp


PAUSE = "relay_switch_pause"
LAST_STOP = "relay_last_switch_stop"


def status(state):
    if state.get("pending_relay_switch"):
        return dict(status="blocked", reason="unconfirmed", message=manager.SWITCH_RECOVERY_MESSAGE)
    record = state.get(PAUSE)
    if not isinstance(record, dict) or record.get("source") != state.get("active"):
        return None
    family = record.get("family")
    label = "Claude/GPT" if family == "other" else "Gemini"
    reason = record.get("reason") if isinstance(record.get("reason"), str) else "unverified"
    explanations = {
        "no_account": "No saved accounts. Run agy-cli-manager login NAME or agy-cli-manager import-current NAME.",
        "no_selection": "No saved account selected.",
        "no_standby": "No eligible standby. Add or enable another account and check shared history.",
        "no_quota": (f"All eligible standbys are out of {label} quota." if family else
                     "Every eligible standby is blocked by exhausted quota in the selected pools."),
        "low_quota": (f"No eligible standby has enough {label} quota for this switch." if family else
                      "No eligible standby meets the selected pool threshold."),
        "unverified": (f"No verified {label} standby. Check quota policy and usage." if family else
                       "No standby has verified quota for the selected pool policy."),
        "activation_failed": "Profile activation was blocked or failed. Check agy-cli-manager status.",
        "shutdown_failed": "Could not confirm backend shutdown. Check agy-cli-manager relay workers.",
    }
    message = "Relay paused. " + explanations.get(reason, explanations["unverified"])
    reset = timestamp(record.get("reset_at"))
    if reset and reset > manager.utc_now():
        message += f" Earliest known standby reset is {reset.isoformat()}."
    if reason in ("no_account", "no_selection"):
        message += " Run agy-cli-manager switch NAME to select an account."
    elif reason in ("activation_failed", "shutdown_failed"):
        message += " Use /relay switch to retry or /relay switch cancel to keep the current account."
    else:
        message += (" The active account was retained. Run agy-cli-manager refresh-usage NAME for a standby,"
                    " then /relay switch to retry, or /relay switch cancel to keep the current account if usable.")
    return dict(status="blocked", reason=reason, family=family, trigger=record.get("trigger"),
                reset_at=reset.isoformat() if reset else None, message=message)


def record_stop(paths, state, *, trigger, family, reason, reset=None):
    """Replace a wait with a persistent pause in one state update."""
    state.pop("relay_graceful_pending", None)
    state[PAUSE] = dict(source=state.get("active"), reason=reason, family=family,
                        trigger=trigger, reset_at=reset)
    # A held prompt can miss the entire pause if another frontend cancels quickly.
    state[LAST_STOP] = str(uuid4())
    manager.save_state(paths, state)


def block(paths, state, *, trigger, family, candidates=(), minimum=0):
    """Publish the stop before retiring idle workers. Running turns may finish."""
    reason, reset = manager._standby_shortfall(state, candidates, family, minimum)
    record_stop(paths, state, trigger=trigger, family=family, reason=reason, reset=reset)
    result = status(state)
    try:
        manager._stop_idle_relay_workers(paths, state)
    except (OSError, ValueError):
        result["message"] += " Could not confirm idle worker shutdown. Check relay workers."
    return result
