"""Keyboard and optional mouse controls for the terminal dashboard."""
import curses
import textwrap
import time
from contextlib import contextmanager


@contextmanager
def mouse_support():
    """Leave terminals without mouse reporting on the normal keyboard path."""
    try:
        _, previous = curses.mousemask(curses.BUTTON1_PRESSED)
    except (AttributeError, curses.error):
        yield
        return
    try:
        yield
    finally:
        curses.mousemask(previous)


def click():
    try:
        _, x, y, _, buttons = curses.getmouse()
    except (AttributeError, curses.error):
        return None
    if buttons & curses.BUTTON1_PRESSED:
        return x, y
    return None


def footer_key(text, x):
    """Map a click to the visible keyboard shortcut in a ' | ' action strip."""
    for item in text.split(" | "):
        if 0 <= x < len(item):
            shortcut = item.split()[0]
            if len(shortcut) == 1:
                return ord(shortcut)
            if shortcut == "Up/Down":
                return curses.KEY_UP if x < 3 else curses.KEY_DOWN
            if shortcut == "Left/Right":
                return curses.KEY_LEFT if x < 5 else curses.KEY_RIGHT
            return {"Esc": 27, "Enter": 10, "Space": 32}.get(shortcut)
        x -= len(item) + 3
    return None


def show(screen, title, rows, style, *, action=None, refresh=None, cancel_first=False, operation=None, active=None):
    """Show an opaque dialog. Only explicit activation returns True."""
    buttons = (action, "Cancel") if action else (("Refresh", "Close") if refresh else ("Close",))
    focus = int(cancel_first or refresh is not None)
    offset = 0
    previous = None
    previous_page = 0
    flush_input = active is not None
    while True:
        if active is not None and not active():
            return False
        height, width = screen.getmaxyx()
        if previous != (height, width):
            if previous:
                screen.erase()
            if operation is not None:
                focus, offset = 1, 0
            # Keep the dashboard in the background and replace its keyboard hints.
            for y in range(height - 1):
                screen.chgat(y, 0, curses.A_DIM)
            previous = height, width
        # Reserve the last column so drawing the border never scrolls the terminal.
        span = min(74, width - 1)
        left = (width - span) // 2
        small = span < 32 or height < 7
        hits = {}
        if small:
            screen.erase()
            screen.addstr(0, 0, "Resize or Esc to close"[:max(0, width - 1)], curses.A_BOLD)
        else:
            body = []
            for line, severity in rows:
                line = "".join(c if c.isprintable() else " " for c in line)
                for part in textwrap.wrap(line, span - 4, break_on_hyphens=False) or [""]:
                    body.append((part, severity))
            if operation is not None:
                # The host already validated printable ASCII. Word wrapping
                # could silently discard significant spaces in a command.
                size = span - 4
                body.extend((operation[i:i + size], "info") for i in range(0, len(operation), size))
            page = min(height - 4, max(3, len(body), previous_page))
            previous_page = page
            offset = max(0, min(offset, len(body) - page))
            top = (height - page - 4) // 2
            more = operation is not None and offset + page < len(body)
            border = style("label", bold=True)
            if top + page + 4 < height:
                hint = "Tab select   Enter confirm   Esc close" if width > 39 else "Tab select  Esc close"
                screen.addstr(height - 1, 0, hint.ljust(width - 1), style("info"))

            def draw(row, text, attr):
                try:
                    screen.addstr(top + row, left, text, attr)
                except curses.error:
                    if active is not None:
                        raise  # An incomplete operation must never be approved.
                    # A resize or a wide character can exceed the last terminal cell.
                    pass

            heading = (" " + title + " ")[:span - 7]
            draw(0, "+" + heading.ljust(span - 7, "-") + "[x]--+", border)
            visible = body[offset:offset + page]
            for i in range(page):
                line, severity = visible[i] if i < len(visible) else ("", "muted")
                draw(i + 1, "| " + line.ljust(span - 4) + " |", style(severity))
            hint = f" Up/Down {offset + 1}-{offset + page}/{len(body)} " if len(body) > page else ""
            draw(page + 1, "|" + hint.ljust(span - 2, "-") + "|", border)
            draw(page + 2, "|" + " " * (span - 2) + "|", border)
            draw(page + 3, "+" + "-" * (span - 2) + "+", border)
            x = left + span - 2
            for index in reversed(range(len(buttons))):
                label = "Read more" if more and not index else buttons[index]
                text = f"[ {label} ]"
                x -= len(text)
                attr = curses.A_BOLD | curses.A_REVERSE if index == focus else style("info")
                screen.addstr(top + page + 2, x, text, attr)
                hits[index] = range(x, x + len(text))
                x -= 1
        screen.refresh()
        if flush_input:
            # Ignore keystrokes meant for AGY before the host took the terminal.
            curses.flushinp()
            flush_input = False
        key = screen.getch()
        if key in (27, curses.KEY_EXIT, ord("q"), ord("Q")) or (active is not None and key in (3, 4)):
            return False
        if key == -1:
            if active is None:
                time.sleep(.1)
            continue
        if key == curses.KEY_MOUSE:
            point = click()
            if not point or small:
                continue
            x, y = point
            if y == top and left + span - 6 <= x < left + span - 3:
                return False
            if y == top + page + 1 and hint and left < x < left + 9:
                offset += -1 if x < left + 4 else 1
                continue
            hit = next((i for i, area in hits.items() if x in area), None)
            if y != top + page + 2 or hit is None:
                continue
            focus, key = hit, 10
        if small:
            continue
        if key in (9, curses.KEY_BTAB, curses.KEY_LEFT, curses.KEY_RIGHT):
            focus = (focus + 1) % len(buttons)
        elif key in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE):
            offset -= page if key == curses.KEY_PPAGE else 1
        elif key in (curses.KEY_DOWN, ord("j"), curses.KEY_NPAGE):
            offset += page if key == curses.KEY_NPAGE else 1
        elif refresh and key in (ord("r"), ord("R")):
            rows = refresh()
        elif key in (10, 13, curses.KEY_ENTER, ord(" ")):
            if focus or len(buttons) == 1:
                return False
            if more:
                offset += page
                focus = 1
                continue
            if not refresh:
                return True
            rows = refresh()
