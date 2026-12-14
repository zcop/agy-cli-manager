"""Local, manager-wide rules for switching at a quota threshold."""
import sys

from agy_cli_manager import manager
from . import coordination


DEFAULT = dict(mode="manual", family="gemini", window="either",
               threshold_percent=manager.DEFAULT_SHORT_SWITCH_THRESHOLD_PERCENT, wait="hold")
CHOICES = {
    "mode": ("manual", "auto"),
    "family": manager.USAGE_FAMILY_NAMES,
    "window": ("either", *manager.USAGE_WINDOW_NAMES),
    "wait": ("hold", "idle", "immediate"),
}


def _percent(value):
    return type(value) in (int, float) and 0 <= value <= 100


def validate(rule):
    if not isinstance(rule, dict) or rule.keys() != DEFAULT.keys():
        raise ValueError("Invalid graceful relay rule fields.")
    for key, options in CHOICES.items():
        if rule[key] not in options:
            raise ValueError(f"Invalid graceful relay {key}.")
    if rule["wait"] == "immediate" and rule["mode"] != "auto":
        raise ValueError("Immediate switching requires --mode auto.")
    if not _percent(rule["threshold_percent"]):
        raise ValueError("The graceful relay threshold must be between 0 and 100.")
    return dict(rule, threshold_percent=float(rule["threshold_percent"]))


def get_rule(state):
    """A damaged saved rule must never enable automatic switching."""
    try:
        return validate(state.get("relay_graceful", DEFAULT))
    except ValueError:
        return DEFAULT.copy()


def decision(state, rule, now=None):
    """Supply the user's timing preferences and session constraints to the manager."""
    rule = validate(rule)
    return manager.decide_quota_failover(
        state, family=rule["family"], window=rule["window"], threshold_percent=rule["threshold_percent"],
        allow_automatic=rule["mode"] == "auto" and bool(state.get("shared_conversations")), now=now,
    )


def matches(state, rule, now=None):
    try:
        return bool(decision(state, rule, now).low_readings)
    except ValueError:
        return False


def pool_label(name):
    """Pool names can come from the usage response. Keep notices on one line."""
    return "".join(c if c.isprintable() else " " for c in name[:80])


def policy_summary(policy):
    if not policy["enabled"]:
        return "Quota switching is disabled."
    names = ", ".join(pool_label(name) for name in policy["pools"])
    match = policy["match"].upper() if len(policy["pools"]) > 1 else "Single pool"
    return f"{match} ({names}) at {policy['threshold_percent']:g}% remaining or less."


def configure(paths, *, preview=False, **changes):
    """Merge edits under relay admission so active turns can keep running."""
    lock = coordination.admission if sys.platform.startswith("linux") else manager.manager_lock
    with lock(paths):
        state = manager.load_state(paths)
        manager.require_feature(state, "relay")
        current = get_rule(state)
        if changes.get("mode") == "manual" and current["wait"] == "immediate":
            changes.setdefault("wait", "hold")
        rule = validate({**current, **changes})
        saved = bool(changes) and not preview
        if saved:
            if rule != current:
                state.pop("relay_graceful_suppressed", None)
                pending = state.get("relay_graceful_pending")
                if isinstance(pending, dict) and pending.get("automatic"):
                    state.pop("relay_graceful_pending")
            state["relay_graceful"] = rule
            manager.save_state(paths, state)
        result = decision(state, rule)
        return dict(rule=rule, matches=bool(result.low_readings), preview=preview, saved=saved,
                    quota_source=result.source, quota_policy=result.policy, low_readings=result.low_readings,
                    action=result.action)


def describe(rule, policy=None):
    if policy is None:
        family = "Gemini" if rule["family"] == "gemini" else "Claude/GPT"
        window = {"short": "the five-hour", "weekly": "the weekly", "either": "either the five-hour or weekly"}
        condition = (f"fresh cached usage shows {rule['threshold_percent']:g}% or less {family} quota remaining "
                     f"in {window[rule['window']]} window")
    else:
        condition = "the manager's quota policy matches"
    if policy is not None and not policy["enabled"]:
        action = "Quota warnings and automatic switches are disabled. Use /relay switch to request a switch."
    elif rule["mode"] == "manual":
        action = f"Manual mode. Warn when {condition}. Use /relay switch at any time."
    else:
        action = (f"Automatic mode. Request a switch when {condition}.\n"
                  "This requires shared history and automatic switching enabled in the manager. "
                  "With auto-refresh enabled, the relay may make throttled usage checks between turns.")
    if policy and policy["enabled"]:
        action += (f"\nManager quota policy: {policy_summary(policy)}\n"
                   "Use quota-policy to change the pools or threshold. Family and window settings are inactive.")
    if rule["wait"] == "immediate":
        if policy is None or policy["enabled"]:
            action += ("\nWhen a turn starts or finishes, an automatic switch interrupts other running chats "
                       "after verifying a standby.")
        return action + "\nManual requests wait for current turns to finish."
    wait = ("hold new prompts until current turns finish and the switch is resolved."
            if rule["wait"] == "hold" else
            "keep accepting prompts until all workers are idle together. Continuous traffic may delay the switch indefinitely.")
    return f"{action}\nWhile a switch is pending, {wait}"
