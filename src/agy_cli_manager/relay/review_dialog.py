"""Review one relay operation while the launcher owns the terminal."""
from collections.abc import Callable
from contextlib import suppress
import curses

from agy_cli_manager import dashboard_dialog


def _style(severity, *, bold=False):
    return curses.A_BOLD if bold or severity == "label" else curses.A_NORMAL


@dashboard_dialog.mouse_support()
def _review(screen, operation, active):
    screen.clear()
    screen.timeout(100)
    with suppress(curses.error):
        curses.curs_set(0)
    rows = [
        ("Review this single backend request.", "label"),
        ("Tab selects a button. Enter confirms. Esc cancels.", "info"),
        ("", "muted"),
    ]
    return dashboard_dialog.show(screen, "Manager approval", rows, _style, action="Allow once",
                                 cancel_first=True, operation=operation, active=active)


def choose(operation: str, active: Callable[[], bool]) -> bool:
    """Grant one operation only if its original request is still live."""
    if (not isinstance(operation, str) or not 0 < len(operation) <= 3500
            or not operation.isascii() or not operation.isprintable()):
        return False
    try:
        if not active():
            return False
        allowed = curses.wrapper(_review, operation, active)
        return allowed is True and active() is True
    except (KeyboardInterrupt, EOFError, OSError, ValueError, curses.error):
        return False
