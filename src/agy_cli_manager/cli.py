from __future__ import annotations

import argparse
import curses
import json
import textwrap
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, SimpleQueue

from agy_cli_manager.manager import (
    add_account,
    apply_active,
    build_paths,
    clear_bad,
    capture_active_credential,
    default_root,
    ensure_active_account,
    ensure_layout,
    format_status,
    get_account_identity,
    get_account_quota_pools,
    refresh_account_quota_pools,
    get_quota_policy,
    update_quota_policy,
    get_account_proxy,
    get_credential_status,
    get_live_dir,
    pick_due_refresh_account,
    get_status_snapshot,
    import_current,
    list_account_proxies,
    list_models,
    login_account,
    load_state,
    mark_bad,
    remove_account,
    probe_profile_identity_via_usage,
    refresh_account_usage,
    refresh_due_account,
    refresh_account_identity,
    resolve_route,
    rotate_after_failure,
    clear_account_proxy,
    set_live_dir,
    set_account_proxy,
    set_enabled,
    set_credential_backend,
    set_switch_mode,
    switch_account,
    switch_next,
    update_switch_policy,
    update_account_runtime_metadata,
    verify_accounts,
)
from agy_cli_manager.watch import (
    clear_restart_required,
    format_watch_poll,
    poll_quota_logs,
    watch_quota_logs,
)

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agy-cli-manager")
    parser.add_argument("--root", type=Path, default=default_root(), help="Manager root directory")

    sub = parser.add_subparsers(dest="command")

    sub.add_parser("init", help="Create initial manager layout")
    sub.add_parser("dashboard", help="Open the full-screen dashboard")
    sub.add_parser("proxy-dashboard", help="Open the proxy dashboard")
    sub.add_parser("menu", help="Open the interactive menu")
    status = sub.add_parser("status", help="Show current manager status")
    status.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    verify = sub.add_parser("verify-accounts", help="Verify saved account auth/runtime usability")
    verify.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    switch_runtime = sub.add_parser("switch-runtime", help="Show current switch coordinator state")
    switch_runtime.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    switch_history = sub.add_parser("switch-history", help="Show recent switch audit events")
    switch_history.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    switch_history.add_argument("--limit", type=int, default=10, help="Maximum number of recent events to print")
    current = sub.add_parser("current", help="Show the current active account")
    current.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    list_cmd = sub.add_parser("list", help="List saved accounts")
    list_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    proxy_list = sub.add_parser("proxy-list", help="List per-account proxy metadata")
    proxy_list.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    proxy_show = sub.add_parser("proxy-show", help="Show proxy metadata for the active or named account")
    proxy_show.add_argument("name", nargs="?")
    proxy_show.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    proxy_set = sub.add_parser("proxy-set", help="Set proxy metadata for an account")
    proxy_set.add_argument("name")
    proxy_set.add_argument("url")
    proxy_set.add_argument("--label")
    proxy_set.add_argument("--disabled", action="store_true", help="Save proxy metadata but keep it disabled")
    proxy_set.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    proxy_clear = sub.add_parser("proxy-clear", help="Clear proxy metadata for an account")
    proxy_clear.add_argument("name")
    proxy_clear.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    sub.add_parser("apply-active", help="Re-apply the current active account to runtime and live_dir")
    credential_status = sub.add_parser("credential-status", help="Show the configured and effective credential backend")
    credential_status.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    credential_backend = sub.add_parser("credential-backend", help="Show or set the credential backend")
    credential_backend.add_argument("backend", nargs="?", choices=("auto", "file", "secret-service"))
    credential_backend.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    capture_credential = sub.add_parser("capture-active", help="Capture the live credential into the active saved profile")
    capture_credential.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    ensure_cmd = sub.add_parser("ensure-active", help="Evaluate switch policy and ensure there is a usable active account")
    ensure_cmd.add_argument("--force", action="store_true", help="Apply the policy even when switch mode is manual")
    ensure_cmd.add_argument("--family", choices=("gemini", "other"), help="Require usable quota for this model family")
    ensure_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    resolve_cmd = sub.add_parser("resolve-route", help="Resolve and apply an account/model-family fallback route")
    resolve_cmd.add_argument("--family", required=True, choices=("gemini", "other"), help="Preferred model family")
    resolve_cmd.add_argument("--fallback-strategy", choices=("same-family-first", "same-account-first", "strict-family"))
    resolve_cmd.add_argument("--force-switch", action="store_true", help="Apply an account switch even in manual mode")
    resolve_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    switch_mode = sub.add_parser("switch-mode", help="Show or set account switching mode")
    switch_mode.add_argument("mode", nargs="?", choices=("auto", "manual"))
    switch_mode.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    switch_policy = sub.add_parser("switch-policy", help="Show or update account switching policy")
    switch_policy.add_argument("--short-threshold", type=float, dest="short_threshold")
    switch_policy.add_argument("--gemini-threshold", type=float, dest="gemini_threshold")
    switch_policy.add_argument("--other-threshold", type=float, dest="other_threshold")
    switch_policy.add_argument("--refresh-failure-threshold", type=int, dest="refresh_failure_threshold")
    switch_policy.add_argument("--candidate-strategy", choices=("balanced", "highest-short", "round-robin"))
    switch_policy.add_argument("--family-fallback-strategy", choices=("same-family-first", "same-account-first", "strict-family"))
    switch_policy.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    refresh_usage = sub.add_parser("refresh-usage", help="Fetch real Cloud Code quota and persist cached usage metadata")
    refresh_usage.add_argument("name", nargs="?")
    refresh_usage.add_argument("--agy-binary")
    refresh_usage.add_argument("--warmup-timeout-seconds", type=int, default=45)
    refresh_usage.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    pools = sub.add_parser("quota-pools", help="Show cached quota pools; optionally refresh using agy /usage")
    pools.add_argument("name", nargs="?")
    pools.add_argument("--refresh", action="store_true", help="Explicitly query agy without a PTY")
    pools.add_argument("--agy-binary")
    pools.add_argument("--timeout-seconds", type=int, default=30)
    pools.add_argument("--json", action="store_true")
    quota_policy = sub.add_parser("quota-policy", help="Configure cached pool quota failover")
    quota_policy.add_argument("--enabled", choices=("on", "off"))
    quota_policy.add_argument("--pool", action="append", help="Exact pool name; repeat for multiple pools")
    quota_policy.add_argument("--match", choices=("any", "all"))
    quota_policy.add_argument("--threshold", type=float)
    quota_policy.add_argument("--max-age-seconds", type=int)
    quota_policy.add_argument("--json", action="store_true")
    refresh_due = sub.add_parser("refresh-due", help="Refresh the first due eligible account and persist cached usage metadata")
    refresh_due.add_argument("--agy-binary")
    refresh_due.add_argument("--warmup-timeout-seconds", type=int, default=45)
    refresh_due.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    models = sub.add_parser("models", help="List available models for the active or named account")
    models.add_argument("name", nargs="?")
    models.add_argument("--agy-binary")
    models.add_argument("--timeout-seconds", type=int, default=30)
    models.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    whoami = sub.add_parser("whoami", help="Show the detected account identity for the active or named profile")
    whoami.add_argument("name", nargs="?")
    whoami.add_argument("--refresh", action="store_true", help="Refresh cached identity from profile files")
    whoami.add_argument("--probe-usage", action="store_true", help="Run `agy -p /usage` against the selected profile")
    whoami.add_argument("--agy-binary")
    whoami.add_argument("--timeout-seconds", type=int, default=30)

    add = sub.add_parser("add", help="Add an account profile from a source directory")
    add.add_argument("name")
    add.add_argument("source_dir", type=Path)

    import_cmd = sub.add_parser("import-current", help="Import the current live_dir or a provided source dir as an account")
    import_cmd.add_argument("name")
    import_cmd.add_argument("source_dir", type=Path, nargs="?")

    login = sub.add_parser("login", help="Run isolated agy login and save the resulting profile")
    login.add_argument("name", nargs="?")
    login.add_argument("--agy-binary")
    login.add_argument("--timeout-seconds", type=int, default=600)

    switch = sub.add_parser("switch", help="Switch to a named account")
    switch.add_argument("name")
    activate = sub.add_parser("activate", help="Alias for switch")
    activate.add_argument("name")

    sub.add_parser("switch-next", help="Switch to the next enabled standby account")
    rotate_cmd = sub.add_parser("rotate", help="Alias for switch-next")
    rotate_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    disable = sub.add_parser("disable", help="Disable an account")
    disable.add_argument("name")
    remove = sub.add_parser("remove", help="Remove a standby account, retaining a private recovery copy")
    remove.add_argument("name")
    remove.add_argument("--yes", action="store_true", help="Confirm removal without prompting")
    remove.add_argument("--json", action="store_true")

    enable = sub.add_parser("enable", help="Enable an account")
    enable.add_argument("name")

    mark = sub.add_parser("mark-bad", help="Mark an account bad and optionally put it in cooldown")
    mark.add_argument("name")
    mark.add_argument("--reason", default="manual")
    mark.add_argument("--cooldown-minutes", type=int, default=60)

    clear = sub.add_parser("clear-bad", help="Clear cooldown/error state for an account")
    clear.add_argument("name")

    live = sub.add_parser("set-live-dir", help="Set or clear a real live CLI home directory")
    live.add_argument("path", nargs="?")

    rotate = sub.add_parser("rotate-after-failure", help="Mark the active account bad and switch to the next standby account")
    rotate.add_argument("--reason", default="manual")
    rotate.add_argument("--trigger", default="cli")
    rotate.add_argument("--request-id")
    rotate.add_argument("--cooldown-minutes", type=int, default=60)
    rotate.add_argument("--live-dir")
    rotate.add_argument("--force-switch", action="store_true", help="Switch even if the manager is in manual mode")
    rotate.add_argument("--family", choices=("gemini", "other"), help="Require the replacement account to have quota for this family")
    rotate.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    watch = sub.add_parser("watch", help="Watch Antigravity CLI logs and fail over on quota errors")
    watch.add_argument("--once", action="store_true", help="Scan newly appended log bytes once and exit")
    watch.add_argument("--from-start", action="store_true", help="Read existing log bytes from offset 0 instead of skipping history")
    watch.add_argument("--poll-seconds", type=float, default=1.0, help="Follow poll interval in seconds")
    watch.add_argument("--no-rotate", action="store_true", help="Detect quota errors without calling rotate-after-failure")
    watch.add_argument("--force-switch", action="store_true", help="Switch even if the manager is in manual mode")
    watch.add_argument("--cooldown-minutes", type=int, default=60)
    watch.add_argument("--on-rotate", help="Shell command to run after a successful switch")
    watch.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    ack_restart = sub.add_parser(
        "ack-restart",
        help="Acknowledge that agy was restarted after a log-watch account switch",
    )
    ack_restart.add_argument("--json", action="store_true", help="Print machine-readable JSON")

    update_meta = sub.add_parser("update-meta", help="Update cached runtime metadata for an account")
    update_meta.add_argument("name")
    update_meta.add_argument("--usage-status")
    update_meta.add_argument("--usage-value")
    update_meta.add_argument("--reset-at")
    update_meta.add_argument("--short-usage-status")
    update_meta.add_argument("--short-usage-value")
    update_meta.add_argument("--short-reset-at")
    update_meta.add_argument("--weekly-usage-status")
    update_meta.add_argument("--weekly-usage-value")
    update_meta.add_argument("--weekly-reset-at")
    update_meta.add_argument("--health-status")
    update_meta.add_argument("--last-live-check-at")
    update_meta.add_argument("--last-live-check-error")
    update_meta.add_argument("--next-live-check-at")
    update_meta.add_argument("--refresh-policy-seconds", type=int)
    update_meta.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    return parser


def prompt_nonempty(label: str) -> str:
    while True:
        value = input(f"{label}: ").strip()
        if value:
            return value
        print("Value cannot be empty.")


def prompt_optional_path(label: str) -> Path | None:
    value = input(f"{label} (leave empty to skip): ").strip()
    if not value:
        return None
    return Path(value).expanduser()


def prompt_optional_text(label: str) -> str | None:
    value = input(f"{label}: ").strip()
    return value or None


def run_login_with_prompt(
    paths,
    name: str,
    agy_binary: str | None,
    timeout_seconds: int,
) -> str | None:
    try:
        return login_account(paths, name, agy_binary, timeout_seconds)
    except ValueError as exc:
        message = str(exc)
        if "agy binary not found" not in message or not sys.stdin.isatty():
            raise
        print(f"error: {message}")
        retry_binary = prompt_optional_text("agy binary path")
        if not retry_binary:
            raise ValueError("agy binary path is required.")
        return login_account(paths, name, retry_binary, timeout_seconds)


def run_menu(paths, parser: argparse.ArgumentParser) -> int:
    ensure_layout(paths)
    while True:
        print("\nagy-cli-manager")
        print("1. Status")
        print("2. Login account")
        print("3. Import current/live profile")
        print("4. Switch account")
        print("5. Switch next")
        print("6. Set live dir")
        print("7. Disable account")
        print("8. Enable account")
        print("9. Mark account bad")
        print("10. Clear account bad state")
        print("11. Show account identity")
        print("12. Set switch mode")
        print("13. Ensure active")
        print("14. Set switch policy")
        print("15. Show account proxy")
        print("16. Set account proxy")
        print("17. Clear account proxy")
        print("0. Exit")

        choice = input("Select: ").strip()
        try:
            if choice == "1":
                print(format_status(paths))
            elif choice == "2":
                name = prompt_nonempty("Account name")
                agy_binary = input("agy binary [auto]: ").strip() or None
                timeout_raw = input("timeout seconds [600]: ").strip() or "600"
                stored_name = run_login_with_prompt(paths, name, agy_binary, int(timeout_raw))
                print(f"{'logged-in' if stored_name else 'cancelled'}: {stored_name or name}")
            elif choice == "3":
                name = prompt_nonempty("Account name")
                source_dir = prompt_optional_path("Source dir")
                import_current(paths, name, source_dir)
                print(f"imported-current: {name}")
            elif choice == "4":
                name = prompt_nonempty("Account name")
                previous = switch_account(paths, name)
                print(f"switched: {previous + ' -> ' if previous else ''}{name}")
            elif choice == "5":
                print(f"switched-next: {switch_next(paths)}")
            elif choice == "6":
                live_dir = prompt_optional_path("Live dir")
                set_live_dir(paths, live_dir)
                print(f"live-dir: {live_dir if live_dir else 'cleared'}")
            elif choice == "7":
                name = prompt_nonempty("Account name")
                set_enabled(paths, name, False)
                print(f"disabled: {name}")
            elif choice == "8":
                name = prompt_nonempty("Account name")
                set_enabled(paths, name, True)
                print(f"enabled: {name}")
            elif choice == "9":
                name = prompt_nonempty("Account name")
                reason = input("Reason [manual]: ").strip() or "manual"
                cooldown_raw = input("Cooldown minutes [60]: ").strip() or "60"
                mark_bad(paths, name, reason, int(cooldown_raw))
                print(f"marked-bad: {name}")
            elif choice == "10":
                name = prompt_nonempty("Account name")
                clear_bad(paths, name)
                print(f"cleared-bad: {name}")
            elif choice == "11":
                name_raw = input("Account name (leave empty for active): ").strip()
                name = name_raw or None
                resolved_name, identity = (
                    (name, refresh_account_identity(paths, name))
                    if name
                    else get_account_identity(paths)
                )
                print(f"account: {resolved_name}")
                print(f"account_name: {identity.get('account_name') or '-'}")
                print(f"source: {identity.get('source') or '-'}")
            elif choice == "12":
                mode = prompt_nonempty("Switch mode [auto/manual]").strip().lower()
                current_mode = set_switch_mode(paths, mode)
                print(f"switch-mode: {current_mode}")
            elif choice == "13":
                result = ensure_active_account(paths)
                print(
                    json.dumps(
                        {
                            "triggered": result.triggered,
                            "switch_mode": result.switch_mode,
                            "previous_active": result.previous_active,
                            "active": result.active,
                            "switched_to": result.switched_to,
                            "reason": result.reason,
                            "cooldown_minutes": result.cooldown_minutes,
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
            elif choice == "14":
                short_raw = input("Short threshold percent [skip]: ").strip()
                failure_raw = input("Refresh failure threshold [skip]: ").strip()
                strategy_raw = input("Candidate strategy [balanced/highest-short/round-robin, skip]: ").strip()
                policy = update_switch_policy(
                    paths,
                    short_usage_threshold_percent=float(short_raw) if short_raw else None,
                    refresh_failure_threshold=int(failure_raw) if failure_raw else None,
                    candidate_strategy=strategy_raw or None,
                )
                print(json.dumps(policy, indent=2, sort_keys=True))
            elif choice == "15":
                name_raw = input("Account name (leave empty for active): ").strip()
                resolved_name, proxy = get_account_proxy(paths, name_raw or None)
                print(f"account: {resolved_name}")
                print(f"proxy_enabled: {proxy.get('enabled', False)}")
                print(f"proxy_label: {proxy.get('label') or '-'}")
                print(f"proxy_url: {proxy.get('url') or '-'}")
            elif choice == "16":
                name = prompt_nonempty("Account name")
                url = prompt_nonempty("Proxy URL")
                label = prompt_optional_text("Proxy label")
                enabled_raw = input("Enable now? [Y/n]: ").strip().lower()
                payload = set_account_proxy(paths, name, url=url, label=label, enabled=enabled_raw not in {"n", "no"})
                print(json.dumps(payload, indent=2, sort_keys=True))
            elif choice == "17":
                name = prompt_nonempty("Account name")
                clear_account_proxy(paths, name)
                print(f"proxy-cleared: {name}")
            elif choice == "0":
                return 0
            else:
                print("Unknown selection.")
        except ValueError as e:
            print(f"error: {e}")
        except KeyboardInterrupt:
            print("\nCancelled.")
    return 0


def _safe_addstr(stdscr, y: int, x: int, text: str, attr: int = 0) -> None:
    height, width = stdscr.getmaxyx()
    if y < 0 or y >= height or x >= width:
        return
    clipped = text[: max(0, width - x - 1)]
    if not clipped:
        return
    try:
        stdscr.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def _draw_hline(stdscr, y: int, ch: str = "-") -> None:
    height, width = stdscr.getmaxyx()
    if y < 0 or y >= height:
        return
    _safe_addstr(stdscr, y, 0, ch * max(0, width - 1))


def _draw_wrapped_lines(stdscr, start_y: int, text: str, attr: int = 0) -> int:
    height, width = stdscr.getmaxyx()
    wrap_width = max(20, width - 1)
    lines = textwrap.wrap(text, width=wrap_width, break_long_words=False, break_on_hyphens=False) or [""]
    used = 0
    for idx, line in enumerate(lines):
        y = start_y + idx
        if y >= height:
            break
        _safe_addstr(stdscr, y, 0, line, attr)
        used += 1
    return used


COLOR_HEADER = 1
COLOR_ACTIONS = 2
COLOR_SECTION = 3
COLOR_GOOD = 4
COLOR_WARN = 5
COLOR_BAD = 6
COLOR_ACTIVE = 7
COLOR_MUTED = 8
COLOR_INFO = 9
COLOR_SELECTED = 10
COLOR_LABEL = 11


def _init_dashboard_colors() -> None:
    if not curses.has_colors():
        return
    curses.start_color()
    try:
        curses.use_default_colors()
    except curses.error:
        pass
    if getattr(curses, "COLORS", 0) >= 16:
        palette = {
            COLOR_HEADER: 15,
            COLOR_ACTIONS: 14,
            COLOR_SECTION: 13,
            COLOR_GOOD: 10,
            COLOR_WARN: 11,
            COLOR_BAD: 9,
            COLOR_ACTIVE: 14,
            COLOR_MUTED: 15,
            COLOR_INFO: 14,
            COLOR_SELECTED: 15,
            COLOR_LABEL: 13,
        }
        for pair_id, color_id in palette.items():
            curses.init_pair(pair_id, color_id, -1)
        return
    curses.init_pair(COLOR_HEADER, curses.COLOR_CYAN, -1)
    curses.init_pair(COLOR_ACTIONS, curses.COLOR_BLUE, -1)
    curses.init_pair(COLOR_SECTION, curses.COLOR_MAGENTA, -1)
    curses.init_pair(COLOR_GOOD, curses.COLOR_GREEN, -1)
    curses.init_pair(COLOR_WARN, curses.COLOR_YELLOW, -1)
    curses.init_pair(COLOR_BAD, curses.COLOR_RED, -1)
    curses.init_pair(COLOR_ACTIVE, curses.COLOR_CYAN, -1)
    curses.init_pair(COLOR_MUTED, curses.COLOR_WHITE, -1)
    curses.init_pair(COLOR_INFO, curses.COLOR_BLUE, -1)
    curses.init_pair(COLOR_SELECTED, curses.COLOR_YELLOW, -1)
    curses.init_pair(COLOR_LABEL, curses.COLOR_MAGENTA, -1)


def _color_attr(pair_id: int, extra: int = 0) -> int:
    if curses.has_colors():
        return curses.color_pair(pair_id) | extra
    return extra


def _severity_from_remaining_percent(value: float | None) -> str:
    if value is None:
        return "muted"
    if value <= 10:
        return "bad"
    if value <= 35:
        return "warn"
    return "good"


def _severity_attr(severity: str, selected: bool = False, bold: bool = False) -> int:
    extra = 0
    if bold:
        extra |= curses.A_BOLD
    if selected:
        extra |= curses.A_BOLD
    if severity == "good":
        return _color_attr(COLOR_GOOD, extra)
    if severity == "warn":
        return _color_attr(COLOR_WARN, extra)
    if severity == "bad":
        return _color_attr(COLOR_BAD, extra)
    if severity == "active":
        return _color_attr(COLOR_ACTIVE, extra)
    if severity == "info":
        return _color_attr(COLOR_INFO, extra)
    if severity == "selected":
        return _color_attr(COLOR_SELECTED, extra | curses.A_BOLD)
    if severity == "label":
        return _color_attr(COLOR_LABEL, extra | curses.A_BOLD)
    return _color_attr(COLOR_MUTED, extra)


def _selected_marker_attr(selected: bool) -> int:
    return _severity_attr("selected" if selected else "muted", False, bold=selected)


def _selected_name_attr(state: str, selected: bool) -> int:
    normalized = (state or "").lower()
    if normalized == "active":
        return _severity_attr("active", selected, bold=True)
    if selected:
        return _severity_attr("selected", False, bold=True)
    return _severity_attr("muted", False)


def _state_attr(state: str, selected: bool = False) -> int:
    normalized = (state or "").lower()
    if normalized == "active":
        return _severity_attr("active", selected, bold=True)
    if normalized in {"healthy", "ok"}:
        return _severity_attr("good", selected)
    if normalized in {"ready"}:
        return _severity_attr("good", selected, bold=True)
    if normalized in {"cooldown", "disabled", "auth_expired"}:
        return _severity_attr("warn", selected)
    if normalized in {"bad", "error", "failed", "stale", "refresh_failed", "auth_missing"}:
        return _severity_attr("bad", selected)
    return _severity_attr("muted", selected)


def _usage_window_values(meta: dict) -> tuple[float | None, float | None]:
    windows = meta.get("usage_windows") if isinstance(meta.get("usage_windows"), dict) else {}
    short = windows.get("short") if isinstance(windows.get("short"), dict) else {}
    weekly = windows.get("weekly") if isinstance(windows.get("weekly"), dict) else {}
    short_value = short.get("value") if isinstance(short.get("value"), (int, float)) else None
    weekly_value = weekly.get("value") if isinstance(weekly.get("value"), (int, float)) else None
    return short_value, weekly_value


def _usage_attr(meta: dict, selected: bool = False) -> int:
    values = [value for value in _usage_window_values(meta) if value is not None]
    remaining = min(values) if values else None
    return _severity_attr(_severity_from_remaining_percent(remaining), selected, bold=True)


def _family_usage_attr(meta: dict, family: str, selected: bool = False) -> int:
    windows = _family_usage_windows(meta, family)
    values = []
    for name in ("short", "weekly"):
        window = windows.get(name) if isinstance(windows.get(name), dict) else {}
        value = window.get("value")
        if isinstance(value, (int, float)):
            values.append(float(value))
    remaining = min(values) if values else None
    return _severity_attr(_severity_from_remaining_percent(remaining), selected, bold=True)


def _reset_attr(meta: dict, now: datetime, selected: bool = False) -> int:
    windows = meta.get("usage_windows") if isinstance(meta.get("usage_windows"), dict) else {}
    reset_times = []
    for key in ("short", "weekly"):
        window = windows.get(key) if isinstance(windows.get(key), dict) else {}
        reset_at = _parse_iso_timestamp(window.get("reset_at"))
        if reset_at is not None:
            reset_times.append(reset_at)
    if not reset_times:
        return _severity_attr("muted", selected)
    soonest = min(reset_times)
    minutes = int((soonest - now).total_seconds() // 60)
    if minutes <= 0:
        return _severity_attr("bad", selected, bold=True)
    if minutes < 60:
        return _severity_attr("warn", selected)
    return _severity_attr("good", selected)


def _next_refresh_attr(meta: dict, now: datetime, selected: bool = False) -> int:
    next_check = _parse_iso_timestamp(meta.get("next_live_check_at"))
    if not next_check:
        return _severity_attr("muted", selected)
    if next_check <= now:
        return _severity_attr("bad", selected, bold=True)
    if (next_check - now).total_seconds() < 300:
        return _severity_attr("warn", selected)
    return _severity_attr("good", selected)


def _message_attr(message: str) -> int:
    lowered = message.lower()
    if "failed" in lowered or lowered.startswith("error:"):
        return _severity_attr("bad", bold=True)
    if "due" in lowered or "refresh" in lowered or "rotated" in lowered:
        return _severity_attr("warn", bold=True)
    return _severity_attr("good", bold=True)


def _problem_badge(problem_status: str | None) -> str:
    mapping = {
        "ok": "OK",
        "stale": "STALE",
        "refresh_failed": "FAIL",
        "cooldown": "COOL",
        "disabled": "OFF",
        "missing_auth": "MISS",
        "logged_out": "OUT",
    }
    return mapping.get((problem_status or "").lower(), "?")


def _problem_attr(problem_status: str | None, selected: bool = False) -> int:
    normalized = (problem_status or "").lower()
    if normalized in {"ok"}:
        return _severity_attr("good", selected, bold=True)
    if normalized in {"stale", "cooldown", "disabled"}:
        return _severity_attr("warn", selected, bold=True)
    if normalized in {"refresh_failed", "missing_auth", "logged_out"}:
        return _severity_attr("bad", selected, bold=True)
    return _severity_attr("muted", selected)


def _problem_summary_attr(problem_counts: dict[str, int]) -> int:
    if any(problem_counts.get(key, 0) > 0 for key in ("logged_out", "missing_auth", "refresh_failed")):
        return _severity_attr("bad", bold=True)
    if any(problem_counts.get(key, 0) > 0 for key in ("stale", "cooldown", "disabled")):
        return _severity_attr("warn", bold=True)
    return _severity_attr("good", bold=True)


def _summarize_problem_counts(verification_accounts: dict[str, dict]) -> tuple[str, dict[str, int]]:
    problem_counts: dict[str, int] = {}
    for data in verification_accounts.values():
        if not isinstance(data, dict):
            continue
        status = str(data.get("problem_status") or "ok")
        if status == "ok":
            continue
        problem_counts[status] = problem_counts.get(status, 0) + 1
    if not problem_counts:
        return "Issues: none", {}
    ordered = [
        "logged_out",
        "missing_auth",
        "refresh_failed",
        "stale",
        "cooldown",
        "disabled",
    ]
    parts = [f"{problem_counts[key]} {key}" for key in ordered if key in problem_counts]
    return f"Issues: {', '.join(parts)}", problem_counts


def _draw_segments(stdscr, y: int, segments: list[tuple[str, int]]) -> None:
    x = 0
    height, width = stdscr.getmaxyx()
    if y < 0 or y >= height:
        return
    for text, attr in segments:
        if x >= width - 1:
            break
        clipped = text[: max(0, width - x - 1)]
        if clipped:
            _safe_addstr(stdscr, y, x, clipped, attr)
        x += len(clipped)


def _draw_detail_line(stdscr, y: int, label: str, value: str, value_attr: int = 0) -> None:
    _draw_segments(
        stdscr,
        y,
        [
            (f"{label}: ", _severity_attr("label")),
            (value, value_attr),
        ],
    )


def _draw_detail_line_at(stdscr, y: int, x: int, label: str, value: str, value_attr: int = 0) -> None:
    segments = [
        (f"{label}: ", _severity_attr("label")),
        (value, value_attr),
    ]
    offset = x
    height, width = stdscr.getmaxyx()
    if y < 0 or y >= height or x >= width:
        return
    for text, attr in segments:
        if offset >= width - 1:
            break
        clipped = text[: max(0, width - offset - 1)]
        if clipped:
            _safe_addstr(stdscr, y, offset, clipped, attr)
        offset += len(clipped)


def _clip_text(value: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(value) <= width:
        return value
    if width <= 3:
        return value[:width]
    return f"{value[: width - 3]}..."


def _fit_cell(value: str, width: int, align: str = "left") -> str:
    clipped = _clip_text(str(value), width)
    if align == "right":
        return clipped.rjust(width)
    if align == "center":
        return clipped.center(width)
    return clipped.ljust(width)


def _draw_labeled_value_cell(
    stdscr,
    y: int,
    x: int,
    cell_width: int,
    label: str,
    value: str,
    value_attr: int = 0,
    label_width: int | None = None,
) -> None:
    if cell_width <= 0:
        return
    actual_label_width = max(0, min(label_width if label_width is not None else len(label), cell_width - 2))
    label_text = _fit_cell(label, actual_label_width)
    separator = ": " if cell_width > actual_label_width + 1 else ":"
    value_width = max(0, cell_width - len(label_text) - len(separator))
    value_text = _clip_text(value, value_width)
    _draw_segments(
        stdscr,
        y,
        [
            (" " * x, 0) if x > 0 else ("", 0),
            (label_text, _severity_attr("label")),
            (separator, _severity_attr("label")),
            (value_text, value_attr),
        ],
    )


def _draw_legend(stdscr, y: int) -> int:
    height, _width = stdscr.getmaxyx()
    if y >= height:
        return 0
    _draw_segments(
        stdscr,
        y,
        [
            ("Legend ", _severity_attr("label")),
            ("> selected", _severity_attr("selected", bold=True)),
            ("  ", 0),
            ("* active", _severity_attr("active", bold=True)),
            ("  ", 0),
            ("green ready", _severity_attr("good")),
            ("  ", 0),
            ("yellow expiring", _severity_attr("warn")),
            ("  ", 0),
            ("red failed", _severity_attr("bad")),
        ],
    )
    return 1


def _draw_action_bar(stdscr, y: int) -> int:
    actions = [
        ("N", "Login"),
        ("I", "Import"),
        ("P", "Proxies"),
        ("Enter/A", "Activate"),
        ("R", "Rotate"),
        ("E", "Enable/Disable"),
        ("D", "Remove"),
        ("C", "ClearBad"),
        ("M", "MarkBad"),
        ("W", "Mode"),
        ("Y", "AckRestart"),
        ("S", "Sort"),
        ("U", "Live Usage Refresh"),
        ("V", "Quota Pools"),
        ("B", "Quota On/Off"),
        ("F", "Quota Settings"),
        ("T", "UI Refresh"),
        ("Q", "Quit"),
    ]
    height, width = stdscr.getmaxyx()
    if y >= height:
        return 0
    x = 0
    row = 0
    prefix = "Actions: "
    _safe_addstr(stdscr, y, x, prefix, _color_attr(COLOR_ACTIONS, curses.A_BOLD))
    x += len(prefix)
    for key, label in actions:
        parts = [
            ("[", _color_attr(COLOR_MUTED)),
            (key, _severity_attr("selected", bold=True)),
            ("]", _color_attr(COLOR_MUTED)),
            (" ", _color_attr(COLOR_MUTED)),
            (label, _color_attr(COLOR_ACTIONS, curses.A_BOLD)),
            ("  ", _color_attr(COLOR_MUTED)),
        ]
        needed = sum(len(text) for text, _attr in parts)
        if x + needed >= max(0, width - 1):
            row += 1
            if y + row >= height:
                break
            x = 0
        for text, attr in parts:
            clipped = text[: max(0, width - x - 1)]
            if clipped:
                _safe_addstr(stdscr, y + row, x, clipped, attr)
            x += len(clipped)
    return row + 1


def _detail_value_attr(selected_meta: dict, label: str, now_dt: datetime) -> int:
    if label in {"Other 5h", "Other Week"}:
        return _family_usage_attr(selected_meta, "other")
    if label in {"Short Window", "Weekly Window", "Gemini 5h", "Gemini Week"}:
        return _usage_attr(selected_meta)
    if label == "Health":
        return _state_attr(selected_meta.get("health_status", "unknown"))
    if label == "Next Refresh":
        return _next_refresh_attr(selected_meta, now_dt)
    if label in {"Last Live Error", "Last Error"}:
        value = selected_meta.get("last_live_check_error") if label == "Last Live Error" else _format_last_error(selected_meta)
        return _severity_attr("bad" if value and value != "-" else "muted")
    if label == "State":
        return _state_attr(selected_meta.get("status", "standby"))
    if label == "Failures":
        return _severity_attr("bad" if int(selected_meta.get("fail_count", 0) or 0) > 0 else "muted")
    if label == "Cooldown Until":
        return _severity_attr("warn" if selected_meta.get("cooldown_until") else "muted")
    if label == "Identity":
        return _severity_attr("info")
    return _severity_attr("muted")


def _draw_detail_block(
    stdscr,
    start_y: int,
    title: str,
    rows: list[tuple[str, str, int]],
    start_x: int = 0,
    block_width: int | None = None,
) -> int:
    _safe_addstr(stdscr, start_y, start_x, title, _color_attr(COLOR_SECTION, curses.A_BOLD))
    label_width = max((len(label) for label, _value, _attr in rows), default=0)
    effective_width = block_width if block_width is not None else max(20, stdscr.getmaxyx()[1] - start_x - 1)
    for idx, (label, value, value_attr) in enumerate(rows):
        _draw_labeled_value_cell(
            stdscr,
            start_y + 1 + idx,
            start_x,
            effective_width,
            label,
            value,
            value_attr,
            label_width=label_width,
        )
    return 1 + len(rows)


def _overview_layout(height: int, width: int, header_y: int, count: int, page: int = 0) -> dict:
    columns = 2 if width >= 110 else 1
    # Reserve half the remaining body for the account list.
    available = max(0, height - header_y - 6)
    detail_rows = min((count + columns - 1) // columns, available // 2)
    list_rows = max(0, height - header_y - detail_rows - 6)
    capacity = detail_rows * columns
    pages = max(1, (count + capacity - 1) // capacity) if capacity else 1
    page = max(0, min(page, pages - 1))
    return {"columns": columns, "rows": detail_rows, "capacity": capacity,
            "page": page, "pages": pages, "start": page * capacity,
            "top": height - 3 - detail_rows, "list_rows": list_rows}


def _account_table_layout(width: int) -> list[dict[str, str | int]]:
    if width >= 116:
        return [
            {"key": "marker", "title": "Sel", "width": 4, "align": "right"},
            {"key": "name", "title": "Name", "width": 30},
            {"key": "state", "title": "State", "width": 11},
            {"key": "issue", "title": "Issue", "width": 7},
            {"key": "usage", "title": "Usage", "width": 12},
            {"key": "reset", "title": "Reset In", "width": 12},
            {"key": "next", "title": "Next Ref", "width": 9},
            {"key": "fail", "title": "Fail", "width": 5, "align": "right"},
            {"key": "error", "title": "Last Error", "width": 18},
        ]
    if width >= 96:
        return [
            {"key": "marker", "title": "Sel", "width": 4, "align": "right"},
            {"key": "name", "title": "Name", "width": 24},
            {"key": "state", "title": "State", "width": 10},
            {"key": "issue", "title": "Issue", "width": 7},
            {"key": "usage", "title": "Usage", "width": 11},
            {"key": "reset", "title": "Reset In", "width": 10},
            {"key": "next", "title": "Next", "width": 8},
            {"key": "fail", "title": "Fail", "width": 4, "align": "right"},
        ]
    return [
        {"key": "marker", "title": "Sel", "width": 4, "align": "right"},
        {"key": "name", "title": "Name", "width": 22},
        {"key": "state", "title": "State", "width": 8},
        {"key": "issue", "title": "Issue", "width": 6},
        {"key": "usage", "title": "Usage", "width": 9},
        {"key": "reset", "title": "Reset", "width": 8},
        {"key": "next", "title": "Next", "width": 7},
    ]


def _draw_account_table_header(stdscr, y: int, layout: list[dict[str, str | int]]) -> None:
    segments: list[tuple[str, int]] = []
    for idx, col in enumerate(layout):
        if idx:
            segments.append(("  ", 0))
        segments.append(
            (
                _fit_cell(str(col["title"]), int(col["width"]), str(col.get("align") or "left")),
                _color_attr(COLOR_SECTION, curses.A_BOLD | curses.A_UNDERLINE),
            )
        )
    _draw_segments(stdscr, y, segments)


def _draw_account_row(
    stdscr,
    y: int,
    meta: dict,
    name: str,
    selected: bool,
    layout: list[dict[str, str | int]],
    problem_status: str | None,
    now_dt: datetime,
) -> None:
    state = meta.get("status", "standby")
    marker = ">" if selected else ("*" if state == "active" else ".")
    values = {
        "marker": marker,
        "name": name,
        "state": state,
        "issue": _problem_badge(problem_status),
        "usage": _format_usage(meta),
        "reset": _format_countdown(meta, now_dt),
        "next": _format_next_refresh(meta, now_dt),
        "fail": str(int(meta.get("fail_count", 0) or 0)),
        "error": _format_last_error(meta),
    }
    fail_count = int(meta.get("fail_count", 0) or 0)
    segments: list[tuple[str, int]] = []
    for idx, col in enumerate(layout):
        if idx:
            segments.append(("  ", 0))
        key = str(col["key"])
        width = int(col["width"])
        align = str(col.get("align") or "left")
        attr = _severity_attr("muted", selected)
        if key == "marker":
            attr = _selected_marker_attr(selected)
        elif key == "name":
            attr = _selected_name_attr(state, selected)
        elif key == "state":
            attr = _state_attr(state, selected)
        elif key == "issue":
            attr = _problem_attr(problem_status, selected)
        elif key == "usage":
            attr = _usage_attr(meta, selected)
        elif key == "reset":
            attr = _reset_attr(meta, now_dt, selected)
        elif key == "next":
            attr = _next_refresh_attr(meta, now_dt, selected)
        elif key == "fail":
            attr = _severity_attr("bad" if fail_count > 0 else "muted", selected)
        elif key == "error":
            attr = _severity_attr("bad" if values["error"] != "-" else "muted", selected)
        segments.append((_fit_cell(str(values.get(key, "-")), width, align), attr))
    _draw_segments(stdscr, y, segments)


def _format_proxy_brief(proxy: dict | None) -> str:
    if not isinstance(proxy, dict):
        return "-"
    if not proxy.get("url"):
        return "-"
    label = proxy.get("label")
    state = "on" if proxy.get("enabled") else "off"
    return f"{label or proxy.get('url')} ({state})"


def _proxy_state_attr(proxy: dict | None, selected: bool = False) -> int:
    if not isinstance(proxy, dict) or not proxy.get("url"):
        return _severity_attr("muted", selected)
    if proxy.get("enabled"):
        return _severity_attr("good", selected, bold=True)
    return _severity_attr("warn", selected, bold=True)


def _refresh_dashboard_snapshot(paths):
    return get_status_snapshot(paths)


def _start_usage_refresh_worker(paths, name: str, result_queue: SimpleQueue) -> threading.Thread:
    def _worker() -> None:
        try:
            result = refresh_account_usage(paths, name)
            result_queue.put(
                {
                    "account": name,
                    "ok": True,
                    "short_usage_value": result.short_usage_value,
                    "weekly_usage_value": result.weekly_usage_value,
                    "usage_families": result.usage_families,
                }
            )
        except Exception as exc:
            result_queue.put(
                {
                    "account": name,
                    "ok": False,
                    "error": str(exc),
                }
            )

    thread = threading.Thread(target=_worker, name=f"agy-usage-refresh-{name}", daemon=True)
    thread.start()
    return thread


def _format_identity(meta: dict) -> str:
    identity = meta.get("identity")
    if isinstance(identity, dict):
        return identity.get("account_name") or "-"
    return "-"


def _format_last_error(meta: dict) -> str:
    value = meta.get("last_error")
    if not value:
        return "-"
    return str(value)


def _parse_iso_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _format_usage(meta: dict) -> str:
    windows = meta.get("usage_windows") if isinstance(meta.get("usage_windows"), dict) else {}
    short = windows.get("short") if isinstance(windows.get("short"), dict) else {}
    weekly = windows.get("weekly") if isinstance(windows.get("weekly"), dict) else {}
    return f"{_format_usage_value(short)}/{_format_usage_value(weekly)}"


def _format_countdown(meta: dict, now: datetime) -> str:
    windows = meta.get("usage_windows") if isinstance(meta.get("usage_windows"), dict) else {}
    short = windows.get("short") if isinstance(windows.get("short"), dict) else {}
    weekly = windows.get("weekly") if isinstance(windows.get("weekly"), dict) else {}
    return f"{_format_reset_value(short, now)}/{_format_reset_value(weekly, now)}"


def _format_age(value: str | None, now: datetime) -> str:
    dt = _parse_iso_timestamp(value)
    if not dt:
        return "-"
    delta = max(0, int((now - dt).total_seconds()))
    minutes, seconds = divmod(delta, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02}m ago"
    if minutes:
        return f"{minutes}m ago"
    return f"{seconds}s ago"


def _format_next_refresh(meta: dict, now: datetime) -> str:
    next_check = _parse_iso_timestamp(meta.get("next_live_check_at"))
    if not next_check:
        policy = int(meta.get("refresh_policy_seconds", 0) or 0)
        return f"{policy}s" if policy > 0 else "-"
    delta = int((next_check - now).total_seconds())
    if delta <= 0:
        return "due"
    minutes, seconds = divmod(delta, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02}m"
    if minutes:
        return f"{minutes}m{seconds:02}s"
    return f"{seconds}s"


def _family_usage_windows(meta: dict, family: str) -> dict:
    families = meta.get("usage_families") if isinstance(meta.get("usage_families"), dict) else {}
    windows = families.get(family) if isinstance(families.get(family), dict) else None
    if windows is None and family == "gemini":
        windows = meta.get("usage_windows") if isinstance(meta.get("usage_windows"), dict) else {}
    return windows or {}


def _format_window_summary(meta: dict, window_name: str, now: datetime, family: str = "gemini") -> str:
    windows = _family_usage_windows(meta, family)
    window = windows.get(window_name) if isinstance(windows.get(window_name), dict) else {}
    value = window.get("value")
    status = window.get("status") or "unknown"
    reset_at = _parse_iso_timestamp(window.get("reset_at"))
    if value is None:
        usage = "-" if status == "unknown" else str(status)
    else:
        usage = str(value)
    if reset_at is None:
        countdown = "-"
    else:
        delta = int((reset_at - now).total_seconds())
        if delta <= 0:
            countdown = "due"
        else:
            minutes, seconds = divmod(delta, 60)
            hours, minutes = divmod(minutes, 60)
            countdown = f"{hours}h{minutes:02}m" if hours else (f"{minutes}m{seconds:02}s" if minutes else f"{seconds}s")
    return f"{usage} | {countdown}"


def _format_usage_value(window: dict) -> str:
    if not isinstance(window, dict):
        return "-"
    value = window.get("value")
    status = window.get("status") or "unknown"
    if isinstance(value, (int, float)):
        return f"{round(float(value))}%"
    if status == "unknown":
        return "-"
    return str(status)[:4]


def _format_reset_value(window: dict, now: datetime) -> str:
    if not isinstance(window, dict):
        return "-"
    reset_at = _parse_iso_timestamp(window.get("reset_at"))
    if not reset_at:
        return "-"
    delta = int((reset_at - now).total_seconds())
    if delta <= 0:
        return "0m"
    minutes = delta // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h"


def _format_live_state(meta: dict, now: datetime) -> str:
    next_check = _parse_iso_timestamp(meta.get("next_live_check_at"))
    health = meta.get("health_status") or "unknown"
    if next_check and next_check <= now:
        return f"stale/{health}"[:18]
    return health[:18]


def _format_switch_runtime_summary(snapshot: dict, now: datetime) -> str:
    runtime = snapshot.get("switch_runtime") if isinstance(snapshot.get("switch_runtime"), dict) else {}
    status = str(runtime.get("status") or "idle")
    reason = str(runtime.get("reason") or "-")
    trigger = str(runtime.get("trigger") or "-")
    completed = _format_age(runtime.get("last_completed_at"), now)
    return f"{status} | {reason} | {trigger} | {completed}"[:46]


def _format_switch_runtime_policy(snapshot: dict, now: datetime) -> str:
    runtime = snapshot.get("switch_runtime") if isinstance(snapshot.get("switch_runtime"), dict) else {}
    started = _format_age(runtime.get("last_started_at"), now)
    completed = _format_age(runtime.get("last_completed_at"), now)
    previous = str(runtime.get("previous_active") or "-")
    request_id = str(runtime.get("request_id") or "-")
    return f"prev={previous} | req={request_id[:12]} | done={completed}"[:52]


def _format_last_switch_event(snapshot: dict, now: datetime) -> str:
    history = snapshot.get("switch_history") if isinstance(snapshot.get("switch_history"), list) else []
    if not history:
        return "-"
    event = history[-1] if isinstance(history[-1], dict) else {}
    outcome = str(event.get("outcome") or "-")
    reason = str(event.get("reason") or "-")
    trigger = str(event.get("trigger") or "-")
    when = _format_age(event.get("at"), now)
    return f"{outcome} | {reason} | {trigger} | {when}"[:52]


def _should_auto_refresh_usage(meta: dict, now: datetime) -> bool:
    if not isinstance(meta, dict):
        return False
    if not meta.get("enabled", True):
        return False
    status = meta.get("status") or "standby"
    if status in {"disabled", "cooldown"}:
        return False
    next_check = _parse_iso_timestamp(meta.get("next_live_check_at"))
    if next_check is not None:
        return next_check <= now
    policy = int(meta.get("refresh_policy_seconds", 0) or 0)
    if policy <= 0:
        return False
    last_check = _parse_iso_timestamp(meta.get("last_live_check_at"))
    if last_check is None:
        return True
    return last_check + timedelta(seconds=policy) <= now


def _pick_auto_refresh_target(snapshot: dict, now: datetime) -> tuple[str | None, dict | None]:
    active_name = snapshot.get("active")
    if active_name:
        active_meta = snapshot.get("accounts", {}).get(active_name)
        if isinstance(active_meta, dict) and _should_auto_refresh_usage(active_meta, now):
            return active_name, active_meta
    for name, meta in snapshot.get("accounts", {}).items():
        if isinstance(meta, dict) and _should_auto_refresh_usage(meta, now):
            return name, meta
    return None, None


SORT_MODES = [
    ("added-oldest", "Added Oldest", "created_at", False),
    ("added-newest", "Added Newest", "created_at", True),
    ("usage-high", "Usage High", "usage", True),
    ("usage-low", "Usage Low", "usage", False),
    ("countdown-short", "Countdown Short", "countdown", False),
    ("countdown-long", "Countdown Long", "countdown", True),
]


def _sort_value(name: str, meta: dict, mode_key: str):
    if mode_key == "created_at":
        dt = _parse_iso_timestamp(meta.get("created_at"))
        return dt.timestamp() if dt else float("-inf")
    if mode_key == "usage":
        windows = meta.get("usage_windows") if isinstance(meta.get("usage_windows"), dict) else {}
        short = windows.get("short") if isinstance(windows.get("short"), dict) else {}
        usage_value = short.get("value") if isinstance(short, dict) else meta.get("usage_value")
        if usage_value is None:
            return None
        try:
            return float(usage_value)
        except (TypeError, ValueError):
            return None
    if mode_key == "countdown":
        now = datetime.now(timezone.utc)
        windows = meta.get("usage_windows") if isinstance(meta.get("usage_windows"), dict) else {}
        short = windows.get("short") if isinstance(windows.get("short"), dict) else {}
        target = _parse_iso_timestamp(short.get("reset_at")) or _parse_iso_timestamp(meta.get("reset_at")) or _parse_iso_timestamp(meta.get("cooldown_until"))
        if not target:
            return None
        return max(0.0, (target - now).total_seconds())
    return name.lower()


def _sorted_accounts(snapshot: dict, sort_mode_idx: int):
    mode_name, _label, mode_key, reverse = SORT_MODES[sort_mode_idx]
    accounts = list(snapshot["accounts"].items())
    known = []
    unknown = []
    for item in accounts:
        name, meta = item
        primary = _sort_value(name, meta, mode_key)
        if primary is None:
            unknown.append(item)
        else:
            known.append((primary, name.lower(), item))
    known.sort(key=lambda row: (row[0], row[1]), reverse=reverse)
    return mode_name, [row[2] for row in known] + sorted(unknown, key=lambda item: item[0].lower())


def _run_dashboard_terminal_action(stdscr, fn):
    curses.def_prog_mode()
    curses.endwin()
    try:
        return fn()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        curses.reset_prog_mode()
        stdscr.refresh()


def _quota_policy_summary(policy: dict) -> str:
    if not policy["configured"]:
        return "Legacy Gemini policy | F configure pools"
    return f"{'ON' if policy['enabled'] else 'OFF'} | {policy['match'].upper()} of {len(policy['pools'])} checked | <= {policy['threshold_percent']:g}%"


def _quota_policy_dashboard(stdscr, paths) -> None:
    # Work on a local draft. Only S writes manager policy.
    policy = get_quota_policy(paths)
    snapshot = get_status_snapshot(paths)
    active = snapshot["accounts"].get(snapshot["active"], {})
    missing = active.get("quota_evaluation", {}).get("missing_pools", [])
    names = sorted(set(policy["pools"]) | {
        name for meta in snapshot["accounts"].values() for name in meta.get("quota_pools", {})
    })
    checked = set(policy["pools"])
    selected = 0
    message = "Space checkbox | A select all | C clear | S save | Esc cancel"
    while True:
        height, width = stdscr.getmaxyx()
        stdscr.erase()
        _safe_addstr(stdscr, 0, 0, "Quota Failover Settings", _color_attr(COLOR_SECTION, curses.A_BOLD))
        _safe_addstr(stdscr, 1, 0, f"E Enabled: {'ON' if policy['enabled'] else 'OFF'} | M Trigger: {policy['match'].upper()} checked")
        _safe_addstr(stdscr, 2, 0, f"+/- Remaining threshold: {policy['threshold_percent']:g}% | [/ ] Cache max age: {policy['max_age_seconds']:g}s")
        _safe_addstr(stdscr, 3, 0, "Up/Down select pool. New pools start unchecked. No live requests here.")
        page = max(1, height - 7)
        start = max(0, selected - page + 1)
        for index, name in enumerate(names[start:start + page], start):
            prefix = ">" if index == selected else " "
            note = " (not reported by active account)" if name in missing else ""
            _safe_addstr(stdscr, 5 + index - start, 0, f"{prefix} [{'x' if name in checked else ' '}] {name}{note}")
        if not names:
            _safe_addstr(stdscr, 5, 0, "No discovered pools. Use V, then U to refresh an account first.")
        _safe_addstr(stdscr, height - 1, 0, message)
        stdscr.refresh()
        key = stdscr.getch()
        if key in (27, ord('q'), ord('Q')):
            return
        if key in (curses.KEY_DOWN, ord('j')):
            selected = min(max(0, len(names) - 1), selected + 1)
        elif key in (curses.KEY_UP, ord('k')):
            selected = max(0, selected - 1)
        elif key == ord(' ') and names:
            name = names[selected]
            checked.symmetric_difference_update({name})
        elif key in (ord('a'), ord('A')):
            checked = set(names)
        elif key in (ord('c'), ord('C')):
            checked.clear()
        elif key in (ord('e'), ord('E')):
            policy['enabled'] = not policy['enabled']
        elif key in (ord('m'), ord('M')):
            policy['match'] = 'all' if policy['match'] == 'any' else 'any'
        elif key in (ord('+'), ord('='), ord('-')):
            policy['threshold_percent'] = max(0, min(100, policy['threshold_percent'] + (-1 if key == ord('-') else 1)))
        elif key in (ord('['), ord(']')):
            policy['max_age_seconds'] = max(60, min(86400, policy['max_age_seconds'] + (-60 if key == ord('[') else 60)))
        elif key in (ord('s'), ord('S')):
            try:
                update_quota_policy(paths, enabled=policy['enabled'], pools=sorted(checked),
                                    match=policy['match'], threshold_percent=policy['threshold_percent'],
                                    max_age_seconds=policy['max_age_seconds'])
                return
            except ValueError as exc:
                message = str(exc)
        elif key == -1:
            time.sleep(0.1)


def _quota_pool_lines(payload: dict, now: datetime) -> list[str]:
    lines = []
    for name in payload.get("evaluation", {}).get("missing_pools", []):
        lines.append(f"Warning: selected pool not reported by this account: {name}. Review quota policy.")
    for pool, limits in payload.get("pools", {}).items():
        lines.append(pool)
        for limit in limits:
            lines.append(f"  {limit['label']}: {limit['remaining_percent']:g}% remaining")
            reset = _parse_iso_timestamp(limit.get("reset_at"))
            if reset is None:
                lines.append("    Reset unknown")
                continue
            else:
                seconds = max(0, int((reset - now).total_seconds()))
                days, seconds = divmod(seconds, 86400)
                hours, seconds = divmod(seconds, 3600)
                minutes = seconds // 60
                countdown = f"{days}d {hours}h {minutes}m" if days else f"{hours}h {minutes}m"
                if reset <= now:
                    countdown = "due; refresh needed"
            lines.append(f"    Reset in {countdown} | {limit['reset_at']}")
    return lines or ["No cached pools. Press U to fetch agy /usage."]


def _quota_pools_dashboard(stdscr, paths, name: str) -> None:
    offset = 0
    message = "Cached data only. U queries this account; Esc returns."
    while True:
        payload = get_account_quota_pools(paths, name)
        height, width = stdscr.getmaxyx()
        lines = _quota_pool_lines(payload, datetime.now(timezone.utc))
        wrapped = [part for line in lines for part in textwrap.wrap(line, max(1, width - 2))]
        page = max(1, height - 5)
        offset = max(0, min(offset, len(wrapped) - page))
        stdscr.erase()
        _safe_addstr(stdscr, 0, 0, f"Quota Pools | {name} | U Refresh | Up/Down Scroll | Esc Back",
                     _color_attr(COLOR_SECTION, curses.A_BOLD))
        _safe_addstr(stdscr, 1, 0, f"Source: {payload.get('source') or '-'} | Cached at: {payload.get('refreshed_at') or '-'}")
        for row, line in enumerate(wrapped[offset:offset + page], 3):
            _safe_addstr(stdscr, row, 0, line)
        _safe_addstr(stdscr, height - 1, 0, message)
        stdscr.refresh()
        key = stdscr.getch()
        if key in (27, ord('v'), ord('V'), ord('q'), ord('Q')):
            return
        if key in (curses.KEY_DOWN, ord('j')):
            offset += 1
        elif key in (curses.KEY_UP, ord('k')):
            offset -= 1
        elif key == curses.KEY_NPAGE:
            offset += page
        elif key == curses.KEY_PPAGE:
            offset -= page
        elif key in (ord('u'), ord('U')):
            try:
                _run_dashboard_terminal_action(stdscr, lambda: refresh_account_quota_pools(paths, name))
                message = "Quota pools refreshed. These pools are separate from family routing policy."
            except (ValueError, KeyboardInterrupt) as exc:
                message = "Cancelled." if isinstance(exc, KeyboardInterrupt) else str(exc)
        elif key == -1:
            time.sleep(0.1)


def _dashboard_login(paths) -> str:
    print("\n[agy-cli-manager] Login Account\n")
    name = prompt_nonempty("Account name")
    agy_binary = input("agy binary [auto]: ").strip() or None
    timeout_raw = input("timeout seconds [600]: ").strip() or "600"
    stored_name = run_login_with_prompt(paths, name, agy_binary, int(timeout_raw))
    return f"{'logged-in' if stored_name else 'cancelled'}: {stored_name or name}"


def _confirm_remove_account(paths, name: str) -> dict | None:
    if get_status_snapshot(paths).get("active") == name:
        raise ValueError("Cannot remove the active account. Switch to another account first.")
    print(f"Remove saved account '{name}'? A private recovery copy will be retained.")
    if input("Type the account name to confirm (Enter cancels): ").strip() != name:
        return None
    return remove_account(paths, name)


def _dashboard_import(paths) -> str:
    print("\n[agy-cli-manager] Import Current/Live Profile\n")
    name = prompt_nonempty("Account name")
    source_dir = prompt_optional_path("Source dir")
    import_current(paths, name, source_dir)
    return f"imported-current: {name}"


def _proxy_dashboard(stdscr, paths) -> int:
    _init_dashboard_colors()
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)
    selected_idx = 0
    message = "Proxy metadata only. Runtime proxy wiring is not enabled."

    while True:
        payload = list_account_proxies(paths)
        accounts_map = payload.get("accounts", {}) if isinstance(payload, dict) else {}
        names = sorted(accounts_map)
        if selected_idx >= len(names):
            selected_idx = max(0, len(names) - 1)

        stdscr.erase()
        height, width = stdscr.getmaxyx()
        _draw_wrapped_lines(
            stdscr,
            0,
            f"Proxy Dashboard | Accounts: {len(names)} | Active: {payload.get('active') or '-'}",
            _color_attr(COLOR_HEADER, curses.A_BOLD),
        )
        _draw_segments(
            stdscr,
            1,
            [
                ("Keys: ", _severity_attr("label")),
                ("Up/Down", _severity_attr("selected", bold=True)),
                (" move  ", 0),
                ("Q", _severity_attr("selected", bold=True)),
                (" back", 0),
            ],
        )
        _draw_hline(stdscr, 2, "=")
        _safe_addstr(stdscr, 3, 0, "Proxies", _color_attr(COLOR_SECTION, curses.A_BOLD))
        header = " Sel  Name                          State      Proxy   Label                URL"
        _safe_addstr(stdscr, 4, 0, header[: max(0, width - 1)], _color_attr(COLOR_SECTION, curses.A_BOLD | curses.A_UNDERLINE))

        list_start = 5
        list_rows = max(1, height - list_start - 2)
        scroll_offset = 0
        if selected_idx >= list_rows:
            scroll_offset = selected_idx - list_rows + 1

        for row_offset, name in enumerate(names[scroll_offset : scroll_offset + list_rows]):
            meta = accounts_map.get(name, {})
            proxy = meta.get("proxy") if isinstance(meta.get("proxy"), dict) else {}
            state = str(meta.get("status") or "standby")
            selected = scroll_offset + row_offset == selected_idx
            marker = ">" if selected else ("*" if meta.get("active") else ".")
            proxy_state = "on" if proxy.get("enabled") and proxy.get("url") else ("saved" if proxy.get("url") else "-")
            label = proxy.get("label") or "-"
            url = proxy.get("url") or "-"
            _draw_segments(
                stdscr,
                list_start + row_offset,
                [
                    (f"{marker:>4} ", _selected_marker_attr(selected)),
                    (f"{_fit_cell(name, 28):28}", _selected_name_attr(state, selected)),
                    ("  ", 0),
                    (f"{_fit_cell(state, 10):10}", _state_attr(state, selected)),
                    ("  ", 0),
                    (f"{_fit_cell(proxy_state, 7):7}", _proxy_state_attr(proxy, selected)),
                    ("  ", 0),
                    (f"{_fit_cell(label, 20):20}", _proxy_state_attr(proxy, selected)),
                    ("  ", 0),
                    (_clip_text(url, max(0, width - 78)), _severity_attr("info" if url != "-" else "muted", selected)),
                ],
            )

        _draw_hline(stdscr, height - 2, "=")
        _safe_addstr(stdscr, height - 1, 0, f"Status: {message}"[: max(0, width - 1)], _message_attr(message))
        stdscr.refresh()

        try:
            key = stdscr.getch()
        except KeyboardInterrupt:
            return 130
        if key == -1:
            time.sleep(0.1)
            continue
        if key in (ord("q"), ord("Q")):
            return 0
        if key in (curses.KEY_UP, ord("k"), ord("K")) and selected_idx > 0:
            selected_idx -= 1
            continue
        if key in (curses.KEY_DOWN, ord("j"), ord("J")) and selected_idx < max(0, len(names) - 1):
            selected_idx += 1
            continue


def _dashboard(stdscr, paths) -> int:
    overview_page = 0
    _init_dashboard_colors()
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)

    refresh_options = [5, 10, 15, 30]
    refresh_idx = 0
    selected_idx = 0
    sort_idx = 0
    message = "Live status refresh runs on due timers and manual refresh."
    snapshot = _refresh_dashboard_snapshot(paths)
    last_refresh = 0.0
    painted_once = False
    pending_auto_refresh_name = None
    refresh_result_queue: SimpleQueue = SimpleQueue()
    refresh_thread: threading.Thread | None = None
    refresh_inflight_name: str | None = None
    refresh_backoff_until: dict[str, float] = {}
    last_log_poll = 0.0
    log_watch_started_at = time.time()

    while True:
        try:
            while True:
                refresh_event = refresh_result_queue.get_nowait()
                refresh_inflight_name = None
                refresh_thread = None
                account_name = refresh_event["account"]
                if refresh_event.get("ok"):
                    refresh_backoff_until.pop(account_name, None)
                    snapshot = _refresh_dashboard_snapshot(paths)
                    last_refresh = time.time()
                    short_value = refresh_event.get("short_usage_value")
                    weekly_value = refresh_event.get("weekly_usage_value")
                    families = refresh_event.get("usage_families") or {}
                    other_windows = families.get("other") if isinstance(families.get("other"), dict) else {}
                    other_short_window = other_windows.get("short") if isinstance(other_windows.get("short"), dict) else {}
                    other_short_value = other_short_window.get("value")
                    short_text = "-" if short_value is None else f"{short_value:.2f}%"
                    weekly_text = "-" if weekly_value is None else f"{weekly_value:.2f}%"
                    other_text = "-" if other_short_value is None else f"{other_short_value:.2f}%"
                    message = f"Background refreshed {account_name}: Gemini {short_text}/{weekly_text}, Other {other_text}"
                else:
                    refresh_backoff_until[account_name] = time.time() + 60
                    message = f"Background refresh failed for {account_name}: {refresh_event.get('error', 'unknown error')}"
        except Empty:
            pass

        now = time.time()
        interval = refresh_options[refresh_idx]
        if now - last_refresh >= interval or last_refresh == 0.0:
            snapshot = _refresh_dashboard_snapshot(paths)
            last_refresh = now
            auto_now_dt = datetime.now(timezone.utc)
            auto_target_name, _auto_target_meta = _pick_auto_refresh_target(snapshot, auto_now_dt)
            if painted_once:
                if auto_target_name and refresh_backoff_until.get(auto_target_name, 0.0) > now:
                    pending_auto_refresh_name = None
                else:
                    pending_auto_refresh_name = auto_target_name

        verification_snapshot = verify_accounts(paths)
        verification_accounts = verification_snapshot.get("accounts", {}) if isinstance(verification_snapshot, dict) else {}
        problem_summary, problem_counts = _summarize_problem_counts(verification_accounts)

        selected_name_hint = None
        if snapshot["accounts"]:
            raw_accounts = _sorted_accounts(snapshot, sort_idx)[1]
            if 0 <= selected_idx < len(raw_accounts):
                selected_name_hint = raw_accounts[selected_idx][0]
        sort_mode_name, accounts = _sorted_accounts(snapshot, sort_idx)
        if selected_name_hint:
            for idx, (name, _meta) in enumerate(accounts):
                if name == selected_name_hint:
                    selected_idx = idx
                    break
        if selected_idx >= len(accounts):
            selected_idx = max(0, len(accounts) - 1)

        stdscr.erase()
        height, width = stdscr.getmaxyx()

        top = (
            "AGY CLI Manager"
            f" | Active: {snapshot.get('active') or '-'}"
            f" | Accounts: {len(accounts)}"
            f" | UI Refresh: {interval}s"
            f" | Sort: {sort_mode_name}"
            f" | Switch: {snapshot.get('switch_mode') or 'auto'}"
            f" | LogWatch: {'restart agy' if (snapshot.get('log_watch') or {}).get('restart_required') else 'on'}"
            " | Live Status: Auto+Manual"
        )
        top_lines = _draw_wrapped_lines(stdscr, 0, top, _color_attr(COLOR_HEADER, curses.A_BOLD))
        action_y = top_lines
        action_lines = _draw_action_bar(stdscr, action_y)
        legend_y = action_y + action_lines
        legend_lines = _draw_legend(stdscr, legend_y)
        divider_y = legend_y + legend_lines
        _draw_hline(stdscr, divider_y, "=")

        header_y = divider_y + 1
        _safe_addstr(stdscr, header_y, 0, "Accounts", _color_attr(COLOR_SECTION, curses.A_BOLD))
        account_layout = _account_table_layout(width)
        _draw_account_table_header(stdscr, header_y + 1, account_layout)

        compact_detail_mode = height <= 26
        now_dt = datetime.now(timezone.utc)
        if accounts:
            selected_name, selected_meta = accounts[selected_idx]
            verification = verification_accounts.get(selected_name, {}) if isinstance(verification_accounts.get(selected_name), dict) else {}
            if compact_detail_mode:
                overview_rows = [
                    ("Account", selected_name, _selected_name_attr(selected_meta.get("status", "standby"), True)),
                    ("Usage", _format_usage(selected_meta), _usage_attr(selected_meta)),
                    ("Gemini", f"5h {_format_window_summary(selected_meta, 'short', now_dt, 'gemini')} | wk {_format_window_summary(selected_meta, 'weekly', now_dt, 'gemini')}", _detail_value_attr(selected_meta, "Gemini 5h", now_dt)),
                    ("Other", f"5h {_format_window_summary(selected_meta, 'short', now_dt, 'other')} | wk {_format_window_summary(selected_meta, 'weekly', now_dt, 'other')}", _detail_value_attr(selected_meta, "Other 5h", now_dt)),
                    ("Problem", f"{verification.get('problem_status') or '-'} | {verification.get('recommended_action') or '-'}", _severity_attr("bad" if verification.get("problem_status") not in {None, 'ok', 'stale'} else "info")),
                    ("Issues", problem_summary.removeprefix("Issues: "), _problem_summary_attr(problem_counts)),
                ]
            elif width >= 110:
                overview_rows = [
                    ("Account", selected_name, _selected_name_attr(selected_meta.get("status", "standby"), True)),
                    ("Health", _format_live_state(selected_meta, now_dt), _detail_value_attr(selected_meta, "Health", now_dt)),
                    ("Usage", _format_usage(selected_meta), _usage_attr(selected_meta)),
                    ("Issues", problem_summary.removeprefix("Issues: "), _problem_summary_attr(problem_counts)),
                    ("Identity", _format_identity(selected_meta), _detail_value_attr(selected_meta, "Identity", now_dt)),
                    ("Mode", f"{selected_meta.get('status', 'standby')} | {'enabled' if selected_meta.get('enabled', True) else 'disabled'}", _detail_value_attr(selected_meta, "State", now_dt)),
                    ("Failures", str(int(selected_meta.get('fail_count', 0) or 0)), _detail_value_attr(selected_meta, "Failures", now_dt)),
                    ("Next Refresh", f"{_format_next_refresh(selected_meta, now_dt)} | {int(selected_meta.get('refresh_policy_seconds', 0) or 0)}s", _detail_value_attr(selected_meta, "Next Refresh", now_dt)),
                    ("Gemini 5h", _format_window_summary(selected_meta, 'short', now_dt, 'gemini'), _detail_value_attr(selected_meta, "Gemini 5h", now_dt)),
                    ("Gemini Week", _format_window_summary(selected_meta, 'weekly', now_dt, 'gemini'), _detail_value_attr(selected_meta, "Gemini Week", now_dt)),
                    ("Other 5h", _format_window_summary(selected_meta, 'short', now_dt, 'other'), _detail_value_attr(selected_meta, "Other 5h", now_dt)),
                    ("Other Week", _format_window_summary(selected_meta, 'weekly', now_dt, 'other'), _detail_value_attr(selected_meta, "Other Week", now_dt)),
                    ("Problem", f"{verification.get('problem_status') or '-'} | {verification.get('recommended_action') or '-'}", _severity_attr("bad" if verification.get("problem_status") not in {None, 'ok', 'stale'} else "info")),
                    ("Problem Note", verification.get('summary') or '-', _severity_attr("bad" if verification.get("problem_status") not in {None, 'ok', 'stale'} else "info")),
                ]
            else:
                overview_rows = [
                    ("Account", selected_name, _selected_name_attr(selected_meta.get("status", "standby"), True)),
                    ("Health", _format_live_state(selected_meta, now_dt), _detail_value_attr(selected_meta, "Health", now_dt)),
                    ("Usage", _format_usage(selected_meta), _usage_attr(selected_meta)),
                    ("Issues", problem_summary.removeprefix("Issues: "), _problem_summary_attr(problem_counts)),
                    ("Mode", f"{selected_meta.get('status', 'standby')} | {'enabled' if selected_meta.get('enabled', True) else 'disabled'}", _detail_value_attr(selected_meta, "State", now_dt)),
                    ("Next Refresh", _format_next_refresh(selected_meta, now_dt), _detail_value_attr(selected_meta, "Next Refresh", now_dt)),
                    ("Problem", f"{verification.get('problem_status') or '-'} | {verification.get('recommended_action') or '-'}", _severity_attr("bad" if verification.get("problem_status") not in {None, 'ok', 'stale'} else "info")),
                    ("Gemini", f"5h {_format_window_summary(selected_meta, 'short', now_dt, 'gemini')} | wk {_format_window_summary(selected_meta, 'weekly', now_dt, 'gemini')}", _detail_value_attr(selected_meta, "Gemini 5h", now_dt)),
                    ("Other", f"5h {_format_window_summary(selected_meta, 'short', now_dt, 'other')} | wk {_format_window_summary(selected_meta, 'weekly', now_dt, 'other')}", _detail_value_attr(selected_meta, "Other 5h", now_dt)),
                    ("Note", verification.get('summary') or '-', _severity_attr("bad" if verification.get("problem_status") not in {None, 'ok', 'stale'} else "info")),
                ]
        else:
            overview_rows = [
                ("Status", "No saved accounts.", _severity_attr("muted")),
                ("Hint", "Add one with login/import-current.", _severity_attr("info")),
                ("Issues", "none", _severity_attr("good", bold=True)),
            ]

        if accounts:
            pool_count = len(selected_meta.get("quota_pools", {}))
            missing = selected_meta.get("quota_evaluation", {}).get("missing_pools", [])
            if missing:
                overview_rows.insert(0, ("Missing [F]", ", ".join(missing), _severity_attr("warn", bold=True)))
            if pool_count:
                old_labels = {"Usage", "Gemini", "Other", "Gemini 5h", "Gemini Week", "Other 5h", "Other Week"}
                overview_rows = [row for row in overview_rows if row[0] not in old_labels]
                for pool, limits in selected_meta["quota_pools"].items():
                    values = []
                    for limit in limits:
                        label = limit.get("label", "Limit")
                        window = "5h" if "five hour" in label.lower() else "wk" if "weekly" in label.lower() else label
                        reset = _parse_iso_timestamp(limit.get('reset_at'))
                        refreshed = _parse_iso_timestamp(selected_meta.get('quota_pools_refreshed_at'))
                        max_age = snapshot['quota_policy']['max_age_seconds']
                        stale = (refreshed is None or not 0 <= (now_dt - refreshed).total_seconds() <= max_age
                                 or (reset is not None and reset <= now_dt))
                        note = " (stale)" if stale else " (reset ?)" if reset is None else ""
                        values.append(f"{window} {limit['remaining_percent']:g}%{note}")
                    overview_rows.append((pool, " | ".join(values), _severity_attr("info")))
            overview_rows.append(("Pools [V]", f"{pool_count} cached | V view all, U inside to refresh", _severity_attr("info")))
        overview_rows.append(("Quota B/F", _quota_policy_summary(snapshot["quota_policy"]), _severity_attr("info")))
        overview_layout = _overview_layout(height, width, header_y, len(overview_rows), overview_page)
        overview_page = overview_layout['page']
        overview_top = overview_layout['top']
        max_list_rows = overview_layout['list_rows']
        scroll_offset = 0
        if max_list_rows and selected_idx >= max_list_rows:
            scroll_offset = selected_idx - max_list_rows + 1

        visible_accounts = accounts[scroll_offset : scroll_offset + max_list_rows]
        for row_offset, (name, meta) in enumerate(visible_accounts):
            y = header_y + 2 + row_offset
            selected = scroll_offset + row_offset == selected_idx
            verification = verification_accounts.get(name, {}) if isinstance(verification_accounts.get(name), dict) else {}
            problem_status = verification.get("problem_status")
            _draw_account_row(
                stdscr,
                y,
                meta,
                name,
                selected,
                account_layout,
                problem_status,
                now_dt,
            )

        _draw_hline(stdscr, overview_top - 1, "=")
        title = f"Overview | Details {overview_page + 1}/{overview_layout['pages']} | Left/Right: page"
        _safe_addstr(stdscr, overview_top, 0, title, _color_attr(COLOR_SECTION, curses.A_BOLD))
        overview_y = overview_top + 1
        start = overview_layout['start']
        visible_details = overview_rows[start:start + overview_layout['capacity']]
        cell_width = max(1, (width - 1 - (overview_layout['columns'] - 1) * 3) // overview_layout['columns'])
        for idx, (label, value, value_attr) in enumerate(visible_details):
            column, row = divmod(idx, overview_layout['rows'])
            _draw_labeled_value_cell(
                stdscr,
                overview_y + row,
                column * (cell_width + 3),
                cell_width,
                label,
                value,
                value_attr,
                label_width=min(24, max(len(row[0]) for row in overview_rows)),
            )

        _draw_hline(stdscr, height - 2, "=")
        _safe_addstr(stdscr, height - 1, 0, f"Status: {message}"[: max(0, width - 1)], _message_attr(message))
        stdscr.refresh()

        if not painted_once:
            painted_once = True
            auto_now_dt = datetime.now(timezone.utc)
            auto_target_name, _auto_target_meta = _pick_auto_refresh_target(snapshot, auto_now_dt)
            if auto_target_name and refresh_backoff_until.get(auto_target_name, 0.0) <= time.time():
                pending_auto_refresh_name = auto_target_name
        if pending_auto_refresh_name:
            auto_target_name = pending_auto_refresh_name
            pending_auto_refresh_name = None
            if refresh_inflight_name is None and refresh_backoff_until.get(auto_target_name, 0.0) <= time.time():
                refresh_thread = _start_usage_refresh_worker(paths, auto_target_name, refresh_result_queue)
                refresh_inflight_name = auto_target_name
                message = f"Background refreshing {auto_target_name}..."

        if now - last_log_poll >= 1.0:
            last_log_poll = now
            try:
                watch_result = poll_quota_logs(
                    paths,
                    started_at=log_watch_started_at,
                    rotate=True,
                )
            except ValueError as exc:
                message = f"Log-watch error: {exc}"
            else:
                if watch_result.events or watch_result.rotated:
                    snapshot = _refresh_dashboard_snapshot(paths)
                    last_refresh = time.time()
                    message = format_watch_poll(watch_result)

        try:
            key = stdscr.getch()
        except KeyboardInterrupt:
            return 130

        if key == -1:
            time.sleep(0.1)
            continue

        if key in (ord("q"), ord("Q")):
            return 0
        if key in (curses.KEY_LEFT, curses.KEY_RIGHT, curses.KEY_PPAGE, curses.KEY_NPAGE):
            direction = -1 if key in (curses.KEY_LEFT, curses.KEY_PPAGE) else 1
            overview_page = (overview_page + direction) % overview_layout['pages']
            continue
        if key in (curses.KEY_UP, ord("k"), ord("K")) and selected_idx > 0:
            selected_idx -= 1
            continue
        if key in (curses.KEY_DOWN, ord("j"), ord("J")) and selected_idx < max(0, len(accounts) - 1):
            selected_idx += 1
            continue
        if key in (ord("t"), ord("T")):
            refresh_idx = (refresh_idx + 1) % len(refresh_options)
            message = f"UI refresh set to {refresh_options[refresh_idx]}s."
            continue
        if key in (ord("s"), ord("S")):
            sort_idx = (sort_idx + 1) % len(SORT_MODES)
            message = f"Sort set to {SORT_MODES[sort_idx][1]}."
            continue
        if key in (ord("n"), ord("N")):
            try:
                message = _run_dashboard_terminal_action(stdscr, lambda: _dashboard_login(paths))
            except (ValueError, KeyboardInterrupt) as exc:
                message = "Cancelled." if isinstance(exc, KeyboardInterrupt) else f"Error: {exc}"
            snapshot = _refresh_dashboard_snapshot(paths)
            last_refresh = time.time()
            continue
        if key in (ord("i"), ord("I")):
            try:
                message = _run_dashboard_terminal_action(stdscr, lambda: _dashboard_import(paths))
            except (ValueError, KeyboardInterrupt) as exc:
                message = "Cancelled." if isinstance(exc, KeyboardInterrupt) else f"Error: {exc}"
            snapshot = _refresh_dashboard_snapshot(paths)
            last_refresh = time.time()
            continue
        if key in (ord("p"), ord("P")):
            return _proxy_dashboard(stdscr, paths)
        if key in (ord("f"), ord("F")):
            _quota_policy_dashboard(stdscr, paths)
            snapshot = _refresh_dashboard_snapshot(paths)
            message = _quota_policy_summary(snapshot['quota_policy'])
            continue
        if key in (ord("b"), ord("B")):
            try:
                policy = get_quota_policy(paths)
                if not policy['configured']:
                    _quota_policy_dashboard(stdscr, paths)
                else:
                    update_quota_policy(paths, enabled=not policy['enabled'])
                snapshot = _refresh_dashboard_snapshot(paths)
                message = _quota_policy_summary(snapshot['quota_policy'])
            except ValueError as exc:
                message = str(exc)
            continue
        if key in (ord("y"), ord("Y")):
            clear_restart_required(paths)
            snapshot = _refresh_dashboard_snapshot(paths)
            last_refresh = time.time()
            message = "Acknowledged agy restart; log-watch can rotate again."
            continue
        if not accounts:
            message = "No accounts available for this action."
            continue

        selected_name, selected_meta = accounts[selected_idx]

        try:
            if key in (ord("v"), ord("V")):
                _quota_pools_dashboard(stdscr, paths, selected_name)
                message = "Returned from quota pools."
            elif key in (ord("u"), ord("U")):
                if refresh_inflight_name is not None:
                    message = f"Refresh already running for {refresh_inflight_name}."
                else:
                    refresh_backoff_until.pop(selected_name, None)
                    refresh_thread = _start_usage_refresh_worker(paths, selected_name, refresh_result_queue)
                    refresh_inflight_name = selected_name
                    message = f"Background refreshing {selected_name}..."
            elif key in (10, 13, curses.KEY_ENTER, ord("a"), ord("A")):
                previous = switch_account(paths, selected_name)
                message = f"Activated {selected_name}." if previous != selected_name else f"{selected_name} already active."
            elif key in (ord("r"), ord("R")):
                target = switch_next(paths)
                message = f"Rotated to {target}."
            elif key in (ord("w"), ord("W")):
                next_mode = "manual" if (snapshot.get("switch_mode") or "auto") == "auto" else "auto"
                set_switch_mode(paths, next_mode)
                message = f"Switch mode set to {next_mode}."
            elif key in (ord("e"), ord("E")):
                enabled = bool(selected_meta.get("enabled", True))
                set_enabled(paths, selected_name, not enabled)
                message = f"{'Enabled' if not enabled else 'Disabled'} {selected_name}."
            elif key in (ord("d"), ord("D")):
                if refresh_inflight_name is not None:
                    message = "Wait for the usage refresh to finish before removing an account."
                    continue
                try:
                    result = _run_dashboard_terminal_action(stdscr, lambda: _confirm_remove_account(paths, selected_name))
                    message = f"Removed {selected_name}; recovery: {result['recovery_path']}" if result else "Removal cancelled."
                except (KeyboardInterrupt, EOFError):
                    message = "Removal cancelled."
            elif key in (ord("c"), ord("C")):
                clear_bad(paths, selected_name)
                message = f"Cleared bad state for {selected_name}."
            elif key in (ord("m"), ord("M")):
                mark_bad(paths, selected_name, "manual", 60)
                message = f"Marked {selected_name} bad with 60m cooldown."
            else:
                message = "Unknown key."
                continue
            snapshot = _refresh_dashboard_snapshot(paths)
            last_refresh = time.time()
        except ValueError as exc:
            message = f"Error: {exc}"

    return 0


def run_dashboard(paths) -> int:
    ensure_layout(paths)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Dashboard requires an interactive TTY.")
    return curses.wrapper(_dashboard, paths)


def run_proxy_dashboard(paths) -> int:
    ensure_layout(paths)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Proxy dashboard requires an interactive TTY.")
    return curses.wrapper(_proxy_dashboard, paths)


def print_account_list(paths, as_json: bool) -> None:
    snapshot = get_status_snapshot(paths)
    accounts = []
    for name, meta in snapshot["accounts"].items():
        accounts.append(
            {
                "name": name,
                "status": meta.get("status"),
                "enabled": bool(meta.get("enabled", True)),
                "identity": meta.get("identity"),
                "last_error": meta.get("last_error"),
                "cooldown_until": meta.get("cooldown_until"),
                "fail_count": int(meta.get("fail_count", 0) or 0),
                "refresh_fail_count": int(meta.get("refresh_fail_count", 0) or 0),
                "proxy": meta.get("proxy"),
            }
        )
    if as_json:
        print(json.dumps({"active": snapshot.get("active"), "accounts": accounts}, indent=2, sort_keys=True))
        return
    if not accounts:
        print("no-accounts")
        return
    for entry in accounts:
        marker = "*" if entry["name"] == snapshot.get("active") else "-"
        status = entry["status"] or "standby"
        enabled = "enabled" if entry["enabled"] else "disabled"
        print(f"{marker} {entry['name']} [{status}, {enabled}] proxy={_format_proxy_brief(entry.get('proxy'))}")


def print_current_account(paths, as_json: bool) -> None:
    snapshot = get_status_snapshot(paths)
    active = snapshot.get("active")
    if as_json:
        print(json.dumps({"active": active}, indent=2, sort_keys=True))
        return
    print(active or "-")


def print_switch_runtime(paths, as_json: bool) -> None:
    snapshot = get_status_snapshot(paths)
    payload = {
        "active": snapshot.get("active"),
        "switch_mode": snapshot.get("switch_mode", "auto"),
        "switch_runtime": snapshot.get("switch_runtime") or {},
    }
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    runtime = payload["switch_runtime"]
    print(f"status: {runtime.get('status') or 'idle'}")
    print(f"reason: {runtime.get('reason') or '-'}")
    print(f"trigger: {runtime.get('trigger') or '-'}")
    print(f"request_id: {runtime.get('request_id') or '-'}")
    print(f"active: {runtime.get('active') or payload.get('active') or '-'}")
    print(f"previous_active: {runtime.get('previous_active') or '-'}")
    print(f"last_started_at: {runtime.get('last_started_at') or '-'}")
    print(f"last_completed_at: {runtime.get('last_completed_at') or '-'}")


def print_switch_history(paths, as_json: bool, limit: int) -> None:
    snapshot = get_status_snapshot(paths)
    history = snapshot.get("switch_history") if isinstance(snapshot.get("switch_history"), list) else []
    limit = max(1, int(limit or 1))
    events = history[-limit:]
    payload = {
        "active": snapshot.get("active"),
        "switch_mode": snapshot.get("switch_mode", "auto"),
        "count": len(events),
        "events": events,
    }
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    if not events:
        print("no-switch-history")
        return
    for idx, event in enumerate(reversed(events), start=1):
        print(
            f"{idx}. at={event.get('at') or '-'} outcome={event.get('outcome') or '-'} "
            f"reason={event.get('reason') or '-'} trigger={event.get('trigger') or '-'} "
            f"from={event.get('previous_active') or '-'} to={event.get('active') or '-'} "
            f"request_id={event.get('request_id') or '-'}"
        )


def print_verify_accounts(paths, as_json: bool) -> None:
    payload = verify_accounts(paths)
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    accounts = payload.get("accounts") or {}
    if not accounts:
        print("no-accounts")
        return
    for name, info in accounts.items():
        print(
            f"{name}: {info.get('problem_status') or '-'} "
            f"(action={info.get('recommended_action') or '-'}) "
            f"- {info.get('summary') or '-'}"
        )


def print_proxy_list(paths, as_json: bool) -> None:
    payload = list_account_proxies(paths)
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    accounts = payload.get("accounts") or {}
    if not accounts:
        print("no-accounts")
        return
    for name, meta in accounts.items():
        marker = "*" if meta.get("active") else "-"
        proxy = meta.get("proxy") if isinstance(meta.get("proxy"), dict) else {}
        print(
            f"{marker} {name} "
            f"proxy={'on' if proxy.get('enabled') and proxy.get('url') else ('saved' if proxy.get('url') else '-')}"
            f" label={proxy.get('label') or '-'}"
            f" url={proxy.get('url') or '-'}"
        )


def print_proxy_show(paths, name: str | None, as_json: bool) -> None:
    resolved_name, proxy = get_account_proxy(paths, name)
    payload = {"account": resolved_name, "proxy": proxy}
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    print(f"account: {resolved_name}")
    print(f"proxy_enabled: {proxy.get('enabled', False)}")
    print(f"proxy_label: {proxy.get('label') or '-'}")
    print(f"proxy_url: {proxy.get('url') or '-'}")


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    paths = build_paths(args.root)

    try:
        if args.command is None:
            return run_dashboard(paths)
        if args.command == "dashboard":
            return run_dashboard(paths)
        if args.command == "proxy-dashboard":
            return run_proxy_dashboard(paths)
        if args.command == "menu":
            return run_menu(paths, parser)
        if args.command == "init":
            ensure_layout(paths)
            print(f"initialized: {paths.root}")
            return 0
        if args.command == "status":
            if args.json:
                print(json.dumps(get_status_snapshot(paths), indent=2, sort_keys=True))
            else:
                print(format_status(paths))
            return 0
        if args.command == "verify-accounts":
            print_verify_accounts(paths, args.json)
            return 0
        if args.command == "switch-runtime":
            print_switch_runtime(paths, args.json)
            return 0
        if args.command == "switch-history":
            print_switch_history(paths, args.json, args.limit)
            return 0
        if args.command == "current":
            print_current_account(paths, args.json)
            return 0
        if args.command == "list":
            print_account_list(paths, args.json)
            return 0
        if args.command == "proxy-list":
            print_proxy_list(paths, args.json)
            return 0
        if args.command == "proxy-show":
            print_proxy_show(paths, args.name, args.json)
            return 0
        if args.command == "proxy-set":
            payload = set_account_proxy(
                paths,
                args.name,
                url=args.url,
                label=args.label,
                enabled=not args.disabled,
            )
            result = {"account": args.name, "proxy": payload}
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(
                    f"proxy-set: {args.name} "
                    f"label={payload.get('label') or '-'} "
                    f"url={payload.get('url') or '-'} "
                    f"enabled={payload.get('enabled', False)}"
                )
            return 0
        if args.command == "proxy-clear":
            clear_account_proxy(paths, args.name)
            result = {"account": args.name, "proxy": {"enabled": False, "label": None, "url": None}}
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(f"proxy-cleared: {args.name}")
            return 0
        if args.command == "whoami":
            if args.refresh and args.name:
                resolved_name = args.name
                identity = refresh_account_identity(paths, args.name)
            elif args.refresh:
                resolved_name, _ = get_account_identity(paths)
                identity = refresh_account_identity(paths, resolved_name)
            else:
                resolved_name, identity = get_account_identity(paths, args.name)
            print(f"account: {resolved_name}")
            print(f"account_name: {identity.get('account_name') or '-'}")
            print(f"source: {identity.get('source') or '-'}")
            if identity.get("display_name"):
                print(f"display_name: {identity['display_name']}")
            if identity.get("email"):
                print(f"email: {identity['email']}")
            if args.probe_usage:
                if args.name:
                    source_dir = paths.accounts_dir / args.name
                else:
                    source_dir = paths.runtime_dir
                live_dir = get_live_dir(load_state(paths))
                probe = probe_profile_identity_via_usage(
                    source_dir,
                    args.agy_binary,
                    args.timeout_seconds,
                    live_dir=live_dir,
                )
                print(f"usage_account_name: {probe.get('account_name') or '-'}")
                print(f"usage_source: {probe.get('source') or '-'}")
                if probe.get("raw_hint"):
                    print("usage_hint:")
                    print(probe["raw_hint"])
            return 0
        if args.command == "apply-active":
            active = apply_active(paths)
            print(f"applied-active: {active}")
            return 0
        if args.command == "credential-status":
            payload = get_credential_status(paths)
            print(json.dumps(payload, indent=2, sort_keys=True) if args.json else f"{payload['configured']} -> {payload['effective']}")
            return 0
        if args.command == "credential-backend":
            payload = get_credential_status(paths) if args.backend is None else set_credential_backend(paths, args.backend)
            print(json.dumps(payload, indent=2, sort_keys=True) if args.json else f"{payload['configured']} -> {payload['effective']}")
            return 0
        if args.command == "capture-active":
            active = capture_active_credential(paths)
            payload = {"account": active, "captured": True}
            print(json.dumps(payload, indent=2, sort_keys=True) if args.json else f"captured-active: {active}")
            return 0
        if args.command == "ensure-active":
            result = ensure_active_account(paths, force=args.force, required_family=args.family)
            snapshot = get_status_snapshot(paths)
            payload = {
                "triggered": result.triggered,
                "switch_mode": result.switch_mode,
                "previous_active": result.previous_active,
                "active": result.active,
                "switched_to": result.switched_to,
                "reason": result.reason,
                "cooldown_minutes": result.cooldown_minutes,
                "required_family": result.required_family,
                "switch_runtime": snapshot.get("switch_runtime"),
            }
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                if result.switched_to and result.previous_active:
                    print(f"ensured-active: {result.previous_active} -> {result.switched_to} ({result.reason})")
                elif result.switched_to:
                    print(f"ensured-active: {result.switched_to} ({result.reason})")
                elif result.active and not result.triggered:
                    print(f"active-ok: {result.active}")
                elif result.reason:
                    print(f"ensure-active: {result.reason}")
                else:
                    print("ensure-active: no action")
            return 0
        if args.command == "resolve-route":
            result = resolve_route(
                paths,
                args.family,
                fallback_strategy=args.fallback_strategy,
                force_switch=args.force_switch,
            )
            payload = {
                "preferred_family": result.preferred_family,
                "selected_family": result.selected_family,
                "previous_active": result.previous_active,
                "active": result.active,
                "switched_to": result.switched_to,
                "recommended_account": result.recommended_account,
                "fallback_strategy": result.fallback_strategy,
                "outcome": result.outcome,
            }
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(
                    f"route: account={result.active or result.recommended_account or '-'} "
                    f"family={result.selected_family or '-'} outcome={result.outcome}"
                )
            return 0
        if args.command == "switch-mode":
            snapshot = get_status_snapshot(paths)
            if args.mode is None:
                payload = {"switch_mode": snapshot.get("switch_mode", "auto")}
                if args.json:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(payload["switch_mode"])
                return 0
            mode = set_switch_mode(paths, args.mode)
            payload = {"switch_mode": mode}
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(f"switch-mode: {mode}")
            return 0
        if args.command == "switch-policy":
            snapshot = get_status_snapshot(paths)
            no_updates = (
                args.short_threshold is None
                and args.gemini_threshold is None
                and args.other_threshold is None
                and args.refresh_failure_threshold is None
                and args.candidate_strategy is None
                and args.family_fallback_strategy is None
            )
            if no_updates:
                payload = snapshot.get("switch_policy", {})
            else:
                payload = update_switch_policy(
                    paths,
                    short_usage_threshold_percent=args.short_threshold,
                    gemini_usage_threshold_percent=args.gemini_threshold,
                    other_usage_threshold_percent=args.other_threshold,
                    refresh_failure_threshold=args.refresh_failure_threshold,
                    candidate_strategy=args.candidate_strategy,
                    family_fallback_strategy=args.family_fallback_strategy,
                )
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        if args.command == "quota-policy":
            changes = {}
            for argument, field in (("pool", "pools"), ("match", "match"), ("threshold", "threshold_percent"),
                                    ("max_age_seconds", "max_age_seconds")):
                value = getattr(args, argument)
                if value is not None:
                    changes[field] = value
            if args.enabled is not None:
                changes['enabled'] = args.enabled == 'on'
            payload = update_quota_policy(paths, **changes) if changes else get_quota_policy(paths)
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        if args.command == "quota-pools":
            payload = (
                refresh_account_quota_pools(paths, args.name, args.agy_binary, args.timeout_seconds)
                if args.refresh else get_account_quota_pools(paths, args.name)
            )
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(f"account: {payload['account']} | cached_at: {payload['refreshed_at'] or '-'}")
                print("\n".join(_quota_pool_lines(payload, datetime.now(timezone.utc))))
            return 0
        if args.command == "refresh-usage":
            result = refresh_account_usage(
                paths,
                args.name,
                agy_binary=args.agy_binary,
                warmup_timeout_seconds=args.warmup_timeout_seconds,
            )
            payload = {
                "account": result.account,
                "source_home": result.source_home,
                "project_id": result.project_id,
                "plan_type": result.plan_type,
                "prompt_credits_available": result.prompt_credits_available,
                "prompt_credits_monthly": result.prompt_credits_monthly,
                "short_usage_status": result.short_usage_status,
                "short_usage_value": result.short_usage_value,
                "short_reset_at": result.short_reset_at,
                "weekly_usage_status": result.weekly_usage_status,
                "weekly_usage_value": result.weekly_usage_value,
                "weekly_reset_at": result.weekly_reset_at,
                "usage_families": result.usage_families,
                "bucket_count": result.bucket_count,
            }
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                short_value = "-" if result.short_usage_value is None else f"{result.short_usage_value:.2f}%"
                other_short = result.usage_families["other"]["short"].get("value")
                other_value = "-" if other_short is None else f"{other_short:.2f}%"
                print(
                    f"refreshed-usage: {result.account} gemini_5h={short_value} other_5h={other_value} "
                    f"reset_at={result.short_reset_at or '-'} buckets={result.bucket_count}"
                )
            return 0
        if args.command == "refresh-due":
            candidate = pick_due_refresh_account(paths)
            result = refresh_due_account(
                paths,
                agy_binary=args.agy_binary,
                warmup_timeout_seconds=args.warmup_timeout_seconds,
            )
            if result is None:
                payload = {"refreshed": False, "account": None, "reason": "no_due_account"}
                if args.json:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print("refresh-due: no due eligible account")
                return 0
            payload = {
                "refreshed": True,
                "account": result.account,
                "requested_account": candidate,
                "source_home": result.source_home,
                "project_id": result.project_id,
                "plan_type": result.plan_type,
                "prompt_credits_available": result.prompt_credits_available,
                "prompt_credits_monthly": result.prompt_credits_monthly,
                "short_usage_status": result.short_usage_status,
                "short_usage_value": result.short_usage_value,
                "short_reset_at": result.short_reset_at,
                "weekly_usage_status": result.weekly_usage_status,
                "weekly_usage_value": result.weekly_usage_value,
                "weekly_reset_at": result.weekly_reset_at,
                "usage_families": result.usage_families,
                "bucket_count": result.bucket_count,
            }
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                short_value = "-" if result.short_usage_value is None else f"{result.short_usage_value:.2f}%"
                other_short = result.usage_families["other"]["short"].get("value")
                other_value = "-" if other_short is None else f"{other_short:.2f}%"
                print(
                    f"refresh-due: {result.account} gemini_5h={short_value} other_5h={other_value} "
                    f"reset_at={result.short_reset_at or '-'} buckets={result.bucket_count}"
                )
            return 0
        if args.command == "models":
            payload = list_models(
                paths,
                args.name,
                agy_binary=args.agy_binary,
                timeout_seconds=args.timeout_seconds,
            )
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(f"account: {payload['account']}")
                for model in payload["models"]:
                    print(model["name"])
            return 0
        if args.command == "add":
            add_account(paths, args.name, args.source_dir)
            print(f"added: {args.name}")
            return 0
        if args.command == "import-current":
            import_current(paths, args.name, args.source_dir)
            print(f"imported-current: {args.name}")
            return 0
        if args.command == "login":
            name = args.name or prompt_nonempty("Account name")
            stored_name = run_login_with_prompt(paths, name, args.agy_binary, args.timeout_seconds)
            print(f"{'logged-in' if stored_name else 'cancelled'}: {stored_name or name}")
            return 0
        if args.command == "switch":
            previous = switch_account(paths, args.name)
            if previous:
                print(f"switched: {previous} -> {args.name}")
            else:
                print(f"switched: {args.name}")
            return 0
        if args.command == "activate":
            previous = switch_account(paths, args.name)
            if previous:
                print(f"activated: {previous} -> {args.name}")
            else:
                print(f"activated: {args.name}")
            return 0
        if args.command == "switch-next":
            target = switch_next(paths)
            print(f"switched-next: {target}")
            return 0
        if args.command == "rotate":
            target = switch_next(paths)
            if args.json:
                print(json.dumps({"active": target}, indent=2, sort_keys=True))
            else:
                print(f"rotated: {target}")
            return 0
        if args.command == "remove":
            if args.yes:
                payload = remove_account(paths, args.name)
            elif not sys.stdin.isatty():
                raise ValueError("Account removal requires confirmation; use --yes for non-interactive callers.")
            else:
                payload = _confirm_remove_account(paths, args.name)
            if payload is None:
                payload = {"account": args.name, "removed": False}
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            elif payload['removed']:
                print(f"removed: {args.name}; recovery: {payload['recovery_path']}")
            else:
                print("Removal cancelled.")
            return 0
        if args.command == "disable":
            set_enabled(paths, args.name, False)
            print(f"disabled: {args.name}")
            return 0
        if args.command == "enable":
            set_enabled(paths, args.name, True)
            print(f"enabled: {args.name}")
            return 0
        if args.command == "mark-bad":
            mark_bad(paths, args.name, args.reason, args.cooldown_minutes)
            print(f"marked-bad: {args.name}")
            return 0
        if args.command == "clear-bad":
            clear_bad(paths, args.name)
            print(f"cleared-bad: {args.name}")
            return 0
        if args.command == "set-live-dir":
            live_dir = Path(args.path).expanduser() if args.path else None
            set_live_dir(paths, live_dir)
            print(f"live-dir: {live_dir if live_dir else 'cleared'}")
            return 0
        if args.command == "rotate-after-failure":
            live_dir = Path(args.live_dir).expanduser() if args.live_dir else None
            result = rotate_after_failure(
                paths,
                reason=args.reason,
                cooldown_minutes=args.cooldown_minutes,
                live_dir=live_dir,
                force_switch=args.force_switch,
                trigger=args.trigger,
                request_id=args.request_id,
                required_family=args.family,
            )
            snapshot = get_status_snapshot(paths)
            if args.json:
                print(json.dumps({
                    "previous_active": result.previous_active,
                    "active": result.active,
                    "switched_to": result.switched_to,
                    "marked_bad": result.marked_bad,
                    "reason": result.reason,
                    "cooldown_minutes": result.cooldown_minutes,
                    "required_family": args.family,
                    "switch_mode": snapshot.get("switch_mode", "auto"),
                    "outcome": result.outcome,
                    "switch_runtime": snapshot.get("switch_runtime"),
                    "switch_history": snapshot.get("switch_history"),
                }, indent=2, sort_keys=True))
            else:
                if result.previous_active and result.switched_to:
                    print(f"rotated: {result.previous_active} -> {result.switched_to}")
                elif result.outcome == "already_switched":
                    print(f"already-switched: {result.active or '-'}")
                elif result.previous_active and get_status_snapshot(paths).get("switch_mode", "auto") == "manual":
                    print(f"marked-bad-manual-mode: {result.previous_active}")
                elif result.previous_active:
                    print(f"marked-bad-no-standby: {result.previous_active}")
                else:
                    print("no-active-account")
            return 0
        if args.command == "ack-restart":
            state = clear_restart_required(paths)
            if args.json:
                print(json.dumps({
                    "restart_required": bool(state.get("restart_required")),
                    "restart_armed_at": state.get("restart_armed_at"),
                    "restart_armed_account": state.get("restart_armed_account"),
                }, indent=2, sort_keys=True))
            else:
                print("restart-acknowledged")
            return 0
        if args.command == "watch":
            return watch_quota_logs(
                paths,
                follow=not args.once,
                once=args.once,
                from_start=args.from_start,
                poll_seconds=args.poll_seconds,
                rotate=not args.no_rotate,
                force_switch=args.force_switch,
                cooldown_minutes=args.cooldown_minutes,
                on_rotate=args.on_rotate,
                as_json=args.json,
            )
        if args.command == "update-meta":
            meta = update_account_runtime_metadata(
                paths,
                args.name,
                usage_status=args.usage_status,
                usage_value=args.usage_value,
                reset_at=args.reset_at,
                short_usage_status=args.short_usage_status,
                short_usage_value=args.short_usage_value,
                short_reset_at=args.short_reset_at,
                weekly_usage_status=args.weekly_usage_status,
                weekly_usage_value=args.weekly_usage_value,
                weekly_reset_at=args.weekly_reset_at,
                health_status=args.health_status,
                last_live_check_at=args.last_live_check_at,
                last_live_check_error=args.last_live_check_error,
                next_live_check_at=args.next_live_check_at,
                refresh_policy_seconds=args.refresh_policy_seconds,
            )
            if args.json:
                print(json.dumps(meta, indent=2, sort_keys=True))
            else:
                print(f"updated-meta: {args.name}")
            return 0
    except ValueError as e:
        parser.exit(2, f"error: {e}\n")
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130

    parser.exit(2, "error: unknown command\n")


if __name__ == "__main__":
    raise SystemExit(main())
