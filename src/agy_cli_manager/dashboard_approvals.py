"""List live relay confirmations without claiming a worker's one-use socket."""
import curses
from dataclasses import dataclass
from datetime import timezone
import sys
import time
from uuid import UUID

from . import dashboard_dialog
from .manager import parse_timestamp
from .relay import decisions, runtime


@dataclass(frozen=True)
class Approval:
    key: str
    requested: str
    here: bool

    @property
    def label(self):
        folder = "This folder" if self.here else "Other folder"
        return f"#{self.key[:8]}   {self.requested}   {folder}"


def pending(paths):
    from .relay.server import workspace_dir

    here = workspace_dir(paths.root)
    result = []
    for directory in (paths.root / "relay").glob("*/running"):
        for item in runtime.registrations(directory.parent):
            if not isinstance(item, dict) or item.get("stopped"):
                continue
            worker = item.get("worker")
            if not isinstance(worker, dict) or worker.get("state") != "busy" or worker.get("phase") != "confirmation":
                continue
            try:
                key = str(UUID(worker["confirmation_id"]))
                stamp = parse_timestamp(worker["confirmation_at"])
                if stamp is None or stamp.tzinfo is None:
                    continue
                requested = stamp.astimezone(timezone.utc).strftime("%H:%M:%S")
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                continue
            result.append(Approval(key, requested, directory.parent == here))
    return sorted(result, key=lambda row: (not row.here, row.requested, row.key))


def _review(screen, paths, item, style):
    def choose(operation):
        rows = [
            (item.label + " (time in UTC)", "label"),
            ("Check the request ID in AGY. Cancel if you are unsure.", "warn"),
            ("", "muted"),
        ]
        return dashboard_dialog.show(screen, f"Review request #{item.key[:8]}", rows, style,
                                     action="Allow once", cancel_first=True, operation=operation)

    try:
        allowed = decisions.review(paths.root, item.key, choose)
    except ValueError:
        return f"Request #{item.key[:8]} is unavailable. Check the chat."
    return "Approval sent for this operation only." if allowed else "Tool request cancelled."


def show(screen, paths, style):
    """Only an explicit review consumes the selected request. Esc leaves the list untouched."""
    if not sys.platform.startswith("linux"):
        return "Relay approvals require Linux."
    items = pending(paths)
    selected = 0
    while True:
        height, width = screen.getmaxyx()
        screen.erase()
        small = height < 7 or width < 38
        page = max(1, height - 5)
        first = max(0, selected - page + 1)
        footer = "Enter Review | R Refresh | Esc Close" if items else "R Refresh | Esc Close"

        def draw(y, line, severity="info"):
            try:
                screen.addstr(y, 0, line[:max(0, width - 1)], style(severity))
            except curses.error:
                pass

        if small:
            draw(0, "Resize or Esc to close", "warn")
        else:
            draw(0, f"Relay | Approvals ({len(items)})", "label")
            if items:
                draw(1, "Match the request ID with your chat.", "muted")
                draw(3, "  Request     Time (UTC)  Workspace", "label")
                for i, item in enumerate(items[first:first + page], first):
                    mark = "> " if i == selected else "  "
                    draw(4 + i - first, mark + item.label, "selected" if i == selected else "info")
            else:
                draw(2, "No requests awaiting confirmation.")
                draw(3, "Choose Review in manager in a decision chat.", "muted")
            draw(height - 1, footer, "label")
        screen.refresh()
        key = screen.getch()
        if key in (27, curses.KEY_EXIT, ord("q"), ord("Q")):
            return ""
        if key == -1:
            time.sleep(.1)
            continue
        if small:
            continue
        if key == curses.KEY_MOUSE:
            point = dashboard_dialog.click()
            if not point:
                continue
            x, y = point
            if y == height - 1:
                key = dashboard_dialog.footer_key(footer, x)
                if key == 27:
                    return ""
            elif 4 <= y < height - 1 and first + y - 4 < len(items):
                selected = first + y - 4
                continue
        if key in (ord("r"), ord("R")):
            previous = items[selected] if items else None
            items = pending(paths)
            selected = items.index(previous) if previous in items else 0
        elif key in (curses.KEY_DOWN, ord("j")) and selected + 1 < len(items):
            selected += 1
        elif key in (curses.KEY_UP, ord("k")) and selected:
            selected -= 1
        elif items and key in (10, 13, curses.KEY_ENTER):
            return _review(screen, paths, items[selected], style)
