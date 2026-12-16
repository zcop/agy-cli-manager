from __future__ import annotations

import argparse
import curses
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, SimpleQueue

from agy_cli_manager import dashboard_dialog, dashboard_menu
from agy_cli_manager.manager import (
    _account_due_for_refresh,
    _pick_auto_refresh_target,
    _refresh_usage,
    OPTIONAL_FEATURES,
    get_features,
    update_features,
    require_feature,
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

RELAY_PERMISSIONS = """Run as your normal Linux user. The foreground relay needs Bubblewrap
and permission to create user and network namespaces. It uses a private
Unix socket under /tmp and a loopback port inside the frontend sandbox.
It stores session mappings under <root>/relay/. The frontend uses temporary
copies of conversations from the active account home.
The backend runs outside that sandbox with your file permissions in the
current directory. It uses the active saved account and can send prompts,
project context and attached images to Google. Prompts may be visible in
process arguments.
Backend permissions come from the saved profile. The relay rejects --mode
(including plan), --sandbox, --settings, --agent and permission overrides.
No service, firewall change, shell hook or sudo request is part of relay run."""


IDLE_CHATS = "Idle and finished chats wait for your next message."
TOOL_WARNING = "AGY may repeat an action. Recommended only for tasks safe to repeat."
TASK_TIMEOUT_HELP = "Limit work per prompt in seconds. Use 0 for no limit. The clock pauses for questions and approvals."
FOLLOW_UP_LABELS = {"queue": "Queue (recommended default)", "immediate": "Send immediately"}
FOLLOW_UP_RECOMMENDATION = "Leave unchecked (recommended)"
FOLLOW_UP_WARNING = "Immediate uses ACP for approvals. Resume manually after failover."
FOLLOW_UP_QUEUE = "Press Up to edit queued messages while AGY works."
FOLLOW_UP_IMMEDIATE = ("While AGY works, type to open Send now. Press Enter to send plain text. "
                       "AGY decides when to use it.")
FOLLOW_UP_HELP = ("Interactive chats only. Queue is the recommended default. "
                  "You can edit queued messages until the task ends. "
                  "Immediate sends plain text to the running task in this terminal. "
                  f"AGY decides when to use it. {FOLLOW_UP_WARNING}")
STREAM_DESCRIPTIONS = {
    "compact": "Compact shows replies and tool labels.",
    "chat": "Chat adds brief tool details like file names and hides diagnostics.",
    "full": "Full shows all updates and diagnostics.",
}
STREAM_CHOICES = tuple(STREAM_DESCRIPTIONS)
STREAM_WARNINGS = {
    "chat": "Tool details may be sensitive.",
    "full": "Full can expose sensitive tool inputs and outputs.",
}
STREAM_THINKING = "With --decisions, Chat and Full show thinking text when AGY sends it."
STREAM_HELP = (f"Interactive chats only. {STREAM_DESCRIPTIONS['compact']} "
               f"{STREAM_DESCRIPTIONS['chat']} {STREAM_WARNINGS['chat']} "
               f"{STREAM_DESCRIPTIONS['full']} {STREAM_WARNINGS['full']} "
               f"{STREAM_THINKING} Print and JSON output stay unchanged.")
RESUME_HELP = """After failover
  Manual resume      You decide when to resume an interrupted chat.
  Automatic resume   The relay sends 'continue' once to each eligible chat
                     interrupted by the quota limit or the account switch.

Idle and finished chats wait for your next message.
By default, automatic resume pauses for review if AGY started using tools.
Use --include-tool-work to include tasks such as running tests.
AGY may repeat an action. Choose this only for work that's safe to repeat.
Partial replies and pending approvals always wait for your review."""


def _resume_arguments(parser):
    parser.add_argument("--continuation", metavar="{manual,automatic}", type=_continuation_choice,
                        help="Choose how to resume chats interrupted by failover")
    parser.add_argument("--include-tool-work", action="store_true",
                        help="Enable automatic resume even if AGY started using tools")


def _continuation_choice(value: str) -> str:
    # Existing commands, stored settings and JSON keep their original meanings.
    if value in ("manual", "off"):
        return "off"
    if value in ("text", "before-reply-or-tools"):
        return "text"
    if value in ("tools", "including-tools"):
        return "tools"
    if value == "automatic":
        return value
    raise argparse.ArgumentTypeError(f"invalid choice {value!r}. Choose manual or automatic.")


def _resume_mode(args) -> str | None:
    if args.include_tool_work:
        if args.continuation in ("off", "text"):
            raise ValueError("--include-tool-work conflicts with this choice. Use --continuation automatic.")
        return "tools"
    return "text" if args.continuation == "automatic" else args.continuation


def _resume_details(mode: str) -> list[str]:
    if mode == "off":
        return ["Interrupted chats wait for you to resume them.", IDLE_CHATS]
    lines = ["Only chats interrupted by failover get a 'continue' prompt.", IDLE_CHATS]
    if mode == "tools":
        lines.extend([TOOL_WARNING, "For example, AGY may run the same tests again."])
    else:
        lines.append("If AGY already used a tool or started editing a file, it waits for you.")
    lines.append("Partial replies and pending approvals always wait for your review.")
    return lines


def _task_limit_label(seconds: int) -> str:
    if not seconds:
        return "Unlimited"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} h"
    if seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} s"


def _stream_details(stream: str) -> list[str]:
    lines = [STREAM_DESCRIPTIONS[stream]]
    if stream in STREAM_WARNINGS:
        lines.extend([STREAM_WARNINGS[stream], STREAM_THINKING])
    return lines


def build_parser() -> argparse.ArgumentParser:
    from agy_cli_manager.failover_setup import PRESETS, TIMING

    parser = argparse.ArgumentParser(prog="agy-cli-manager")
    parser.add_argument("--root", type=Path, default=default_root(), help="Manager root directory")

    sub = parser.add_subparsers(dest="command")

    setup = sub.add_parser(
        "setup", help="Choose a failover preset or customize switching and resume",
        description="Open guided setup in a terminal. --preset saves the choice for this manager root. "
                    "Add --preview to check the changes without saving. History sharing needs separate confirmation.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="\n".join(f"{name:<12} {description}" for name, description in PRESETS.items()))
    setup.add_argument("--preset", choices=tuple(PRESETS), help="Balanced is recommended for most users")
    setup.add_argument("--preview", action="store_true", help="Inspect a preset using local data only")
    setup.add_argument("--json", action="store_true", help="Print the plan and prerequisite checks as JSON")
    custom = setup.add_argument_group("Custom preset")
    custom.add_argument("--threshold", dest="threshold_percent", type=float, metavar="PERCENT",
                        help="Act at or below this percentage of remaining quota")
    custom.add_argument("--at-threshold", choices=tuple(TIMING), help="How to handle low quota")
    custom.add_argument("--on-exhaustion", choices=("notify", "switch"), help="How to handle a verified AGY quota error")
    _resume_arguments(custom)

    features = sub.add_parser("features", help="List or configure optional features")
    features.add_argument("action", nargs="?", choices=("list", "enable", "disable"), default="list")
    features.add_argument("names", nargs="*", metavar="FEATURE", help=", ".join(OPTIONAL_FEATURES))
    features.add_argument("--json", action="store_true")
    monitor = sub.add_parser("monitor", help="Manage background quota checks and log watching",
                             description="Run enabled checks as your own user. No relay or system service is required.")
    monitor.add_argument("action", nargs="?", choices=("start", "status", "stop"), default="status")
    monitor.add_argument("--json", action="store_true", help="Print monitor status and process ID")
    relay = sub.add_parser("relay", help="Optional chat relay (experimental)",
                           description=RELAY_PERMISSIONS, formatter_class=argparse.RawDescriptionHelpFormatter)
    relay_commands = relay.add_subparsers(dest="relay_command", required=True)
    for commands in (sub, relay_commands):
        share = commands.add_parser("share-history", help="Preview linking saved profiles to live AGY conversations")
        share.add_argument("--apply", action="store_true", help="Apply the previewed changes")
        share.add_argument("--detach", action="store_true", help="Remove managed links and leave chats in live storage")
        share.add_argument("--json", action="store_true")
    for command in ("status", "workers"):
        inspection = relay_commands.add_parser(command, help=f"Show current workspace relay {command}")
        inspection.add_argument("--json", action="store_true")
    sessions = relay_commands.add_parser("sessions", help="Inspect workspace turn checkpoints and pending requests")
    sessions.add_argument("--json", action="store_true")
    ack = relay_commands.add_parser("acknowledge", help="Release a reviewed uncertain turn without replaying it")
    ack.add_argument("request_id")
    ack.add_argument("--json", action="store_true")
    history = relay_commands.add_parser("history", help="List mapped workspace chats without copying history")
    history.add_argument("--json", action="store_true")
    forget = relay_commands.add_parser("forget-trust", help="Ask for frontend trust again in the current folder")
    forget.add_argument("--json", action="store_true")
    doctor = relay_commands.add_parser("doctor", help="Inspect prerequisites without starting the relay")
    doctor.add_argument("--json", action="store_true")
    startup = relay_commands.add_parser(
        "auto-start", help="Route agy through the running manager in interactive Bash",
        description="Enable adds a managed agy function to ~/.bashrc for new interactive Bash terminals. "
                    "Each chat uses the current folder and your active account. It can send context to Google. "
                    "Keep the dashboard or monitor running. No service or shell changes are made by default.")
    startup.add_argument("action", nargs="?", choices=("status", "enable", "disable"), default="status")
    startup.add_argument("--preview", action="store_true", help="Show the proposed change without editing ~/.bashrc")
    startup.add_argument("--json", action="store_true", help="Print routing and manager status as JSON")
    relay_settings = relay_commands.add_parser(
        "settings", help="Show or save defaults for new relay sessions",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=RESUME_HELP,
        description="Set defaults for future relay launches under this manager root.\n"
                    "Open sessions and graceful switch rules keep their current settings.")
    relay_settings.add_argument("--failover", choices=("on", "off"),
                                help="Switch on a verified AGY quota error (default off)")
    _resume_arguments(relay_settings)
    relay_settings.add_argument("--task-timeout-seconds", type=int, metavar="N", help=TASK_TIMEOUT_HELP)
    relay_settings.add_argument("--stream", choices=STREAM_CHOICES, help=STREAM_HELP)
    relay_settings.add_argument("--follow-up", choices=tuple(FOLLOW_UP_LABELS), help=FOLLOW_UP_HELP)
    relay_settings.add_argument("--reset", action="store_true", help="Restore defaults and turn off failover")
    relay_settings.add_argument("--json", action="store_true", help="Print saved defaults as JSON")
    graceful = relay_commands.add_parser(
        "graceful", help="Show or edit the graceful switch rule for all relay workspaces",
        description="Show or edit the relay rule using cached quota. A configured manager pool policy "
                    "takes precedence over --family, --window and --threshold.")
    graceful.add_argument("--mode", choices=("manual", "auto"), help="Request switches manually or automatically")
    graceful.add_argument("--family", choices=("gemini", "other"), help="Watch Gemini or Claude/GPT quota")
    graceful.add_argument("--window", choices=("either", "short", "weekly"), help="Short means five hours")
    graceful.add_argument("--threshold", dest="threshold_percent", type=float, metavar="N",
                          help="Match at or below this percentage remaining (0 to 100)")
    graceful.add_argument("--wait", choices=("hold", "idle", "immediate"),
                          help="Hold new prompts, accept them until idle, or interrupt busy chats in auto mode")
    graceful.add_argument("--preview", action="store_true", help="Show the proposed rule without saving it")
    graceful.add_argument("--json", action="store_true")
    relay_switch = relay_commands.add_parser("switch", help="Request a graceful switch across relay workspaces")
    relay_switch.add_argument("--cancel", action="store_true", help="Cancel a pending graceful switch")
    relay_switch.add_argument("--json", action="store_true")
    relay_run = relay_commands.add_parser(
        "run", help="Run a foreground relay session (Linux, Bubblewrap)", description=RELAY_PERMISSIONS,
        epilog=RESUME_HELP + "\nWith --decisions, you always resume manually.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    cancel = relay_commands.add_parser("cancel", help="Interrupt one busy relay request in this workspace")
    cancel.add_argument("request_id")
    approval = relay_commands.add_parser("confirm", help="Review a pending one-time backend permission")
    approval.add_argument("request_id")
    relay_run.add_argument("--titles", action="store_true", help="Remember frontend titles in local workspace history")
    relay_run.add_argument("--decisions", action="store_true",
                           help="Review tool requests in this terminal, answer questions and send inline PNG/JPEG images (experimental ACP)")
    relay_run.add_argument("--worker-idle-seconds", type=int, default=None,
                           help="Keep the backend warm between turns (default 300, 0 launches per turn)")
    relay_run.add_argument("--task-timeout-seconds", type=int, metavar="N",
                           help="Override the saved limit for this launch. " + TASK_TIMEOUT_HELP)
    relay_run.add_argument("--stream", choices=STREAM_CHOICES,
                           help="Override the saved chat stream for this launch. " + STREAM_HELP)
    relay_run.add_argument("--follow-up", choices=tuple(FOLLOW_UP_LABELS),
                           help="Override the saved follow-up setting for this launch. " + FOLLOW_UP_HELP)
    relay_run.add_argument("--failover", action=argparse.BooleanOptionalAction,
                           help="Override the saved failover setting for this launch (default off)")
    _resume_arguments(relay_run)
    relay_run.add_argument("agy_args", nargs=argparse.REMAINDER, help="Pass agy options after --")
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
    ensure_cmd.add_argument("--preview", action="store_true",
                            help="Show the decision from cached data without switching or changing cooldowns")
    ensure_cmd.add_argument("--force", action="store_true",
                            help="Allow a policy switch in manual mode or with a relay open. --preview stays read-only")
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
    refresh_usage = sub.add_parser("refresh-usage", help="Refresh agy quota pools and five-hour/weekly usage")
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
COLOR_POOL_BLUE = 12
COLOR_MENU = 13
COLOR_MENU_KEY = 14
COLOR_MENU_DISABLED = 15


def _init_dashboard_colors() -> None:
    if not curses.has_colors():
        return
    curses.start_color()
    try:
        curses.use_default_colors()
    except curses.error:
        pass
    bright = getattr(curses, "COLORS", 0) >= 16
    curses.init_pair(COLOR_MENU, 15 if bright else curses.COLOR_WHITE, curses.COLOR_BLUE)
    curses.init_pair(COLOR_MENU_KEY, 11 if bright else curses.COLOR_YELLOW, curses.COLOR_BLUE)
    gray = 250 if getattr(curses, "COLORS", 0) >= 256 else curses.COLOR_WHITE
    curses.init_pair(COLOR_MENU_DISABLED, gray, curses.COLOR_BLUE)
    if bright:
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
            COLOR_POOL_BLUE: 12,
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
    curses.init_pair(COLOR_POOL_BLUE, curses.COLOR_BLUE, -1)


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
    ordered = [
        "logged_out",
        "missing_auth",
        "refresh_failed",
        "stale",
        "cooldown",
        "disabled",
    ]
    parts = [f"{len(verification_accounts) - sum(problem_counts.values())} OK"]
    parts.extend(f"{problem_counts[key]} {key}" for key in ordered if key in problem_counts)
    parts.extend(f"{count} {key}" for key, count in problem_counts.items() if key not in ordered)
    return f"All accounts: {', '.join(parts)}", problem_counts


def _draw_segments(stdscr, y: int, segments: list[tuple[str, int]], *, x: int = 0) -> None:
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
    label_attr: int | None = None,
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
            (label_text, _severity_attr("label") if label_attr is None else label_attr),
            (separator, _severity_attr("label")),
            (value_text, value_attr),
        ],
        x=x,
    )


def _draw_dashboard_header(stdscr, snapshot, sort_label, interval, watch_label):
    """Reserve a predictable amount of space even for a long account name."""
    height, width = stdscr.getmaxyx()
    width -= 1
    active = snapshot.get("active") or "-"
    switch = f"Switch: {snapshot.get('switch_mode') or 'auto'}"
    count = f"Accounts: {len(snapshot['accounts'])}"
    prefix = "AGY CLI Manager   " if width >= 60 else "AGY  "
    if width >= 68:
        prefix += count + "   "
    prefix += "Active: "
    room = width - len(prefix) - len(switch) - 2
    if room > 0:
        _safe_addstr(stdscr, 0, 0, prefix, _color_attr(COLOR_HEADER, curses.A_BOLD))
        _safe_addstr(stdscr, 0, len(prefix), _clip_text(active, room), _severity_attr("active", bold=True))
    else:
        _safe_addstr(stdscr, 0, 0, "AGY", _color_attr(COLOR_HEADER, curses.A_BOLD))
    _safe_addstr(stdscr, 0, max(4, width - len(switch)), switch, _severity_attr("label", bold=True))

    if height < 17 and watch_label != "restart agy":
        return 1
    live = "auto" if snapshot["features"]["auto-refresh"] else "manual"
    fields = [f"Sort: {sort_label}", f"Redraw: {interval}s", f"Usage checks: {live}", f"Log watch: {watch_label}"]
    if watch_label == "restart agy":
        fields.insert(0, fields.pop())
    x = 0
    for field in fields:
        if x + len(field) <= width:
            color = "warn" if field.endswith("restart agy") else "muted"
            _safe_addstr(stdscr, 1, x, field, _severity_attr(color))
            x += len(field) + 3
    return 2


def _draw_action_bar(stdscr, y, menu):
    """Return the active tab's column for the dropdown, or zero on small screens."""
    width = stdscr.getmaxyx()[1] - 1
    anchor = 0
    bar = _color_attr(COLOR_MENU) or curses.A_REVERSE
    hotkey = (_color_attr(COLOR_MENU_KEY) or bar) | curses.A_BOLD
    _safe_addstr(stdscr, y, 0, " " * width, bar)
    for x, key, title, group in dashboard_menu.bar(width, menu):
        if menu and group == menu.group:
            anchor = x
            _safe_addstr(stdscr, y, x, key + title, curses.A_UNDERLINE | curses.A_BOLD)
        else:
            _draw_segments(stdscr, y, [(key, hotkey), (title, bar)], x=x)
    return anchor


def _draw_dropdown(stdscr, y, anchor, menu, snapshot, overview_top):
    """Paint an opaque menu last, leaving the dashboard's geometry unchanged."""
    height, width = stdscr.getmaxyx()
    geometry = dashboard_menu.dropdown_geometry(width, height, y, anchor, menu)
    if not geometry:
        return False
    x, inner, first, capacity = geometry
    title = dashboard_menu.GROUPS[menu.group][0]
    if menu.account and menu.group in (0, 1):
        title += " / " + menu.account
    normal = _color_attr(COLOR_MENU)
    hotkey = _color_attr(COLOR_MENU_KEY) | curses.A_BOLD
    border = normal | curses.A_BOLD
    heading = _clip_text(" " + title + " ", inner)
    _safe_addstr(stdscr, y, x, "+" + heading.ljust(inner, "-") + "+", border)
    account = snapshot["accounts"].get(menu.account)
    toggle = {
        "B": "Turn quota policy " + ("off" if snapshot["quota_policy"]["enabled"] else "on"),
        "W": "Use manual switching" if snapshot.get("switch_mode", "auto") == "auto" else "Use automatic switching",
        "5": "Disable relay..." if snapshot["features"]["relay"] else "Enable relay...",
    }
    if account:
        toggle["E"] = ("Disable" if account.get("enabled", True) else "Enable") + " account"
    unavailable = {}
    if account is None:
        unavailable.update(dict.fromkeys("AREMCDVUW", "Sign in or import an account first."))
    if not snapshot["features"]["relay"]:
        unavailable.update(dict.fromkeys("2L37", "Relay is disabled. Choose Enable relay below."))
    for i in range(first, first + capacity):
        key, label, _ = menu.items[i]
        selected = menu.row == i
        marker = "> " if selected else "  "
        text = marker + _fit_cell(toggle.get(key, label), inner - 5)
        attr = hotkey if key == "D" else normal
        if key in dashboard_menu.DISABLED or key in unavailable:
            attr = _color_attr(COLOR_MENU_DISABLED) | curses.A_DIM
        elif selected:
            attr = curses.A_REVERSE | curses.A_BOLD
        key_attr = attr if selected or key in unavailable or key in dashboard_menu.DISABLED else hotkey
        segments = [("|", border), (text, attr), (f" {key} ", key_attr), ("|", border)]
        _draw_segments(stdscr, y + 1 + i - first, segments, x=x)
    bottom = y + capacity + 1
    # Keep the help area a constant height while moving through the choices.
    if inner >= 34 and bottom + 3 < overview_top:
        shortcut, _, description = menu.items[menu.row]
        notes = textwrap.wrap(unavailable.get(shortcut, description), inner - 2)
        if bottom + 4 < overview_top:
            _safe_addstr(stdscr, bottom, x, "|" + "-" * inner + "|", normal)
            bottom += 1
        for line in range(3):
            note = notes[line] if line < len(notes) else ""
            _safe_addstr(stdscr, bottom + line, x, "| " + note.ljust(inner - 2) + " |", normal)
        bottom += 3
    progress = f" {menu.row + 1}/{len(menu.items)} " if capacity < len(menu.items) else ""
    _safe_addstr(stdscr, bottom, x, "+" + progress.rjust(inner, "-") + "+", border)
    return True


def _draw_quick_actions(stdscr, y, has_accounts, relay_enabled):
    width = stdscr.getmaxyx()[1] - 1
    actions = [("Enter", "Activate"), ("U", "Refresh usage"), ("V", "Pools")] if has_accounts else [
        ("N", "Sign in"), ("I", "Import profile")]
    actions.append(("1", "Setup"))
    if relay_enabled:
        actions.append(("2", "Start chat"))
    actions.append(("?", "Preview Switch"))
    x = 0
    targets = {}
    for key, label in actions:
        shortcut = f"{key} "
        if x + len(shortcut) + len(label) <= width:
            _draw_segments(stdscr, y, [(shortcut, _severity_attr("info", bold=True)),
                                       (label, _severity_attr("muted"))], x=x)
            targets[10 if key == "Enter" else ord(key)] = range(x, x + len(shortcut) + len(label))
            x += len(shortcut) + len(label) + 3
    return targets


def _draw_legend(stdscr, y, title):
    width = stdscr.getmaxyx()[1] - 1
    legend = [("> selected", "selected"), ("* active", "active"), ("ready", "good"),
              ("expiring", "warn"), ("failed", "bad")]
    for size in (5, 2):
        x = width - sum(len(label) + 2 for label, _ in legend[:size]) + 2
        if x >= len(title) + 3:
            for label, color in legend[:size]:
                _safe_addstr(stdscr, y, x, label, _severity_attr(color))
                x += len(label) + 2
            break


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


def _overview_layout(height: int, width: int, header_y: int, count: int, page: int = 0,
                     *, account_count: int | None = None) -> dict:
    available = max(0, height - header_y - 6)
    # Give the list at least 60% of the body. Keep the account and both
    # quota rows together on short screens when there is room for them.
    room = min(available // 2, max(3, available * 2 // 5))
    if account_count == 0:
        room = min(count, available)
    columns = 1
    if room and count > room and width >= 110:
        columns = 3 if width >= 180 and count > 2 * room else 2
    detail_rows = min((count + columns - 1) // columns, room)
    list_rows = max(0, height - header_y - detail_rows - 6)
    capacity = detail_rows * columns
    pages = max(1, (count + capacity - 1) // capacity) if capacity else 1
    page = max(0, min(page, pages - 1))
    return {"columns": columns, "rows": detail_rows, "capacity": capacity,
            "page": page, "pages": pages, "start": page * capacity,
            "top": height - 3 - detail_rows, "list_rows": list_rows}


def _pool_color(index: int) -> int:
    # Keep identity separate from red/yellow/green quota health.
    return _color_attr((COLOR_ACTIVE, COLOR_SECTION, COLOR_POOL_BLUE)[index % 3], curses.A_BOLD)


def _table_pools(snapshot: dict) -> list[str]:
    policy = snapshot["quota_policy"]
    if policy["configured"] and policy["pools"]:
        return sorted(policy["pools"], key=lambda p: (p != "Gemini Models", p))
    return ["Gemini Models"]


def _account_table_layout(width: int, pools: list[str]) -> list[dict]:
    layout = _base_table_layout(width)
    usage = next(i for i, col in enumerate(layout) if col["key"] == "usage")
    titles = {"Gemini Models": "Gemini", "Claude and GPT models": "Claude/GPT"}
    if len(pools) == 1:
        col = layout[usage]
        col["pool"] = pools[0]
        if pools[0] != "Gemini Models":
            col["title"] = titles.get(pools[0], pools[0])
        return layout

    # Replace usage and reset with contiguous [5h/wk] groups. Keep the
    # name and state visible, even if more pools are configured than fit.
    del layout[usage:usage + 2]
    def space():
        return width - 1 - sum(col["width"] + 2 for col in layout)

    for key in ("error", "fail", "next", "issue"):
        if space() >= len(pools) * 11:
            break
        layout = [col for col in layout if col["key"] != key]
    layout[1]["width"] = max(8, layout[1]["width"] - max(0, 11 * len(pools) - space()))
    visible = max(1, min(len(pools), space() // 11))
    insert = next(i for i, col in enumerate(layout) if col["key"] == "state") + 1
    if any(col["key"] == "issue" for col in layout):
        insert += 1
    layout[insert:insert] = [
        {"key": "usage", "pool": pool, "title": titles.get(pool, pool), "width": 11,
         "index": i, "align": "center"}
        for i, pool in enumerate(pools[:visible])
    ]
    return layout


def _base_table_layout(width: int) -> list[dict[str, str | int]]:
    if width >= 116:
        return [
            {"key": "marker", "title": "Sel", "width": 4, "align": "right"},
            {"key": "name", "title": "Name", "width": 30},
            {"key": "state", "title": "State", "width": 11},
            {"key": "issue", "title": "Issue", "width": 7},
            {"key": "usage", "title": "Gemini 5h/wk", "width": 12},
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
            {"key": "usage", "title": "Gem 5h/wk", "width": 11},
            {"key": "reset", "title": "Reset In", "width": 10},
            {"key": "next", "title": "Next", "width": 8},
            {"key": "fail", "title": "Fail", "width": 4, "align": "right"},
        ]
    return [
        {"key": "marker", "title": "Sel", "width": 4, "align": "right"},
        {"key": "name", "title": "Name", "width": 22},
        {"key": "state", "title": "State", "width": 8},
        {"key": "issue", "title": "Issue", "width": 6},
        {"key": "usage", "title": "Gem 5h/wk", "width": 9},
        {"key": "reset", "title": "Reset", "width": 8},
        {"key": "next", "title": "Next", "width": 7},
    ]


def _draw_account_table_header(stdscr, y: int, layout: list[dict[str, str | int]]) -> None:
    segments: list[tuple[str, int]] = []
    for idx, col in enumerate(layout):
        if idx and not col.get("index"):
            segments.append(("  ", 0))
        attr = (_pool_color(col["index"]) if "index" in col else _color_attr(COLOR_SECTION, curses.A_BOLD))
        segments.append(
            (
                _fit_cell(str(col["title"]), int(col["width"]), str(col.get("align") or "left")),
                attr | curses.A_UNDERLINE,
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
    policy: dict,
) -> None:
    state = meta.get("status", "standby")
    marker = ">" if selected else ("*" if state == "active" else ".")
    values = {
        "marker": marker,
        "name": name,
        "state": state,
        "issue": _problem_badge(problem_status),
        "next": _format_next_refresh(meta, now_dt),
        "fail": str(int(meta.get("fail_count", 0) or 0)),
        "error": _format_last_error(meta),
    }
    fail_count = int(meta.get("fail_count", 0) or 0)
    segments: list[tuple[str, int]] = []
    for idx, col in enumerate(layout):
        if idx and not col.get("index"):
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
            windows = _pool_windows(meta, col["pool"])
            display = {"usage_windows": windows}
            if "index" in col:
                segments.extend(_pool_segments(meta, windows, col["index"], policy, now_dt, selected))
                continue
            values["usage"] = _format_usage(display)
            values["reset"] = _format_countdown(display, now_dt)
            attr = _usage_attr(display, selected)
        elif key == "reset":
            attr = _reset_attr(display, now_dt, selected)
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


def _start_usage_refresh_worker(paths, name: str, result_queue: SimpleQueue, *, manual=False) -> threading.Thread:
    def _worker() -> None:
        try:
            result = _refresh_usage(paths, name, scheduled=not manual)
            result_queue.put({"account": name, "ok": True, "skipped": result is None})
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
    if not meta.get("enabled", True) or meta.get("status") in {"disabled", "cooldown"}:
        return "-"
    if _account_due_for_refresh(meta, now):
        return "due"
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


def _pool_windows(meta: dict, pool: str) -> dict:
    pools = meta.get("quota_pools") or {}
    family = {"Gemini Models": "gemini", "Claude and GPT models": "other"}.get(pool)
    if not pools and family:
        return _family_usage_windows(meta, family)
    windows = {}
    for limit in pools.get(pool, []):
        key = {"5h": "short", "weekly": "weekly"}.get(limit.get("window"))
        if not limit.get("window"):
            label = limit.get("label", "").lower()
            key = "short" if "five hour" in label else "weekly" if "weekly" in label else None
        if key:
            windows[key] = {"value": limit.get("remaining_percent"), "reset_at": limit.get("reset_at")}
    return windows


def _pool_segments(meta, windows, index, policy, now, selected):
    color = _pool_color(index)
    checked = _parse_iso_timestamp(meta.get("quota_pools_refreshed_at"))
    fresh = checked is not None and 0 <= (now - checked).total_seconds() <= policy["max_age_seconds"]
    limits = []
    for key in ("short", "weekly"):
        window = windows.get(key, {})
        value = window.get("value")
        reset = _parse_iso_timestamp(window.get("reset_at"))
        severity = "muted"
        if fresh and reset and reset > now and value is not None:
            severity = "bad" if value <= policy["threshold_percent"] else "warn" if value <= 35 else "good"
        limits.append((_format_usage_value(window), _severity_attr(severity, selected)))
    pieces = [("[", color), limits[0], ("/", color), limits[1], ("]", color)]
    padding = 11 - sum(len(text) for text, _ in pieces)
    return [(" " * (padding // 2), 0), *pieces, (" " * (padding - padding // 2), 0)]


def _overview_quotas(meta: dict, now: datetime, max_age: float, selected_pools=()) -> list[tuple[str, str]]:
    """Use the same two summary rows regardless of account state or cache format."""
    pools = meta.get("quota_pools") or {}
    checked = _parse_iso_timestamp(meta.get("quota_pools_refreshed_at") if pools else meta.get("last_live_check_at"))
    stale = checked is None or not 0 <= (now - checked).total_seconds() <= max_age
    rows = []
    for pool in dict.fromkeys([*selected_pools, "Gemini Models", "Claude and GPT models"]):
        windows = _pool_windows(meta, pool)
        short, weekly = windows.get("short", {}), windows.get("weekly", {})
        summary = f"5h {_format_usage_value(short)} | wk {_format_usage_value(weekly)}"
        resets = [_parse_iso_timestamp(w.get("reset_at")) for w in (short, weekly) if w.get("value") is not None]
        if not resets:
            summary += " (no data)"
        elif stale or any(reset and reset <= now for reset in resets):
            summary += " (stale)"
        elif None in resets:
            summary += " (reset ?)"
        rows.append((pool, summary))
    return rows


def _format_usage_value(window: dict) -> str:
    if not isinstance(window, dict):
        return "-"
    value = window.get("value")
    status = window.get("status") or "unknown"
    if isinstance(value, (int, float)):
        if 0 < value < 1:
            return "<1%"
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
    enabled = "ON" if policy["enabled"] else "OFF"
    if not policy["configured"]:
        return f"{enabled} | Gemini family | F choose pools"
    return f"{enabled} | {policy['match'].upper()} of {len(policy['pools'])} checked | <= {policy['threshold_percent']:g}%"


def _failover_preview_lines(result: dict) -> list[str]:
    """Render the same cached decision in the CLI and the dashboard."""
    action = {
        "stay": "Keep the current selection",
        "warn": "Warn and wait for a manual switch",
        "switch": "Switch accounts",
        "blocked": "Switch blocked",
        "await_relay": "Wait for relay coordination",
    }[result["action"]]
    lines = ["Failover preview | Cached data only | No changes", action,
             f"Active account  {result['active'] or '(none)'}"]
    if result["candidate"]:
        lines.append(f"Candidate       {result['candidate']}")
    if result.get("mark_bad"):
        if not result["candidate"]:
            lines.append("Would clear the active selection.")
        if result["cooldown_minutes"]:
            scope = result["required_family"] or "whole account"
            lines.append(f"Cooldown        {result['cooldown_minutes']} min ({scope})")
    reason = result["reason"].replace("_", " ")
    if result["low_readings"] and result["reason"].endswith("quota_exhausted"):
        reason = "quota threshold reached"
    lines.append(f"Reason          {reason}")
    if result["blocked_reason"]:
        lines.append(f"Blocked by      {result['blocked_reason'].replace('_', ' ')}")
    if result["reset_at"]:
        lines.append(f"Known reset     {result['reset_at']}")
    lines.append(f"Policy source   {result['source']}")
    if "threshold_percent" in result:
        match = f"{result['match'].upper()} | " if result.get("match") else ""
        lines.append(f"Threshold       {match}{result['threshold_percent']:g}% remaining")
    if result["required_family"]:
        lines.append(f"Family          {result['required_family']}")
    for pool, row in result["low_readings"].items():
        window = f" ({row['window']})" if row.get("window") else ""
        lines.append(f"{pool}{window} | {row['remaining_percent']:g}% remaining")
    # Account and pool labels must not inject terminal controls.
    return ["".join(ch if ch.isprintable() else " " for ch in line) for line in lines]


def _failover_preview_dashboard(stdscr, paths) -> None:
    from agy_cli_manager.manager import preview_failover

    # Take one snapshot per keypress. Redraws and scrolling never re-evaluate.
    lines = _failover_preview_lines(preview_failover(paths))
    offset = 0
    while True:
        height, width = stdscr.getmaxyx()
        body = [part for line in lines[1:] for part in textwrap.wrap(line, max(1, width - 1))]
        page = max(1, height - 3)
        offset = max(0, min(offset, len(body) - page))
        stdscr.erase()
        _safe_addstr(stdscr, 0, 0, lines[0], _color_attr(COLOR_SECTION, curses.A_BOLD))
        for row, line in enumerate(body[offset:offset + page], 2):
            _safe_addstr(stdscr, row, 0, line)
        _safe_addstr(stdscr, height - 1, 0, "Up/Down scroll | Esc back")
        stdscr.refresh()
        key = stdscr.getch()
        if key in (27, ord("?"), ord("q"), ord("Q")):
            return
        if key in (curses.KEY_DOWN, ord("j")):
            offset += 1
        elif key in (curses.KEY_UP, ord("k")):
            offset -= 1
        elif key == -1:
            time.sleep(0.1)


def _feature_dashboard(stdscr, paths) -> str:
    original = get_features(paths)
    draft = original.copy()
    names = list(OPTIONAL_FEATURES)
    selected = 0
    while True:
        stdscr.erase()
        height, _ = stdscr.getmaxyx()
        _safe_addstr(stdscr, 0, 0, "Features | Account management is always on")
        for index, name in enumerate(names):
            mark = ">" if index == selected else " "
            _safe_addstr(stdscr, index + 2, 0,
                         f"{mark} [{'x' if draft[name] else ' '}] {name:<14} {OPTIONAL_FEATURES[name]}")
        if not draft["dashboard"]:
            _safe_addstr(stdscr, 7, 0, "Saving closes this dashboard. Restore with agy-cli-manager features enable dashboard")
        footer = "S save | Esc cancel | Space toggle | Up/Down select"
        _safe_addstr(stdscr, height - 1, 0, footer)
        stdscr.refresh()
        key = stdscr.getch()
        if key == curses.KEY_MOUSE:
            point = dashboard_dialog.click()
            if not point:
                continue
            x, y = point
            if y == height - 1:
                key = dashboard_dialog.footer_key(footer, x)
            elif 2 <= y < 2 + len(names):
                selected, key = y - 2, ord(" ")
            else:
                continue
        if key in (27, ord("q"), ord("Q")):
            return "Feature changes cancelled."
        if key in (curses.KEY_DOWN, ord("j")):
            selected = min(len(names) - 1, selected + 1)
        elif key in (curses.KEY_UP, ord("k")):
            selected = max(0, selected - 1)
        elif key == ord(" "):
            name = names[selected]
            draft[name] = not draft[name]
        elif key in (ord("s"), ord("S")):
            changes = {name: draft[name] for name in names if draft[name] != original[name]}
            if changes:
                update_features(paths, changes)
            return "Feature settings saved."
        elif key == -1:
            time.sleep(0.1)


def _setup_command(paths, args):
    from agy_cli_manager import failover_setup as setup

    changes = {key: getattr(args, key) for key in ("threshold_percent", "at_threshold", "on_exhaustion")
               if getattr(args, key) is not None}
    mode = _resume_mode(args)
    if mode is not None:
        changes.update(resume="manual" if mode == "off" else "automatic", include_tool_work=mode == "tools")
    if changes and args.preset != "custom":
        raise ValueError("Use --preset custom for individual choices.")
    if not args.preset and not args.json and not args.preview and sys.stdin.isatty() and sys.stdout.isatty():
        if paths.state_file.exists():
            require_feature(load_state(paths), "dashboard")
        print(curses.wrapper(_setup_dashboard, paths, standalone=True))
        return 0
    apply = bool(args.preset) and not args.preview
    if apply and args.preset == "custom" and not changes:
        raise ValueError("Choose custom settings, or use setup without arguments for the guided menu.")
    result = setup.configure(paths, args.preset or "balanced", apply=apply, **changes)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if not args.preset:
            for name, description in setup.PRESETS.items():
                print(f"{name.title():<12} {description}")
            print("Use agy-cli-manager setup --preset NAME to save a choice.\n")
        status = "Applied" if result["applied"] else "Cannot apply" if apply else "Preview"
        print(f"{status} | {result['preset'].title()}")
        print("\n".join(setup.summary(result, shutil.get_terminal_size().columns)))
        if not result["applied"]:
            print("No changes saved.")
    return 1 if apply and not result["applied"] else 0


def _shared_history_dashboard(stdscr, paths):
    """Preview the manager's history links before asking for explicit consent."""
    from agy_cli_manager import manager, profile_history

    def preview(state):
        plan = profile_history.share_history_locked(paths, state)
        if state.get("shared_conversations") and not plan["resuming"] and not plan["links_needed"]:
            plan = profile_history.share_history_locked(paths, state, detach=True)
        return plan, sorted(state["accounts"])

    try:
        if not paths.state_file.exists() or not load_state(paths)["accounts"]:
            raise ValueError("Sign in or import an account from the Accounts menu first.")
        with manager.manager_lock(paths):
            plan, accounts = preview(load_state(paths))
        detach = plan.get("detach", False)
        if detach:
            action = "Unlink"
            rows = [("Shared history is enabled.", "good"),
                    ("Unlinking stops cross-account resume. Conversations stay in the shared folder.", "warn"),
                    ("Private histories are not restored automatically.", "info")]
        else:
            action = "Resume" if plan["resuming"] else "Share"
            rows = [("Resume interrupted sharing?" if plan["resuming"] else "Share chat history?", "label"),
                    ("All saved accounts, including future ones, can read and change these chats.", "warn"),
                    ("Resuming a chat may send earlier messages to Google under another account.", "warn"),
                    (f"Chats to copy    {plan['chats_to_copy']}", "info")]
        rows.extend([(f"Saved profiles   {len(accounts)}", "info"),
                     (f"Shared folder    {plan['directory']}", "info"),
                     ("Close AGY and relay chats before continuing.", "label"),
                     ("History changes take effect immediately, even if you cancel failover setup.", "info")])
        if not dashboard_dialog.show(stdscr, "Shared chat history", rows, _severity_attr,
                                     action=action, cancel_first=True):
            return
        stdscr.erase()
        _safe_addstr(stdscr, 0, 0, "Updating chat history. Please wait.")
        stdscr.refresh()
        with manager.manager_lock(paths):
            state = load_state(paths)
            if preview(state) != (plan, accounts):
                raise ValueError("Profiles or history changed. Review the new preview before continuing.")
            result = profile_history.share_history_locked(paths, state, apply=True, detach=detach)
        rows = [("History links removed." if detach else "Shared history enabled.", "good")]
        if result["backup"]:
            rows.append(("Keep the backup of your original conversations.", "label"))
            rows.append((result["backup"], "info"))
    except (ValueError, OSError) as exc:
        rows = [(str(exc), "bad")]
    dashboard_dialog.show(stdscr, "Shared chat history", rows, _severity_attr)


@dashboard_dialog.mouse_support()
def _setup_dashboard(stdscr, paths, *, standalone=False):
    """Guide the user from a preset through an optional draft to an explicit save."""
    from agy_cli_manager import failover_setup as setup

    guidance = {
        setup.ACCOUNT_SETUP: "In the dashboard, open Accounts to sign in and activate a profile.",
        setup.POOL_SETUP: "Open Quota > Edit quota policy and select at least one pool.",
        setup.RELAY_SETUP: "Open Relay > Enable relay to use automatic failover.",
        setup.HISTORY_SETUP: "Press H to review shared chat history. All linked profiles can read these chats.",
        setup.HISTORY_CHECK: "Press H to check the active profile's shared history.",
        setup.RESUME: "Press H to resume the interrupted history update.",
    }
    history_issues = {setup.HISTORY_SETUP, setup.HISTORY_CHECK, setup.RESUME}
    if standalone:
        _init_dashboard_colors()
        curses.curs_set(0)
        stdscr.keypad(True)
    presets = tuple(setup.PRESETS)
    index = presets.index("balanced")
    page = "choose"
    row = offset = 0
    changes = {}
    while True:
        height, width = stdscr.getmaxyx()
        stdscr.erase()
        title = "Failover setup"
        lines = []
        preset = presets[index]
        if page == "choose":
            footer = "Enter review | Esc cancel | Up/Down choose"
            lines.append(("How should the manager handle low quota?", "info"))
            for i, (name, detail) in enumerate(setup.PRESETS.items()):
                label = name.title() + (" (recommended)" if name == "balanced" else "")
                lines.append((("> " if i == index else "  ") + label, "selected" if i == index else "label"))
                lines.append(("    " + detail, "muted"))
        elif page == "custom":
            title += " | Custom"
            footer = "Enter review | Esc back | Left/Right change | Up/Down select"
            values = [
                ("Quota remaining", f"{changes['threshold_percent']:g}%"),
                ("At threshold", setup.TIMING[changes["at_threshold"]]),
                ("Verified quota error", "Switch immediately" if changes["on_exhaustion"] == "switch" else "Notify me"),
            ]
            if changes["on_exhaustion"] == "switch":
                values.append(("After failover", changes["resume"].title() + " resume"))
                if changes["resume"] == "automatic":
                    values.append(("Include tasks that used tools", "Yes" if changes["include_tool_work"] else "No"))
            for i, (name, value) in enumerate(values):
                lines.append((f"{'>' if i == row else ' '} {name:<30} {value}", "selected" if i == row else "info"))
            lines.append(("", "muted"))
            lines.append(("Idle chats wait for your next message.", "muted"))
            if changes["include_tool_work"]:
                lines.append((TOOL_WARNING, "warn"))
        else:
            title += " | Review " + preset.title()
            footer = "Esc back"
            if result["blockers"]:
                title = "Setup incomplete | " + preset.title()
                if history_issues.intersection(result["blockers"]):
                    footer += " | H shared history"
            else:
                footer = "S save settings | " + footer

        capacity = max(1, height - 3)
        if page == "review":
            display = dict(result, blockers=[guidance.get(issue, issue) for issue in result["blockers"]])
            body = list(setup.review_lines(display, width - 1))
            if len(body) > capacity:
                footer += " | Up/Down scroll"
        else:
            body, source_rows = [], []
            for position, (line, style) in enumerate(lines):
                for part in textwrap.wrap(line, max(1, width - 1), break_on_hyphens=False) or [""]:
                    body.append(("", part, style))
                    source_rows.append(position)
            cursor = next(i for i, (_, _, style) in enumerate(body) if style == "selected")
            offset = max(0, min(cursor, max(offset, cursor + 1 - capacity)))
        offset = max(0, min(offset, len(body) - capacity))
        if len(body) > capacity:
            title += f" | {offset + 1}-{offset + capacity}/{len(body)}"
        _safe_addstr(stdscr, 0, 0, title, _color_attr(COLOR_SECTION, curses.A_BOLD))
        for y, (prefix, line, style) in enumerate(body[offset:offset + capacity], 2):
            if prefix:
                heading = style if style in ("bad", "warn") else "label"
                attr = _severity_attr(heading, bold=True)
                if y == 2 and offset and not prefix.strip(" |"):
                    # Keep the heading visible above a note that starts offscreen.
                    for previous, _, _ in reversed(body[:offset]):
                        if previous.strip(" |"):
                            _safe_addstr(stdscr, 1, 0, previous.strip(" |"), attr)
                            break
                _safe_addstr(stdscr, y, 0, prefix, attr)
            _safe_addstr(stdscr, y, len(prefix), line, _severity_attr(style))
        _safe_addstr(stdscr, height - 1, 0, footer, _color_attr(COLOR_ACTIONS, curses.A_BOLD))
        stdscr.refresh()
        key = stdscr.getch()
        if key == curses.KEY_MOUSE:
            point = dashboard_dialog.click()
            if not point:
                continue
            x, y = point
            if y == height - 1:
                key = dashboard_dialog.footer_key(footer, x)
            elif page != "review" and 2 <= y < 2 + min(capacity, len(body) - offset):
                position = source_rows[offset + y - 2]
                if page == "choose" and position:
                    index = (position - 1) // 2
                    preset, key = presets[index], 10
                elif page == "custom" and position < len(values):
                    row, key = position, ord(" ")
                else:
                    continue
            else:
                continue
        if key == -1:
            time.sleep(.1)
            continue
        if key in (27, ord("q"), ord("Q")):
            if page == "choose" or key != 27:
                return "Setup cancelled. No failover preset saved."
            page = "custom" if page == "review" and preset == "custom" else "choose"
            offset = 0
            continue
        if key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j")):
            step = -1 if key in (curses.KEY_UP, ord("k")) else 1
            if page == "choose":
                index = max(0, min(index + step, len(presets) - 1))
            elif page == "custom":
                row = max(0, min(row + step, len(values) - 1))
            else:
                offset += step
        elif page == "custom" and key in (curses.KEY_LEFT, curses.KEY_RIGHT, ord(" "), ord("+"), ord("-")):
            direction = -1 if key in (curses.KEY_LEFT, ord("-")) else 1
            if row == 0:
                changes["threshold_percent"] = max(0, min(100, changes["threshold_percent"] + direction))
            elif row == 1:
                choices = tuple(setup.TIMING)
                pos = choices.index(changes["at_threshold"])
                changes["at_threshold"] = choices[(pos + direction) % len(choices)]
            elif row == 2:
                switch = changes["on_exhaustion"] == "notify"
                changes["on_exhaustion"] = "switch" if switch else "notify"
                changes["resume"] = "automatic" if switch else "manual"
                changes["include_tool_work"] = False
            elif row == 3:
                changes["resume"] = "manual" if changes["resume"] == "automatic" else "automatic"
                changes["include_tool_work"] = False
            else:
                changes["include_tool_work"] = not changes["include_tool_work"]
        elif page != "review" and key in (10, 13, curses.KEY_ENTER):
            offset = 0
            if page == "choose":
                changes = {}
                if preset == "custom":
                    changes = setup.configure(paths, preset)["settings"]
                    page, row = "custom", 0
                    continue
            result = setup.configure(paths, preset, **changes)
            page = "review"
        elif page == "review" and key in (ord("h"), ord("H")) and history_issues.intersection(result["blockers"]):
            _shared_history_dashboard(stdscr, paths)
            result = setup.configure(paths, preset, **changes)
            offset = 0
        elif page == "review" and key in (ord("s"), ord("S")) and not result["blockers"]:
            result = setup.configure(paths, preset, apply=True, expected=result, **changes)
            if result["applied"]:
                message = f"{preset.title()} failover settings saved."
                return message + (" Start a new relay to use all changes." if result["relay"] else "")


def _startup_info(result):
    if not result["enabled"]:
        return "Off. Bash uses your ordinary agy command."
    if not result["current_install"]:
        return "Another installation handles agy. Disable it first to use this one."
    if not result["relay_enabled"]:
        return "Paused. Enable the relay to use agy in Bash."
    if not result["ready"]:
        return "Waiting for the dashboard or background monitor."
    return "On. Run agy in a new Bash terminal to open a relay chat."


def _startup_change(action):
    if action == "enable":
        return [
            ("Add an agy function to ~/.bashrc for new interactive Bash terminals.", "label"),
            ("Open the dashboard or start the monitor. Use Ctrl+D in the dashboard to leave it running.", "info"),
            ("Run agy in a trusted folder. The relay uses your active account and can send project context to Google.", "info"),
            ("If the manager stops, new chats are blocked. Restart the manager and try again.", "warn"),
            ("The original AGY executable and scripts are unchanged.", "muted"),
        ]
    return [
        ("Remove the manager's agy function from ~/.bashrc.", "label"),
        ("New Bash terminals will run AGY directly, outside the relay.", "warn"),
        ("Open chats and your saved failover settings stay unchanged.", "info"),
    ]


def _startup_dashboard(stdscr, paths):
    from agy_cli_manager.relay import autostart

    result = autostart.configure(paths)
    action = "disable" if result["enabled"] else "enable"
    rows = [(_startup_info(result), "info"), ("", "muted")]
    if not result["enabled"] and not result["relay_enabled"]:
        rows.append(("Choose Enable relay in the Relay menu first.", "warn"))
        dashboard_dialog.show(stdscr, "Automatic startup", rows, _severity_attr)
        return ""
    if not dashboard_dialog.show(stdscr, "Automatic startup", rows + _startup_change(action),
                                 _severity_attr, action=action.title(), cancel_first=True):
        return "Automatic startup unchanged."
    result = autostart.configure(paths, action)
    dashboard_dialog.show(stdscr, "Automatic startup", [
        (_startup_info(result), "good"),
        ("Open a new Bash terminal for the change to take effect.", "info"),
    ], _severity_attr)
    return ""


def _dashboard_relay_action(stdscr, paths, key) -> str:
    """Run relay actions in the current workspace, using the CLI's saved defaults."""
    if key == ord("6"):
        return _startup_dashboard(stdscr, paths)
    from agy_cli_manager import dashboard_relay

    if key == ord("5"):
        enabled = get_features(paths)["relay"]
        action = "Disable" if enabled else "Enable"
        rows = ([("Disabling the relay stops idle workers and cancels any queued switch.", "warn"),
                 ("Shared history and standalone switching settings stay in place.", "info")]
                if enabled else
                [("Allow relay chats for all accounts in this manager.", "info"),
                 ("Start a chat from the Relay menu whenever you need one.", "info")])
        if enabled:
            rows.append(("If automatic startup is on, Bash will block new chats. Turn it off to restore direct AGY.", "warn"))
        if not dashboard_dialog.show(stdscr, f"{action} relay?", rows, _severity_attr,
                                     action=action, cancel_first=enabled):
            return "Relay settings unchanged."
        update_features(paths, {"relay": not enabled})
        return "Relay disabled." if enabled else "Relay enabled. Choose Start AGY with relay to open a chat."

    state = load_state(paths)
    if key != ord("4"):
        require_feature(state, "relay")
    if key == ord("7"):
        from agy_cli_manager import dashboard_approvals

        return dashboard_approvals.show(stdscr, paths, _severity_attr)
    if key in (ord("3"), ord("4")):
        if key == ord("3"):
            title, view = "Active relay sessions", dashboard_relay.sessions
        else:
            title, view = "Relay requirements", dashboard_relay.requirements
        dashboard_dialog.show(stdscr, title, view(paths), _severity_attr, refresh=lambda: view(paths))
        return ""

    from agy_cli_manager.relay import server, settings

    values = settings.get_settings(state)
    active = state.get("active")
    stream = values.get("stream", settings.DEFAULT_STREAM)
    follow_up = values.get("follow_up", settings.DEFAULT_FOLLOW_UP)
    rows = [
        ("Project folder   " + str(Path.cwd()), "label"),
        ("Active account   " + active, "active") if active else
        ("No active account. Use Accounts to sign in or activate a profile before sending prompts.", "warn"),
        ("Follow-ups       " + FOLLOW_UP_LABELS[follow_up], "info"),
    ]
    if follow_up == "immediate":
        rows.append((FOLLOW_UP_WARNING, "warn"))
    rows.extend([
        ("Quota failover   " + ("On, requires an eligible standby" if values["failover"] else "Off"), "info"),
        ("Task time limit  " + _task_limit_label(values.get("task_timeout_seconds", 0)), "info"),
        ("Chat stream      " + stream.capitalize(), "info"),
        ("", "muted"),
    ])
    if stream in STREAM_WARNINGS:
        rows.append((STREAM_WARNINGS[stream], "warn"))
    if follow_up == "immediate":
        rows.append((FOLLOW_UP_IMMEDIATE, "info"))
    rows.extend([
        ("Use a trusted folder. AGY can run tools, edit files and send project context to Google.", "warn"),
        ("Enter /quit in AGY to return to this dashboard.", "info"),
    ])
    if not dashboard_dialog.show(stdscr, "Start AGY with relay", rows, _severity_attr, action="Start chat"):
        return "Chat launch cancelled."

    # A second manager may have changed the active account while the dialog was open.
    current = load_state(paths)
    require_feature(current, "relay")
    if active != current.get("active") or values != settings.get_settings(current):
        return "Account or relay settings changed. Review the launch again."
    code = _run_dashboard_terminal_action(stdscr, lambda: server.main([], root=paths.root))
    if code == 0:
        return "Relay chat closed."
    if code in (-signal.SIGINT, 130):
        return "Relay chat interrupted."
    return f"AGY exited with code {code}. Open Relay > Check requirements."


def _relay_settings_dashboard(stdscr, paths) -> str:
    from agy_cli_manager.relay import settings

    saved = settings.configure(paths)
    original = {"task_timeout_seconds": 0, "stream": settings.DEFAULT_STREAM,
                "follow_up": settings.DEFAULT_FOLLOW_UP, **saved}
    stream = original["stream"]
    immediate = original["follow_up"] == "immediate"
    timeout = original["task_timeout_seconds"]
    limits = sorted({0, 300, 900, 1800, 3600, 7200, 14400, timeout})
    enabled = original["failover"]
    automatic = original["continuation"] != "off"
    include_tools = original["continuation"] == "tools"
    selected = 0
    while True:
        mode = ("tools" if include_tools else "text") if automatic else "off"
        # Keep the saved resume preference for future chats using Queue.
        draft = {"failover": enabled, "continuation": mode, "task_timeout_seconds": timeout, "stream": stream,
                 "follow_up": "immediate" if immediate else "queue"}
        height, width = stdscr.getmaxyx()
        stdscr.erase()
        title = "Relay Settings | New sessions" + (" | Unsaved" if draft != original else "")
        _safe_addstr(stdscr, 0, 0, title, _color_attr(COLOR_SECTION, curses.A_BOLD))
        failover = "Failover        " + ("ON" if enabled else "OFF")
        if width >= 65:
            failover += "    Switch on a verified AGY quota error"
        if immediate:
            action = "Manual resume (ACP)"
        elif width >= 64:
            manual, auto = ("( )", "(*)") if automatic else ("(*)", "( )")
            action = f"{manual} Manual resume    {auto} Automatic resume"
        else:
            action = "Automatic resume" if automatic else "Manual resume"
        fields = [failover, f"After failover  {action}"]
        if automatic and not immediate:
            fields.append(f"  [{'x' if include_tools else ' '}] Include tasks that used tools")
        timeout_row = len(fields)
        fields.append("Task time limit " + _task_limit_label(timeout))
        stream_row = len(fields)
        stream_label = "Chat stream     "
        stream_targets = {}
        if width >= 42:
            for choice in STREAM_CHOICES:
                name = choice.capitalize()
                button = f"[{name}]" if choice == stream else f" {name} "
                x = 2 + len(stream_label)
                stream_targets[choice] = range(x, x + len(button))
                stream_label += button + " "
            fields.append(stream_label[:-1])
        else:
            fields.append(stream_label + stream.capitalize())
        follow_up_row = len(fields)
        follow_up_label = f"[{'x' if immediate else ' '}] Send follow-ups immediately"
        fields.append(follow_up_label)
        hint_x = 2 + len(follow_up_label) + 4
        show_recommendation = hint_x + len(FOLLOW_UP_RECOMMENDATION) < width
        if show_recommendation:
            _safe_addstr(stdscr, 2 + follow_up_row, hint_x, FOLLOW_UP_RECOMMENDATION, _severity_attr("muted"))
        for i, label in enumerate(fields):
            mark = ">" if selected == i else " "
            _safe_addstr(stdscr, 2 + i, 0, f"{mark} {label}",
                         _severity_attr("selected" if selected == i else "info"))

        if selected == follow_up_row:
            tips = ([FOLLOW_UP_WARNING, FOLLOW_UP_IMMEDIATE] if immediate else
                    [FOLLOW_UP_QUEUE, FOLLOW_UP_WARNING])
            if not show_recommendation:
                tips.insert(0, FOLLOW_UP_RECOMMENDATION)
        elif selected == stream_row:
            tips = _stream_details(stream)
            tips.append("Print and JSON output stay unchanged.")
        elif selected == timeout_row:
            tips = ["Left/Right changes the time allowed for each prompt.",
                    "The clock pauses for questions and approvals.",
                    "At the limit, the relay stops the task. Review any tool actions before retrying."]
        elif selected == 1 and immediate:
            tips = [FOLLOW_UP_WARNING, "Turn off immediate follow-ups to change resume settings."]
        else:
            tips = _resume_details("off" if immediate else mode)
            if not enabled:
                tips.insert(0, "Resume choices apply only during failover.")
            else:
                tips.append("A switch can interrupt work in other chats.")
            tips.extend(["", settings.REQUIREMENTS])
        tips.append("Open chats keep their settings.")
        buttons = (("[D Defaults]", ord("d")), ("[S Save]", ord("s")), ("[Esc Cancel]", 27))
        y = len(fields) + (3 if height > 14 else 2)
        for tip in tips:
            style = "warn" if tip in (TOOL_WARNING, FOLLOW_UP_WARNING) or tip in STREAM_WARNINGS.values() else "muted"
            for line in textwrap.wrap(tip, max(1, width - 1)) or [""]:
                if y >= height - 1:
                    break
                _safe_addstr(stdscr, y, 0, line, _severity_attr(style))
                y += 1
        targets = {}
        x = 0
        for text, action in buttons:
            _safe_addstr(stdscr, height - 1, x, text, _color_attr(COLOR_ACTIONS, curses.A_BOLD))
            targets[action] = range(x, x + len(text))
            x += len(text) + 1
        if width > x + 30:
            _safe_addstr(stdscr, height - 1, x + 1, "Up/Down select | Space change")
        stdscr.refresh()
        key = stdscr.getch()
        if key == curses.KEY_MOUSE:
            point = dashboard_dialog.click()
            if not point:
                continue
            x, y = point
            if y == height - 1:
                key = next((action for action, area in targets.items() if x in area), None)
            elif 2 <= y < 2 + len(fields) and x < len(fields[y - 2]) + 2:
                selected = y - 2
                key = ord(" ")
                if selected == stream_row and stream_targets:
                    stream = next((name for name, area in stream_targets.items() if x in area), stream)
                    continue
                if selected == 1 and not immediate and width >= 64 and x >= 18:
                    key = curses.KEY_RIGHT if x >= 2 + fields[1].rindex("(") else curses.KEY_LEFT
            else:
                continue
        if key in (27, ord("q"), ord("Q")):
            return "Relay settings cancelled."
        if key in (curses.KEY_DOWN, ord("j")):
            selected = min(selected + 1, len(fields) - 1)
        elif key in (curses.KEY_UP, ord("k")):
            selected = max(0, selected - 1)
        elif key in (ord(" "), curses.KEY_LEFT, curses.KEY_RIGHT):
            if selected == 0:
                enabled = not enabled
            elif selected == 1:
                if not immediate:
                    automatic = not automatic if key == ord(" ") else key == curses.KEY_RIGHT
            elif selected == follow_up_row:
                new_value = not immediate if key == ord(" ") else key == curses.KEY_RIGHT
                # The tool-work option appears only when automatic resume is available.
                if automatic and new_value != immediate:
                    selected += -1 if new_value else 1
                immediate = new_value
            elif selected == stream_row:
                step = -1 if key == curses.KEY_LEFT else 1
                stream = STREAM_CHOICES[(STREAM_CHOICES.index(stream) + step) % len(STREAM_CHOICES)]
            elif selected == timeout_row:
                step = -1 if key == curses.KEY_LEFT else 1
                timeout = limits[(limits.index(timeout) + step) % len(limits)]
            else:
                include_tools = not include_tools
        elif key in (ord("d"), ord("D")):
            enabled = settings.DEFAULTS["failover"]
            automatic = settings.DEFAULTS["continuation"] != "off"
            include_tools = settings.DEFAULTS["continuation"] == "tools"
            timeout = 0
            stream = settings.DEFAULT_STREAM
            immediate = settings.DEFAULT_FOLLOW_UP == "immediate"
            selected = 0
        elif key in (ord("s"), ord("S")):
            if draft == original:
                return "Relay settings unchanged."
            settings.configure(paths, expected=saved, **draft)
            return "Relay settings saved for new sessions."
        elif key == -1:
            time.sleep(0.1)


def _quota_policy_dashboard(stdscr, paths) -> None:
    # Work on a local draft. Only S writes manager policy.
    original = get_quota_policy(paths)
    policy = original.copy()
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
        hint = ("Gemini family rule. Select pools to replace it. No live requests here."
                if not original["configured"] and not checked else
                "Up/Down select pool. New pools start unchecked. No live requests here.")
        _safe_addstr(stdscr, 3, 0, hint)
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
                if not original["configured"] and not checked:
                    if any(policy[k] != original[k] for k in ("match", "threshold_percent", "max_age_seconds")):
                        message = "Select at least one pool to save pool settings."
                        continue
                    if policy["enabled"] != original["enabled"]:
                        update_quota_policy(paths, enabled=policy["enabled"])
                    return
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
    message = "Saved proxies apply to relay workers. Standalone checks ignore them."

    while True:
        if not get_features(paths)["dashboard"]:
            return 0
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
                ("Esc/Q", _severity_attr("selected", bold=True)),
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
        if key in (27, ord("q"), ord("Q")):
            return 0
        if key in (curses.KEY_UP, ord("k"), ord("K")) and selected_idx > 0:
            selected_idx -= 1
            continue
        if key in (curses.KEY_DOWN, ord("j"), ord("J")) and selected_idx < max(0, len(names) - 1):
            selected_idx += 1
            continue


_DETACHED = object()
_STOP_MONITOR = object()


@dashboard_dialog.mouse_support()
def _dashboard(stdscr, paths, session=None):
    menu = None
    view = session.view if session and isinstance(session.view, dict) else {}
    overview_page = view.get("page", 0) if type(view.get("page")) is int else 0
    restore_selection = view.get("selected")
    _init_dashboard_colors()
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)
    # Avoid the default one-second wait to distinguish Esc from a function key.
    if "ESCDELAY" not in os.environ and hasattr(curses, "set_escdelay"):
        curses.set_escdelay(150)

    refresh_options = [5, 10, 15, 30]
    refresh_idx = refresh_options.index(view["interval"]) if view.get("interval") in refresh_options else 0
    selected_idx = 0
    sort_idx = view.get("sort", 0)
    if type(sort_idx) is not int or sort_idx not in range(len(SORT_MODES)):
        sort_idx = 0
    message = "Reconnected. Ctrl+D detaches. Q stops the monitor." if session and session.background else ""
    leaving = None
    snapshot = _refresh_dashboard_snapshot(paths)
    last_refresh = 0.0
    check_due = True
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
                check_due = True
                snapshot = _refresh_dashboard_snapshot(paths)
                last_refresh = time.time()
                account_name = refresh_event["account"]
                if refresh_event.get("ok"):
                    refresh_backoff_until.pop(account_name, None)
                    message = "" if refresh_event.get("skipped") else f"Refreshed {account_name}."
                else:
                    refresh_backoff_until[account_name] = time.time() + 60
                    message = f"Background refresh failed for {account_name}: {refresh_event.get('error', 'unknown error')}"
        except Empty:
            pass

        now = time.time()
        interval = refresh_options[refresh_idx]
        if now - last_refresh >= interval or last_refresh == 0.0:
            if session and not session.lease:
                session.connect()
            snapshot = _refresh_dashboard_snapshot(paths)
            last_refresh = now
            check_due = True

        features = snapshot["features"]
        if not features["dashboard"]:
            return 0
        watch_label = "off"
        if features["log-watch"]:
            watch_label = "restart agy" if snapshot["log_watch"].get("restart_required") else "on"
        verification_snapshot = verify_accounts(paths)
        verification_accounts = verification_snapshot.get("accounts", {}) if isinstance(verification_snapshot, dict) else {}
        problem_summary, problem_counts = _summarize_problem_counts(verification_accounts)

        _, accounts = _sorted_accounts(snapshot, sort_idx)
        if restore_selection:
            selected_idx = next((i for i, (name, _) in enumerate(accounts) if name == restore_selection), 0)
            restore_selection = None
        # A refresh can change the sort order while the user is choosing an action.
        if menu and menu.account:
            for idx, (name, _meta) in enumerate(accounts):
                if name == menu.account:
                    selected_idx = idx
                    break
        if selected_idx >= len(accounts):
            selected_idx = max(0, len(accounts) - 1)
        selection = accounts[selected_idx][0] if accounts else None

        stdscr.erase()
        height, width = stdscr.getmaxyx()

        action_y = _draw_dashboard_header(stdscr, snapshot, SORT_MODES[sort_idx][1], interval, watch_label)
        menu_x = _draw_action_bar(stdscr, action_y, menu)
        divider_y = action_y + 1
        quick_actions = {}
        if height >= 17:
            quick_actions = _draw_quick_actions(stdscr, divider_y, bool(accounts), features["relay"])
            divider_y += 1
        _draw_hline(stdscr, divider_y)
        header_y = divider_y + 1
        pools = _table_pools(snapshot)
        policy = snapshot["quota_policy"]
        account_layout = _account_table_layout(width, pools)
        pool_colors = {}
        title = "Accounts"
        if len(pools) > 1:
            pool_colors = {pool: _pool_color(i) for i, pool in enumerate(pools)}
            mode = policy["match"].upper() if policy["enabled"] else "OFF"
            title += f" | Quota policy: {mode} | <= {policy['threshold_percent']:g}% | [5h/wk]"
            hidden = len(pools) - sum("index" in col for col in account_layout)
            if hidden:
                title += f" | +{hidden} more (V)"
        if header_y <= height - 7:
            _safe_addstr(stdscr, header_y, 0, title, _color_attr(COLOR_SECTION, curses.A_BOLD))
            _draw_legend(stdscr, header_y, title)
            _draw_account_table_header(stdscr, header_y + 1, account_layout)

        compact_detail_mode = height <= 26
        now_dt = datetime.now(timezone.utc)
        if accounts:
            selected_name, selected_meta = accounts[selected_idx]
            verification = verification_accounts.get(selected_name, {}) if isinstance(verification_accounts.get(selected_name), dict) else {}
            status = selected_meta.get("status", "standby")
            overview_rows = [("Account", selected_name, _selected_name_attr(status, True))]
            for pool, summary in _overview_quotas(selected_meta, now_dt, policy["max_age_seconds"], pools):
                overview_rows.append((pool, summary, _severity_attr("info")))
            missing = selected_meta.get("quota_evaluation", {}).get("missing_pools", [])
            if missing:
                overview_rows.append(("Missing [F]", ", ".join(missing), _severity_attr("warn", bold=True)))
            if not compact_detail_mode:
                overview_rows.append(("Health", _format_live_state(selected_meta, now_dt), _detail_value_attr(selected_meta, "Health", now_dt)))
                if width >= 110:
                    overview_rows.append(("Identity", _format_identity(selected_meta), _detail_value_attr(selected_meta, "Identity", now_dt)))
                overview_rows.append(("Mode", status, _detail_value_attr(selected_meta, "State", now_dt)))
                if width >= 110:
                    overview_rows.append(("Failures", str(selected_meta.get("fail_count", 0)), _detail_value_attr(selected_meta, "Failures", now_dt)))
                next_refresh = _format_next_refresh(selected_meta, now_dt)
                if next_refresh != "-" and width >= 110:
                    next_refresh += f" | {selected_meta.get('refresh_policy_seconds', 0)}s"
                overview_rows.append(("Next Refresh", next_refresh, _detail_value_attr(selected_meta, "Next Refresh", now_dt)))
            problem = verification.get("problem_status")
            attr = _severity_attr("bad" if problem not in {None, "ok", "stale", "disabled"} else "info")
            overview_rows.append(("Problem", f"{problem or '-'} | {verification.get('recommended_action') or '-'}", attr))
            if not compact_detail_mode:
                overview_rows.append(("Problem Note", verification.get("summary") or "-", attr))
            pool_count = len(selected_meta.get("quota_pools", {}))
            overview_rows.append(("Pools [V]", f"{pool_count} cached | V view all, U inside to refresh", _severity_attr("info")))
        else:
            overview_rows = [
                ("Status", "No saved accounts.", _severity_attr("muted")),
                ("Hint", "Press N to sign in or I to import.", _severity_attr("info")),
            ]
        overview_rows.append(("Quota B/F", _quota_policy_summary(snapshot["quota_policy"]), _severity_attr("info")))
        overview_layout = _overview_layout(height, width, header_y, len(overview_rows), overview_page,
                                           account_count=len(accounts))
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
                policy,
            )

        title = "Overview"
        if overview_layout["rows"]:
            _draw_hline(stdscr, overview_top - 1, "=")
        else:
            title = f"Selected: {selection}" if selection else "No saved accounts."
        if overview_layout["pages"] > 1:
            title += f" | Details {overview_layout['page'] + 1}/{overview_layout['pages']}"
            if not menu:
                title += " | Left/Right: page"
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
                label_attr=pool_colors.get(label),
            )

        _draw_hline(stdscr, height - 2, "=")
        _safe_addstr(stdscr, height - 2, 0, f"{problem_summary} ", _problem_summary_attr(problem_counts))
        menu_visible = menu and _draw_dropdown(stdscr, action_y + 1, menu_x, menu, snapshot, overview_top)
        if menu:
            hint = "Esc close   Tab or Left/Right menu   Up/Down choose   Enter run"
            if width <= len(hint):
                hint = "Esc close   Tab next   Enter run"
            if menu.items[menu.row][0] in dashboard_menu.DISABLED:
                hint = "Esc close   CLI only   Up/Down choose"
            if not menu_visible:
                hint = "Esc close | Resize for menu"
            _safe_addstr(stdscr, height - 1, 0, hint, _severity_attr("info", bold=True))
        else:
            hint = "Up/Down select   Left/Right details   Tab menu" if width >= 48 else "Up/Down select   Tab menu"
            if session:
                hint += "   Ctrl+D detach"
                if session.background:
                    hint += "   Q stop"
                if width <= len(hint):
                    hint = "Tab menu   Ctrl+D detach   Q quit"
            if leaving:
                message = "Finishing usage check before exit. Esc cancels exit."
            _safe_addstr(stdscr, height - 1, 0, message or hint, _message_attr(message))
        stdscr.refresh()

        schedule = not leaving and (session is None or session.lease is not None)
        if schedule and check_due and refresh_inflight_name is None:
            check_due = False
            auto_target_name, _ = _pick_auto_refresh_target(snapshot, datetime.now(timezone.utc), refresh_backoff_until)
            if auto_target_name:
                refresh_thread = _start_usage_refresh_worker(paths, auto_target_name, refresh_result_queue)
                refresh_inflight_name = auto_target_name
                message = f"Background refreshing {auto_target_name}..."

        # The native quota worker holds the profile lock. Don't block the
        # curses event loop waiting for the log watcher to acquire it too.
        if schedule and features["log-watch"] and refresh_inflight_name is None and now - last_log_poll >= 1.0:
            last_log_poll = now
            try:
                watch_result = poll_quota_logs(
                    paths,
                    started_at=log_watch_started_at,
                    rotate=True,
                    blocking=False,
                )
            except BlockingIOError:
                # A relay can hold the shared profile lock until this dashboard
                # answers a tool request. Leave the log cursor for the next poll.
                pass
            except (OSError, ValueError) as exc:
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

        if leaving:
            if key == 27:
                leaving = None
                message = ""
                continue
            if refresh_inflight_name is not None:
                time.sleep(.1)
                continue
            key, leaving = leaving, None
        if key == -1:
            time.sleep(0.1)
            continue

        if menu and not menu_visible and key in (10, 13, curses.KEY_ENTER):
            continue  # Never run a hidden choice after a terminal resize.
        opened = menu
        if key == curses.KEY_MOUSE:
            point = dashboard_dialog.click()
            if not point:
                continue
            x, y = point
            event = dashboard_menu.click(menu, selection, width=width, height=height,
                                         action_y=action_y, anchor=menu_x, x=x, y=y)
            if event is not None:
                menu, key = event
            elif y == action_y + 1:
                key = next((action for action, area in quick_actions.items() if x in area), None)
            else:
                row = y - header_y - 2
                if 0 <= row < len(visible_accounts):
                    selected_idx = scroll_offset + row
                continue
        else:
            menu, key = dashboard_menu.navigate(menu, key, selection)
        if key is None or key == curses.KEY_RESIZE:
            continue
        if session and key in (4, ord("q"), ord("Q")) and refresh_inflight_name is not None:
            menu = None
            leaving = key
            continue
        if session and key == 4:  # Ctrl+D
            try:
                session.detach(dict(selected=selection, sort=sort_idx, interval=interval, page=overview_page))
            except (OSError, ValueError) as exc:
                message = f"Cannot detach: {exc}"
                continue
            return _DETACHED
        if key in (ord("q"), ord("Q")):
            return _STOP_MONITOR if session and session.background else 0
        if opened and opened.account != selection:
            message = "The selected account changed. Select an account and try again."
            continue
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
        if key in (ord("g"), ord("G")):
            message = _feature_dashboard(stdscr, paths)
            snapshot = _refresh_dashboard_snapshot(paths)
            check_due = True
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
            message = dashboard_menu.PROXY_NOTICE
            continue
        if refresh_inflight_name is not None and key in map(ord, "125?bBfFhHlL"):
            message = f"Refresh in progress for {refresh_inflight_name}. Press {chr(key)} again when it finishes."
            continue
        if key in (ord("h"), ord("H")):
            _shared_history_dashboard(stdscr, paths)
            last_refresh = 0
            message = ""
            continue
        if key == ord("1"):
            try:
                message = _setup_dashboard(stdscr, paths)
                snapshot = _refresh_dashboard_snapshot(paths)
            except (OSError, ValueError) as exc:
                message = f"Setup failed. {exc}"
            continue
        if key in map(ord, "234567lL"):
            if not features["relay"] and key not in (ord("4"), ord("5"), ord("6")):
                message = "Relay is disabled. Open Relay and choose Enable relay."
                continue
            try:
                if key in (ord("l"), ord("L")):
                    message = _relay_settings_dashboard(stdscr, paths)
                else:
                    message = _dashboard_relay_action(stdscr, paths, key)
            except KeyboardInterrupt:
                message = "Relay action interrupted."
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                message = f"Relay error: {exc}"
            if key in (ord("2"), ord("5")):
                last_refresh = 0
                check_due = True
            continue
        if key == ord("?"):
            try:
                _failover_preview_dashboard(stdscr, paths)
            except (OSError, ValueError) as exc:
                message = f"Preview failed: {exc}"
            continue
        if key in (ord("f"), ord("F")):
            _quota_policy_dashboard(stdscr, paths)
            snapshot = _refresh_dashboard_snapshot(paths)
            message = _quota_policy_summary(snapshot['quota_policy'])
            continue
        if key in (ord("b"), ord("B")):
            try:
                policy = get_quota_policy(paths)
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
                    refresh_thread = _start_usage_refresh_worker(paths, selected_name, refresh_result_queue, manual=True)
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
    require_feature(load_state(paths), "dashboard")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Dashboard requires an interactive TTY.")
    if os.name != "posix":
        return curses.wrapper(_dashboard, paths)
    from agy_cli_manager import monitor

    with closing(monitor.Session(paths)) as session:
        session.connect()
        result = curses.wrapper(_dashboard, paths, session)
        if result is _DETACHED:
            command = "agy-cli-manager"
            if paths.root != default_root():
                command += " --root " + shlex.quote(str(paths.root.resolve()))
            print(f"Detached. Monitoring continues.\nReconnect with {command}\nStop with {command} monitor stop")
            if sys.platform.startswith("linux") and get_features(paths)["relay"]:
                print(f"Start a relay chat here with {command} relay run")
                print("Just enabled Bash auto-start? Run 'source ~/.bashrc' here or open a new terminal.")
                print("Check 'type -t agy' for 'function'. If it prints 'file', agy runs directly.")
            return 0
        if result is _STOP_MONITOR:
            _print_monitor(monitor.stop(paths))
            return 0
        return result


def _print_monitor(result):
    state = result["status"]
    if state == "dashboard":
        print("Monitoring in the dashboard. Press Q there to quit.")
    elif state == "running":
        print(f"Background monitor running (PID {result['pid']}).")
    elif state == "stopping":
        print("Monitor stopping after the current check.")
    elif state == "stopped":
        print("Monitor stopped.")
    else:
        print("Monitor status unavailable.")


def run_proxy_dashboard(paths) -> int:
    require_feature(load_state(paths), "dashboard")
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
        if args.command == "monitor":
            from agy_cli_manager import monitor

            operation = {"start": monitor.start, "status": monitor.status, "stop": monitor.stop}[args.action]
            result = operation(paths)
            if args.json:
                print(json.dumps(result, sort_keys=True))
            else:
                _print_monitor(result)
            return 0
        if args.command == "setup":
            return _setup_command(paths, args)
        if args.command == "features":
            if args.action == "list":
                if args.names:
                    raise ValueError("features list takes no feature names.")
                flags = get_features(paths)
            else:
                if not args.names:
                    raise ValueError("Specify at least one feature.")
                flags = update_features(paths, {name: args.action == "enable" for name in args.names})
            if args.json:
                print(json.dumps({"features": flags}, indent=2))
            else:
                print("accounts       always on   Account management")
                for name, description in OPTIONAL_FEATURES.items():
                    print(f"{name:<14} {'on' if flags[name] else 'off':<11} {description}")
            return 0
        if args.command == "share-history" or (args.command == "relay" and args.relay_command == "share-history"):
            if args.command == "relay":
                from agy_cli_manager.relay.shared import share_history
            else:
                from agy_cli_manager.profile_history import share_history

            try:
                result = share_history(paths, apply=args.apply, detach=args.detach)
            except OSError as exc:
                raise ValueError(f"Cannot update conversation links: {exc.strerror}") from exc
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print("Shared directory", result["directory"])
                if result.get("resuming"):
                    print("Interrupted migration completed." if args.apply else
                          "Interrupted migration found. Use --apply to resume it.")
                print("Profiles", result["profiles"], "Links needed", result["links_needed"],
                      "Chats to copy", result["chats_to_copy"])
                if result["backup"]:
                    print("Original directories saved under", result["backup"])
                if args.detach:
                    print("Links removed. Chats stay in live storage." if args.apply else
                          "Preview only. Use --detach --apply to remove links and leave chats in live storage.")
                else:
                    print("Shared history enabled." if args.apply else
                          "Preview only. Use --apply to let all saved accounts access these conversations.")
            return 0
        if args.command == "relay":
            if args.relay_command == "forget-trust":
                from agy_cli_manager.relay.frontend_preferences import forget_trust
                from agy_cli_manager.relay.server import workspace_dir

                removed = forget_trust(workspace_dir(paths.root))
                if args.json:
                    print(json.dumps({"removed": removed}))
                else:
                    print("Relay trust cleared for this folder." if removed else "No saved relay trust for this folder.")
                return 0
            if args.relay_command == "auto-start":
                from agy_cli_manager.relay import autostart

                result = autostart.configure(paths, args.action, preview=args.preview)
                if args.json:
                    print(json.dumps(result, indent=2))
                else:
                    print("Automatic startup |", _startup_info(result))
                    print("Manager", result["monitor"], "|", result["manager_root"])
                    if result["preview"] and result["would_change"]:
                        for line, _ in _startup_change(args.action):
                            print(line)
                        print("Preview only. No changes saved.")
                    elif result["changed"]:
                        print("Updated ~/.bashrc. Open a new Bash terminal.")
                return 0
            if args.relay_command == "doctor":
                from agy_cli_manager.relay.doctor import inspect_relay

                report = inspect_relay(paths.root)
                if args.json:
                    print(json.dumps(report, indent=2))
                else:
                    print(RELAY_PERMISSIONS)
                    print(f"\nManager root  {report['manager_root']}")
                    print(f"agy binary    {report['agy_binary'] or 'missing'}")
                    for name, passed in report["checks"].items():
                        print(f"[{'ok' if passed else 'failed'}] {name}")
                    print("Static checks only. Namespace isolation is verified at launch.")
                return 0 if report["static_checks_passed"] else 1
            require_feature(load_state(paths), "relay")
            if args.relay_command == "settings":
                from agy_cli_manager.relay import settings

                changes = {}
                if args.failover is not None:
                    changes["failover"] = args.failover == "on"
                if args.task_timeout_seconds is not None:
                    changes["task_timeout_seconds"] = args.task_timeout_seconds
                if args.stream is not None:
                    changes["stream"] = args.stream
                if args.follow_up is not None:
                    changes["follow_up"] = args.follow_up
                mode = _resume_mode(args)
                if mode is not None:
                    changes["continuation"] = mode
                values = settings.configure(paths, reset=args.reset, **changes)
                if args.json:
                    print(json.dumps(values, indent=2))
                else:
                    mode = values["continuation"]
                    stream = values.get("stream", settings.DEFAULT_STREAM)
                    print("Relay settings for new sessions")
                    print("Chat stream    ", stream.capitalize())
                    for line in _stream_details(stream):
                        print("  " + line)
                    follow_up = values.get("follow_up", settings.DEFAULT_FOLLOW_UP)
                    print("Follow-ups     ", FOLLOW_UP_LABELS[follow_up])
                    if follow_up == "immediate":
                        print("  " + FOLLOW_UP_IMMEDIATE)
                        print("  " + FOLLOW_UP_WARNING)
                        mode = "off"
                    else:
                        print("  " + FOLLOW_UP_QUEUE)
                    print("Task time limit", _task_limit_label(values.get("task_timeout_seconds", 0)))
                    print("  The clock pauses for questions and approvals.\n")
                    print("Failover       ", "on" if values["failover"] else "off")
                    print("After failover ", "Manual resume" if mode == "off" else "Automatic resume")
                    if mode != "off":
                        print("  Include tasks that used tools   ", "yes" if mode == "tools" else "no")
                    if not values["failover"]:
                        print("Resume choices apply only during failover.")
                    for line in _resume_details(mode):
                        print(line)
                    if values["failover"]:
                        print(settings.REQUIREMENTS)
                return 0
            if args.relay_command == "graceful":
                from agy_cli_manager.relay import rules

                changes = {key: getattr(args, key) for key in rules.DEFAULT if getattr(args, key) is not None}
                result = rules.configure(paths, preview=args.preview, **changes)
                if args.json:
                    print(json.dumps(result, indent=2))
                else:
                    if args.preview:
                        print("Preview only. Settings are unchanged.")
                    elif result["saved"]:
                        print("Saved for all relay workspaces under this manager root.")
                    print(rules.describe(result["rule"], result["quota_policy"]))
                    print({
                        "stay": "No matching fresh quota reading for the active account.",
                        "warn": "The manager would warn in chat and wait for /relay switch.",
                        "switch": "The manager would check for an eligible standby before switching.",
                    }[result["action"]])
                return 0
            if args.relay_command == "switch":
                from agy_cli_manager.relay import graceful

                result = graceful.request(paths, cancel=args.cancel)
                print(json.dumps(result, indent=2) if args.json else result["message"])
                return 1 if result["status"] == "blocked" else 0
            if args.relay_command == "confirm":
                from agy_cli_manager.relay.decisions import confirm

                accepted = confirm(paths.root, args.request_id)
                print("Confirmation sent." if accepted else "Cancelled.")
                return 0
            if args.relay_command in ("status", "workers", "cancel"):
                from agy_cli_manager.relay import runtime
                from agy_cli_manager.relay.server import workspace_dir

                workspace = workspace_dir(paths.root)
                if args.relay_command == "cancel":
                    runtime.cancel(workspace, args.request_id)
                    print("Cancellation requested. Check relay sessions and review any tool effects.")
                    return 0
                if args.relay_command == "status":
                    report = runtime.status(paths, workspace)
                    if args.json:
                        print(json.dumps(report, indent=2))
                    else:
                        labels = {
                            "text_continuation_frontends": "Sessions that resume only before replies or tool use",
                            "tool_continuation_frontends": "Sessions that also resume during or after tool use",
                        }
                        for key, value in report.items():
                            print(labels.get(key, key.replace("_", " ")), value if value is not None else "unknown")
                else:
                    rows = runtime.workers(workspace)
                    if args.json:
                        print(json.dumps({"workers": rows}, indent=2))
                    elif not rows:
                        print("No running workers in this workspace.")
                    else:
                        for row in rows:
                            print(row["pid"], row.get("state", "busy"), row["request"] or "-", row["started_at"],
                                  row.get("phase", "-"))
                return 0
            if args.relay_command in ("sessions", "acknowledge"):
                from agy_cli_manager.relay.server import workspace_dir
                from agy_cli_manager.relay.sessions import acknowledge, list_sessions

                database = workspace_dir(paths.root) / "sessions.sqlite"
                if args.relay_command == "acknowledge":
                    acknowledge(paths, database, args.request_id)
                    print(json.dumps({"acknowledged": args.request_id, "replayed": False}) if args.json else
                          "Request acknowledged. Nothing was replayed.")
                    return 0
                rows = list_sessions(database)
                if args.json:
                    print(json.dumps({"sessions": rows}, indent=2))
                elif not rows:
                    print("No relay sessions for this workspace.")
                else:
                    for row in rows:
                        print(row["conversation_id"] or row["frontend_id"], row["account"] or "-",
                              "completed", row["completed_turns"], row["checkpoint_at"] or "-",
                              "pending", row["pending_request"] or "-")
                return 0
            if args.relay_command == "history":
                from agy_cli_manager.relay.server import list_history

                chats = list_history(paths)
                if args.json:
                    print(json.dumps({"conversations": chats}, indent=2))
                elif not chats:
                    print("No mapped chats for this workspace and active account.")
                else:
                    for chat in chats:
                        modified = datetime.fromtimestamp(chat["modified"], timezone.utc)
                        label = "  " + chat["title"] if chat.get("title") else ""
                        print(f"{modified:%Y-%m-%d %H:%M UTC}  {chat['size_bytes']:>12} B  {chat['conversation_id']}{label}")
                    print("Resume with agy-cli-manager relay run -- --conversation ID")
                return 0
            from agy_cli_manager.relay.server import main as run_relay

            forwarded = args.agy_args
            options = {"failover": args.failover} if args.failover is not None else {}
            mode = _resume_mode(args)
            if mode is not None:
                options["continuation_mode"] = mode
            if args.titles:
                options["keep_titles"] = True
            if args.decisions:
                options["decisions"] = True
            if args.worker_idle_seconds is not None:
                options["worker_idle_seconds"] = args.worker_idle_seconds
            if args.task_timeout_seconds is not None:
                options["task_timeout_seconds"] = args.task_timeout_seconds
            if args.stream is not None:
                options["stream"] = args.stream
            if args.follow_up is not None:
                options["follow_up"] = args.follow_up
            return run_relay(forwarded[1:] if forwarded[:1] == ["--"] else forwarded, root=paths.root, **options)
        if args.command is None:
            if not get_features(paths)["dashboard"]:
                print_account_list(paths, False)
                return 0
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
            if args.preview:
                from agy_cli_manager.manager import preview_failover

                preview = preview_failover(paths, force=args.force, required_family=args.family)
                print(json.dumps(preview, indent=2, sort_keys=True) if args.json else
                      "\n".join(_failover_preview_lines(preview)))
                return 0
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
                elif result.reason == "awaiting_relay":
                    print("Waiting for relay coordination. Check /relay switch status in chat.")
                elif result.triggered and result.previous_active and not result.active:
                    print(f"No eligible standby. Active selection cleared ({result.reason}).")
                elif result.reason in ("no_candidate", "pool_quota_exhausted"):
                    print("No eligible standby. Check account status and quota.")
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
            if not get_features(paths)["auto-refresh"]:
                payload = {"refreshed": False, "account": None, "reason": "auto_refresh_disabled"}
                print(json.dumps(payload) if args.json else "refresh-due: auto-refresh disabled")
                return 0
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
                    print(f"{model['id']}\t{model['name']}" if model.get("id") else model["name"])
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
                elif result.outcome == "awaiting_relay":
                    print("Waiting for relay coordination. Check /relay switch status in chat.")
                elif result.outcome == "already_switched":
                    print(f"already-switched: {result.active or '-'}")
                elif result.outcome == "not_triggered":
                    print(f"Quota policy kept the active account ({result.reason}).")
                elif result.outcome == "no_candidate" and not result.marked_bad:
                    print("No eligible standby. The active account was retained.")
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
    except (OSError, ValueError) as e:
        parser.exit(2, f"error: {e}\n")
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130

    parser.exit(2, "error: unknown command\n")


if __name__ == "__main__":
    raise SystemExit(main())
