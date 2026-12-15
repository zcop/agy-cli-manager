"""Read-only relay views for the account dashboard."""
import sys
from datetime import timezone

from .manager import parse_timestamp
from .relay import doctor, runtime


def requirements(paths):
    """Run the same local file and platform checks as relay doctor."""
    report = doctor.inspect_relay(paths.root)
    passed = report["static_checks_passed"]
    rows = [("Local checks passed.", "good") if passed else
            ("Fix the failed checks before starting a relay chat.", "bad")]
    for name, ok in report["checks"].items():
        rows.append((f"{'Pass' if ok else 'Failed':<6} | {name}", "good" if ok else "bad"))
    rows.extend([
        ("", "muted"),
        ("The relay tests network isolation when you start a chat.", "info"),
        ("These checks do not start AGY or contact Google.", "muted"),
    ])
    return rows


_PHASES = {
    "generating": ("Generating reply", "active"),
    "tool": ("Running a tool", "active"),
    "permission": ("Awaiting approval", "warn"),
    "confirmation": ("Awaiting confirmation", "warn"),
    "review": ("Under review", "warn"),
    "question": ("Awaiting an answer", "warn"),
}


def _activity(item):
    if item.get("stopped"):
        return "Stopped", "warn"
    worker = item.get("worker")
    if worker is None or worker.get("state") == "idle":
        return "Idle", "info"
    return _PHASES.get(worker.get("phase"), ("Working", "active"))


def _session_row(item):
    start = parse_timestamp(item.get("started_at"))
    opened = start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if start else "Unknown"
    activity, style = _activity(item)
    failover = "On" if item.get("failover") else "Off"
    return f"{opened:<19} | {activity:<21} | {failover}", style


def sessions(paths):
    """Show open relays, including chats without a running backend worker."""
    if not sys.platform.startswith("linux"):
        return [("Relay chats require Linux.", "warn")]
    from .relay.server import workspace_dir

    here = workspace_dir(paths.root)
    current, other = [], []
    stopped = False
    for directory in (paths.root / "relay").glob("*/running"):
        group = current if directory.parent == here else other
        for item in runtime.registrations(directory.parent):
            try:
                group.append(_session_row(item))
                if item.get("stopped"):
                    stopped = True
            except (AttributeError, TypeError, OverflowError, ValueError):
                group.append(("Unknown session. Could not read the activity.", "warn"))
    if not current and not other:
        return [("No relay chats are open.", "info"),
                ("Choose Start AGY with relay from the Relay menu.", "muted")]

    rows = []
    for label, group in (("This folder", current), ("Other folders", other)):
        if not group:
            continue
        if rows:
            rows.append(("", "muted"))
        rows.append((f"{label} ({len(group)})", "label"))
        rows.append(("Opened (UTC)        | Activity              | Failover", "muted"))
        rows.extend(sorted(group))
    if stopped:
        rows.append(("Use /relay restart in a stopped chat to continue.", "muted"))
    return rows
