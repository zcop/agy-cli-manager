"""Dashboard navigation. Menu selections use the existing keyboard actions."""
import curses
from dataclasses import dataclass, replace


PROXY_NOTICE = "Proxy settings are CLI only. Use agy-cli-manager proxy-list."
DISABLED = {"P"}

GROUPS = (
    ("Accounts", (
        ("N", "Sign in to an account", "Start AGY sign-in and save the profile under a new name."),
        ("I", "Import the live profile", "Save an existing AGY sign-in as a managed account."),
        ("A", "Activate selected account", "Make this account active. Restart any standalone AGY sessions to use it."),
        ("R", "Switch to a standby", "Let the manager choose an eligible standby and activate it now."),
        ("E", "Enable or disable account", "Include this profile in account selection or exclude it without removing it."),
        ("M", "Start a one-hour cooldown", "Record a failure and skip this account for one hour. If active, it is deselected."),
        ("C", "Clear cooldown and errors", "End this account's cooldown and clear the last saved error."),
        ("D", "Remove account...", "Confirm the account name to remove it. A private recovery copy is kept."),
    )),
    ("Quota", (
        ("V", "View cached quota pools", "See saved usage and reset times. Press U in that view to refresh."),
        ("U", "Refresh live usage", "Contact Google to check the selected account's current quota."),
        ("F", "Edit quota policy", "Choose which pools to monitor and how low they can go before a switch."),
        ("B", "Toggle quota policy", "Pause or resume quota-based switching without losing your pool selection."),
    )),
    ("Failover", (
        ("1", "Set up failover", "Choose a preset or customize when to switch and how interrupted chats resume."),
        ("?", "Preview next switch", "See what the manager would do using cached data. No profile will change."),
        ("W", "Change switching mode", "Choose whether the manager may switch accounts automatically."),
        ("H", "Shared chat history...", "Preview sharing conversations across saved profiles or review existing links."),
    )),
    ("Settings", (
        ("G", "Manage features", "Turn optional features on or off, including the relay and scheduled usage checks."),
        ("P", "Account proxies (CLI only)", PROXY_NOTICE),
        ("S", "Change sort order", "Cycle through account age, quota and reset time in both directions."),
        ("T", "Change redraw interval", "Cycle through 5, 10, 15 and 30 seconds. This only refreshes the local display."),
        ("Y", "Acknowledge AGY restart", "After restarting AGY, let the log watcher switch accounts again."),
    )),
    ("Relay", (
        ("2", "Start AGY with relay", "Open a chat in this folder with the active account. Quit AGY to return here."),
        ("L", "Relay settings", "Set how new relay chats handle quota exhaustion and interrupted tasks."),
        ("3", "Active sessions", "See open chats, activity and failover across your folders."),
        ("7", "Approvals", "Review a tool request after choosing Allow once in a relay chat."),
        ("4", "Check requirements", "Check local relay requirements without starting a chat."),
        ("6", "Automatic startup...", "Make agy open a relay chat in new Bash terminals while the manager runs."),
        ("5", "Enable or disable relay", "Choose whether you can start relay chats. Standalone AGY stays available."),
    )),
)
FUNCTION_KEYS = (curses.KEY_F2, curses.KEY_F3, curses.KEY_F4, curses.KEY_F5, curses.KEY_F6)
SHORTCUTS = {shortcut for _, items in GROUPS for shortcut, _, _ in items} | {"Q"}


@dataclass(frozen=True)
class Menu:
    group: int
    account: str | None
    row: int = 0

    @property
    def items(self):
        return GROUPS[self.group][1]


def navigate(menu: Menu | None, key: int, selected: str | None) -> tuple[Menu | None, int | None]:
    """Consume navigation and return an ordinary dashboard key for an action."""
    target = menu.account if menu else selected
    if key in FUNCTION_KEYS:
        group = FUNCTION_KEYS.index(key)
        if menu and menu.group == group:
            return None, None
        return Menu(group, target), None
    if key in (9, curses.KEY_BTAB) or (menu and key in (curses.KEY_LEFT, curses.KEY_RIGHT)):
        step = -1 if key in (curses.KEY_BTAB, curses.KEY_LEFT) else 1
        start = menu.group if menu else (-1 if step == 1 else 0)
        return Menu((start + step) % len(GROUPS), target), None
    if menu is None:
        return None, key
    if key in (27, curses.KEY_EXIT):
        return None, None
    if key in (curses.KEY_DOWN, ord("j"), ord("J"), curses.KEY_UP, ord("k"), ord("K")):
        step = 1 if key in (curses.KEY_DOWN, ord("j"), ord("J")) else -1
        return replace(menu, row=(menu.row + step) % len(menu.items)), None
    if key in (10, 13, curses.KEY_ENTER):
        key = ord(menu.items[menu.row][0])
    if 0 <= key < 128 and chr(key).upper() in SHORTCUTS:
        if chr(key).upper() in DISABLED:
            return menu, None
        return None, key
    return menu, None


def bar(width: int, menu: Menu | None):
    """Keep each key and label together, dropping function keys first on narrow screens."""
    tabs = [(f"F{i + 2}", name, i) for i, (name, _) in enumerate(GROUPS)]
    opener = ("Esc", "Close", None) if menu else ("Tab", "Menu", None)
    tab_start = len("[Esc] Close ")  # Keep the tabs stationary as the first label changes.
    quit_item = ("Q", "Quit", None)
    compact = [(None, label, i) for _, label, i in tabs]
    current = [tabs[menu.group]] if menu else [("1", "Setup", None)]
    # Tighten spacing before hiding shortcuts so all five tabs fit at 80 columns.
    for groups, gap in ((tabs, 2), (tabs, 1), (compact, 2), (compact, 1), (current, 2), ([], 2)):
        items = [opener, *groups, quit_item]
        labels = [(f"[{key}] " if key else "", name, i) for key, name, i in items]
        if gap == 1:
            labels = [(key.rstrip() if i is not None else key, name, i) for key, name, i in labels]
        used = tab_start + sum(len(key) + len(name) for key, name, _ in labels[1:])
        if used + gap * len(groups) <= width:
            break
    x = 0
    for key, name, i in labels:
        if name == "Quit":
            x = max(x, width - len(key) - len(name))
        if x + len(key) + len(name) <= width:
            yield x, key, name, i
        x = tab_start if x == 0 else x + len(key) + len(name) + gap


def dropdown_geometry(width: int, height: int, y: int, anchor: int, menu: Menu):
    """Return left edge, inner width, first visible item and item count for a popup at y."""
    capacity = min(len(menu.items), height - y - 3)
    if capacity < 1 or width < 24:
        return None
    first = min(max(0, menu.row - capacity + 1), len(menu.items) - capacity)
    inner = width - 3 if width < 45 else 34
    return min(anchor, width - inner - 3), inner, first, capacity


def click(menu: Menu | None, selected: str | None, *, width: int, height: int,
          action_y: int, anchor: int, x: int, y: int) -> tuple[Menu | None, int | None] | None:
    """Route a click through keyboard navigation. Only unhandled clicks return None."""
    if y == action_y:
        for left, key, label, group in bar(width - 1, menu):
            if left <= x < left + len(key) + len(label):
                if group is not None:
                    return navigate(menu, FUNCTION_KEYS[group], selected)
                action = {"Menu": 9, "Close": 27, "Quit": ord("Q"), "Setup": ord("1")}[label]
                return navigate(menu, action, selected)
        return None, None
    if menu is None:
        return None
    geometry = dropdown_geometry(width, height, action_y + 1, anchor, menu)
    if geometry:
        left, inner, first, count = geometry
        row = y - action_y - 2
        if left < x <= left + inner and 0 <= row < count:
            return navigate(replace(menu, row=first + row), curses.KEY_ENTER, selected)
    # Clicking away dismisses the popup without also acting on the row behind it.
    return None, None
