"""A one-line, manager-owned editor for a follow-up to the running task."""
from collections.abc import Callable
from contextlib import suppress
import curses
import time
import unicodedata

from .follow_up import MAX_BYTES, valid_text

_STATUS = {
    "sent": "Sent to AGY.",
    "closed": "Task changed. Nothing sent.",
    "unknown": "Delivery unclear. Check AGY.",
}


def _width(char):
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _viewport(text, cursor, width):
    """Keep the insertion point visible and leave space for a wide character."""
    start = cursor
    column = 0
    while start and column + _width(text[start - 1]) <= width - 2:
        start -= 1
        column += _width(text[start])
    end, used = cursor, column
    while end < len(text) and used + _width(text[end]) <= width:
        used += _width(text[end])
        end += 1
    return text[start:end], column


def _draw(screen, text, cursor, message):
    height, width = screen.getmaxyx()
    screen.erase()
    if height < 6 or width < 33:
        screen.addstr(0, 0, "Resize or Esc to cancel"[:max(0, width - 1)], curses.A_BOLD)
        screen.refresh()
        return False

    span = min(76, width - 1)
    x, y = (width - span) // 2, (height - 6) // 2
    label = " Send now "
    size = f" {len(text.encode())}/{MAX_BYTES} B "
    screen.addstr(y, x, "+" + label.ljust(span - len(size) - 2, "-") + size + "+", curses.A_BOLD)
    for row in range(1, 5):
        screen.addstr(y + row, x, "|" + " " * (span - 2) + "|")
    screen.addstr(y + 1, x + 2, "Follow-up for running AGY")
    visible, column = _viewport(text, cursor, span - 6)
    screen.addstr(y + 2, x + 2, "> " + visible, curses.A_BOLD)
    screen.addstr(y + 4, x + 2, message or "Enter sends    Esc cancels", curses.A_BOLD)
    screen.addstr(y + 5, x, "+" + "-" * (span - 2) + "+", curses.A_BOLD)
    screen.move(y + 2, x + 4 + column)
    screen.refresh()
    return True


def _edit(screen, text, active, deliver):
    screen.timeout(75)
    with suppress(curses.error):
        curses.curs_set(1)
    with suppress(AttributeError, curses.error):
        curses.set_escdelay(100)
    cursor = len(text)
    message = ""

    def finish(notice):
        with suppress(curses.error):
            curses.curs_set(0)
        _draw(screen, text, cursor, notice)
        time.sleep(.4)

    while active():
        visible = _draw(screen, text, cursor, message)
        try:
            key = screen.get_wch()
        except curses.error:  # Poll the lifetime of this one request between keystrokes.
            continue
        if key in ("\x1b", "\x03", "\x04", curses.KEY_EXIT):
            return
        if not visible or key == curses.KEY_RESIZE:
            continue
        message = ""
        if key in ("\n", "\r", curses.KEY_ENTER):
            if not text.strip():
                message = "Enter a follow-up first."
            elif not valid_text(text):
                message = "Use AGY for /, ! or @."
            else:
                # Enter followed by more buffered input can be an unbracketed
                # multiline paste. Do not submit only the first line.
                screen.timeout(0)
                if screen.getch() != -1:
                    return finish("Extra input. Nothing sent.")
                if not active():
                    return finish(_STATUS["closed"])
                result = deliver(text)
                return finish(_STATUS.get(result, _STATUS["unknown"]))
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            cursor = max(0, min(len(text), cursor + (1 if key == curses.KEY_RIGHT else -1)))
        elif key in (curses.KEY_HOME, curses.KEY_END):
            cursor = 0 if key == curses.KEY_HOME else len(text)
        elif key in ("\b", "\x7f", curses.KEY_BACKSPACE):
            if cursor:
                text = text[:cursor - 1] + text[cursor:]
                cursor -= 1
        elif key == curses.KEY_DC:
            text = text[:cursor] + text[cursor + 1:]
        elif isinstance(key, str):
            # Never send a truncated prefix of a paste or strip embedded controls.
            if len(key) != 1 or not key.isprintable():
                return finish("Invalid text. Nothing sent.")
            if len(text.encode()) + len(key.encode()) > MAX_BYTES:
                return finish("Too long. Nothing sent.")
            text = text[:cursor] + key + text[cursor:]
            cursor += 1
    finish(_STATUS["closed"])


def compose(initial: str, active: Callable[[], bool], deliver: Callable[[str], str]) -> None:
    """Edit only while the original task is accepting another message."""
    if not isinstance(initial, str) or not initial.isprintable() or len(initial.encode()) > MAX_BYTES:
        return
    try:
        if active():
            curses.wrapper(_edit, initial, active, deliver)
    except (KeyboardInterrupt, EOFError, OSError, ValueError, curses.error):
        return
