"""Preview and apply a complete failover configuration without changing profiles."""
import sys
import textwrap

from . import manager
from .account_readiness import AccountBlock, active_account
from .profile_history import MIGRATION, RESUME, history_home


PRESETS = {
    "manual": "Warn me at 10% remaining. I choose when to switch.",
    "balanced": "At 10%, wait for tasks to finish. Switch immediately on a verified quota error.",
    "aggressive": "Switch at 10% even during tasks. AGY may repeat tool actions.",
    "custom": "Choose the threshold, switch timing and how to resume.",
}
TIMING = {
    "notify": "Notify me and wait",
    "wait": "Hold new prompts. Switch when tasks finish.",
    "idle": "Accept new prompts. Switch when all chats are idle.",
    "immediate": "Switch immediately, interrupting running tasks",
}
WAIT = {"notify": "hold", "wait": "hold", "idle": "idle", "immediate": "immediate"}

HISTORY_SETUP = ("Preview shared history with agy-cli-manager share-history. "
                 "All linked accounts can read these chats. If you agree, run agy-cli-manager share-history --apply.")
HISTORY_CHECK = "Check the active account's shared history with agy-cli-manager share-history."
ACCOUNT_SETUP = "Add accounts with agy-cli-manager login NAME and select one with agy-cli-manager switch NAME."
RELAY_SETUP = "Relay is disabled. Run agy-cli-manager features enable relay to use automatic relay presets."
POOL_SETUP = "Select at least one quota pool with agy-cli-manager quota-policy --pool NAME."


def _snapshot(paths):
    # A first look at setup must not initialize a manager or probe an account.
    if not paths.state_file.exists():
        return {"active": None, "accounts": {}}
    return manager._read_state(paths)


def _current(state, flags):
    """Compare only preferences affected by setup, never profiles or usage samples."""
    current = dict(switch_mode=manager.get_switch_mode(state), auto_refresh=flags["auto-refresh"],
                   quota_policy=manager._quota_policy(state.get("quota_policy")),
                   family_thresholds=manager._state_switch_policy(state)["family_thresholds"])
    if flags["relay"]:
        from .relay import rules, settings
        current.update(relay_rule=rules.get_rule(state), relay_settings=settings.get_settings(state))
    return current


def _custom(current):
    rule = current.get("relay_rule", {})
    launch = current.get("relay_settings", {})
    policy = current["quota_policy"]
    threshold = rule.get("threshold_percent", current["family_thresholds"]["gemini"])
    automatic = current["switch_mode"] == "auto" and policy["enabled"]
    timing = "notify"
    if automatic and rule.get("mode") == "auto":
        timing = {"hold": "wait", "idle": "idle", "immediate": "immediate"}[rule["wait"]]
    switch = automatic and launch.get("failover")
    mode = launch["continuation"] if switch else "off"
    return dict(threshold_percent=policy["threshold_percent"] if policy["configured"] else threshold,
                at_threshold=timing, on_exhaustion="switch" if switch else "notify",
                resume="manual" if mode == "off" else "automatic", include_tool_work=mode == "tools")


def _choices(current, preset, changes):
    if not isinstance(preset, str) or preset not in PRESETS:
        raise ValueError("Unknown failover preset.")
    if preset != "custom":
        if changes:
            raise ValueError("Use --preset custom to change individual choices.")
        manual = preset == "manual"
        return dict(threshold_percent=10.0,
                    at_threshold={"manual": "notify", "balanced": "wait", "aggressive": "immediate"}[preset],
                    on_exhaustion="notify" if manual else "switch",
                    resume="manual" if manual else "automatic", include_tool_work=preset == "aggressive")
    values = _custom(current)
    if changes.keys() - values.keys():
        raise ValueError("Unknown setup setting.")
    values.update(changes)
    threshold = values["threshold_percent"]
    if type(threshold) not in (float, int) or not 0 <= threshold <= 100:
        raise ValueError("Quota remaining must be between 0 and 100 percent.")
    if (not isinstance(values["at_threshold"], str) or values["at_threshold"] not in TIMING
            or values["on_exhaustion"] not in ("notify", "switch")
            or values["resume"] not in ("automatic", "manual") or type(values["include_tool_work"]) is not bool):
        raise ValueError("Invalid failover setting.")
    if values["on_exhaustion"] == "notify":
        if changes.get("resume") == "automatic" or changes.get("include_tool_work"):
            raise ValueError("Automatic resume requires --on-exhaustion switch.")
        values["resume"] = "manual"
    if values["resume"] == "manual":
        if changes.get("include_tool_work"):
            raise ValueError("Including tool work requires automatic resume.")
        values["include_tool_work"] = False
    return values


def _check_accounts(paths, state, family, minimum, blockers, warnings):
    """Use the manager's local eligibility checks. Only runtime may refresh quota."""
    if MIGRATION in state:
        blockers.append(RESUME)
        return
    shared = state.get("shared_conversations")
    active = active_account(paths, state)
    if isinstance(active, AccountBlock):
        if active.reason in ("empty_pool", "no_active_account"):
            blockers.append(ACCOUNT_SETUP)
        else:
            blockers.append("The selected profile is unavailable. Check agy-cli-manager verify-accounts.")
    elif shared:
        try:
            history_home(paths, state, active.home)
        except (OSError, ValueError):
            blockers.append(HISTORY_CHECK)

    def linked(name):
        if not shared:
            return True  # Report missing accounts independently of missing history.
        try:
            history_home(paths, state, manager.account_dir(paths, name))
            return True
        except (OSError, ValueError):
            return False

    target, eligible, stale = manager._select_quota_standby(
        paths, state, required_family=family, minimum=minimum, can_resume=linked)
    if not eligible or len(state["accounts"]) < 2:
        blockers.append("Add or enable a standby account and check its login and history link.")
    elif not target:
        reason = "Standby usage needs verification." if stale else "No standby currently meets the quota rule."
        warnings.append(reason + " The manager must verify a standby before it can switch.")
    if not shared:
        blockers.append(HISTORY_SETUP)


def _plan(paths, state, preset, changes):
    flags = manager._feature_flags(state)
    current = _current(state, flags)
    values = _choices(current, preset, changes)
    threshold = values["threshold_percent"]
    timing = values["at_threshold"]
    failover = values["on_exhaustion"] == "switch"
    automatic = failover or timing != "notify"
    policy = dict(current["quota_policy"], enabled=True, threshold_percent=threshold)
    result = dict(preset=preset, current=current, settings=values, applied=False, blockers=[], warnings=[],
                  switch_mode="auto" if automatic else "manual",
                  auto_refresh=automatic or flags["auto-refresh"], relay=flags["relay"],
                  quota_source="pools" if policy["configured"] else "family")
    blockers, warnings = result["blockers"], result["warnings"]
    if state.get("pending_relay_switch"):
        blockers.append(manager.SWITCH_RECOVERY_MESSAGE)
    if policy["configured"] and not policy["pools"]:
        blockers.append(POOL_SETUP)
    if automatic and not flags["relay"]:
        blockers.append(RELAY_SETUP)
    if automatic and not flags["auto-refresh"]:
        warnings.append("This preset enables auto-refresh, which can contact Google for usage checks.")
    if not current["quota_policy"]["enabled"]:
        warnings.append("This preset enables the quota policy.")
    if values["include_tool_work"]:
        warnings.append("AGY may repeat a tool action. Choose this only for work that is safe to repeat.")
    if timing == "immediate":
        warnings.append("At the next matching quota check the relay can interrupt other running chats.")
    if timing != "notify" and not failover:
        warnings.append("A quota error only notifies you. Threshold checks can still switch at zero.")
    if state.get("relay_switch_pause"):
        warnings.append("A paused switch stays paused. Check agy-cli-manager relay status.")
    proposed = dict(state, switch_mode=result["switch_mode"], quota_policy=policy)
    if flags["relay"]:
        from .relay import rules, settings
        rule = dict(current["relay_rule"], mode="manual" if timing == "notify" else "auto",
                    threshold_percent=threshold, wait=WAIT[timing])
        proposed["relay_graceful"] = rules.validate(rule)
        mode = "tools" if values["include_tool_work"] else "text"
        launch = dict(current["relay_settings"], failover=failover,
                      continuation=mode if values["resume"] == "automatic" else "off")
        settings.store_settings(proposed, launch)
        if rule != current["relay_rule"] or policy != current["quota_policy"]:
            proposed.pop("relay_graceful_suppressed", None)
            pending = state.get("relay_graceful_pending")
            if isinstance(pending, dict) and pending.get("automatic"):
                proposed.pop("relay_graceful_pending")
                warnings.append("Applying this change cancels the queued automatic switch.")
        if not policy["configured"]:
            result.update(family=rule["family"], window=rule["window"])
    if policy["configured"]:
        result.update(pool_count=len(policy["pools"]), match=policy["match"])
    else:
        result.setdefault("family", "gemini")
        switch = manager._state_switch_policy(state)
        switch["family_thresholds"][result["family"]] = threshold
        proposed["switch_policy"] = switch
    if automatic and flags["relay"]:
        from .relay.doctor import inspect_relay
        if not flags["auto-refresh"]:
            features = state.get("features")
            proposed["features"] = dict(features) if isinstance(features, dict) else {}
            proposed["features"]["auto-refresh"] = True
        _check_accounts(paths, proposed, result.get("family"), threshold, blockers, warnings)
        if not inspect_relay(paths.root)["static_checks_passed"]:
            warnings.append("Some relay prerequisites are missing. Run agy-cli-manager relay doctor before starting a chat.")
    return result, proposed


def configure(paths, preset, *, apply=False, expected=None, **changes):
    """Preview locally, then recheck and commit all fields together on explicit apply."""
    state = _snapshot(paths)
    if not apply or not paths.state_file.exists():
        result, _ = _plan(paths, state, preset, changes)
        if not apply or result["blockers"]:
            return result
    lock = manager.manager_lock
    if sys.platform.startswith("linux") and manager._feature_flags(state)["relay"]:
        from .relay.coordination import admission
        lock = admission
    with lock(paths):
        state = manager.load_state(paths)
        result, proposed = _plan(paths, state, preset, changes)
        if expected is not None and expected != result:
            raise ValueError("Setup changed elsewhere. Review the updated choices before applying.")
        if not result["blockers"]:
            manager.save_state(paths, proposed)
            result["applied"] = True
    return result


def _review_rows(result):
    """Keep each setting and its notes together, independent of terminal width."""
    for issue in result["blockers"]:
        yield "Required", (issue,), "bad"
    for warning in result["warnings"]:
        yield "Warning", (warning,), "warn"

    values = result["settings"]
    mode = "Automatic" if result["switch_mode"] == "auto" else "Manual"
    yield "Manager switching", (f"{mode}, including outside the relay.",), "info"
    if result["quota_source"] == "pools":
        pools = result["current"]["quota_policy"]["pools"]
        # Pool labels may come from AGY. Keep the table free of control characters.
        names = ", ".join("".join(c if c.isprintable() else " " for c in name) for name in pools)
        scope = names
        if len(pools) > 1:
            scope = ("any of " if result["match"] == "any" else "all of ") + names
    else:
        scope = "Gemini" if result["family"] == "gemini" else "Claude/GPT"
        scope += {"either": " (either window)", "short": " (five hours)", "weekly": " (weekly)",
                  None: ""}[result.get("window")]
    rule = f"{values['threshold_percent']:g}% remaining or less in {scope}." if scope else "No pools selected."
    yield "Quota rule", (rule,), "info"
    if result["relay"]:
        yield "Relay at threshold", (
            TIMING[values["at_threshold"]],
            "This includes 0% if AGY still accepts prompts.",
        ), "info"
        switch = values["on_exhaustion"] == "switch"
        action = "Switch immediately." if switch else "Notify me."
        if switch and result["quota_source"] == "pools":
            action = "Switch immediately if the pool rule also matches."
        yield "Verified quota error", (action,), "info"
        if values["resume"] == "automatic":
            limit = ("Includes tool use. Review partial replies and approvals." if values["include_tool_work"]
                     else "Only before AGY replies, uses tools or asks permission.")
            notes = ("Automatic resume after a switch sends 'continue' once.", limit)
            if result["current"].get("relay_settings", {}).get("follow_up") == "immediate":
                notes = ("Immediate follow-ups require manual resume.",
                         "Queued follow-ups use automatic resume.", *notes)
        else:
            notes = ("Manual resume. You decide when to continue.",)
        yield "Interrupted chats", notes, "info"
        yield "Idle chats", ("Wait for your next message.",), "info"
        yield "When changes apply", (
            "Open chats use the new threshold after saving.",
            "Relaunch the relay for failover and resume changes.",
        ), "info"
    if result["current"]["auto_refresh"]:
        yield "Auto-refresh", ("On. Usage checks can contact Google.",), "info"
    elif not result["auto_refresh"]:
        yield "Auto-refresh", ("Off. Refresh usage manually to check the threshold.",), "info"


def review_lines(result, width):
    """Yield heading, wrapped text and style for both the dashboard and CLI."""
    rows = list(_review_rows(result))
    width = max(1, min(width, 110))
    label_width = max(len(label) for label, _, _ in rows)
    stacked = width < label_width + 3 + 32  # Leave at least 32 columns for explanations.
    indent = min(2, width - 1) if stacked else label_width + 3
    divider = "-" * width if stacked else "-" * label_width + "-+-" + "-" * (width - indent)
    for index, (label, notes, style) in enumerate(rows):
        if index:
            yield "", divider, "muted"
        if stacked:
            for part in textwrap.wrap(label, width):
                yield part, "", style
        for note in notes:
            for part in textwrap.wrap(note, width - indent, break_on_hyphens=False):
                prefix = " " * indent if stacked else f"{label:<{label_width}} | "
                yield prefix, part, style
                label = ""


def summary(result, width=80):
    return [prefix + text for prefix, text, _ in review_lines(result, width)]
