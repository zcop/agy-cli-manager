"""Navigate the manager's menus on a fake screen with disposable accounts."""
import curses
from pathlib import Path
import tempfile
import unittest
from unittest.mock import ANY, Mock, call, patch

from agy_cli_manager import cli, dashboard_menu, manager


class DashboardMenuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name) / "manager")
        for name in ("a", "b"):
            token = manager.account_dir(self.paths, name) / ".gemini" / manager.MANAGED_PROFILE_FILES[0]
            token.parent.mkdir(parents=True)
            token.write_text('{"token":{"access_token":"synthetic"}}')
        manager.save_state(self.paths, dict(
            active="a", accounts={"a": {"enabled": True}, "b": {"enabled": True}},
            live_dir=str(Path(tmp.name) / "live/.gemini"), credential_backend="file",
            features={"auto-refresh": False, "log-watch": False},
        ))
        self.activate = Mock(return_value="a")

    def dashboard(self, *keys, size=(24, 80), frames=None):
        screen = Mock()
        screen.getmaxyx.return_value = size
        screen.getch.side_effect = [*keys, ord("q")]
        if frames is not None:
            height, width = size
            rows = []

            def erase():
                rows[:] = [" " * width] * height

            def paint(y, x, text, attr):
                rows[y] = rows[y][:x] + text + rows[y][x + len(text):]

            screen.erase.side_effect = erase
            screen.addstr.side_effect = paint
            screen.refresh.side_effect = lambda: frames.append(tuple(rows))
        with (patch.object(cli, "_init_dashboard_colors"), patch.object(curses, "curs_set"),
              patch.object(cli, "_color_attr", return_value=0),
              patch.object(cli, "switch_account", self.activate),
              patch.object(cli, "_run_dashboard_terminal_action", side_effect=lambda _, action: action()),
              patch("subprocess.Popen", side_effect=AssertionError("Unexpected subprocess"))):
            self.assertEqual(cli._dashboard(screen, self.paths), 0)
        return "\n".join(c.args[2] for c in screen.addstr.call_args_list)

    def test_tab_and_arrows_navigate_groups_and_dispatch_existing_commands(self):
        with (patch.object(cli, "_dashboard_import", return_value="Imported") as imported,
              patch.object(cli, "_failover_preview_dashboard") as preview,
              patch.object(cli, "_setup_dashboard", return_value="Cancelled") as setup):
            self.dashboard(ord("\t"), ord("\t"), curses.KEY_BTAB, curses.KEY_DOWN, 10,
                           ord("\t"), curses.KEY_RIGHT, curses.KEY_RIGHT, ord("j"), 13,
                           curses.KEY_F5, curses.KEY_LEFT, curses.KEY_ENTER)
        imported.assert_called_once_with(self.paths)
        preview.assert_called_once_with(ANY, self.paths)
        setup.assert_called_once_with(ANY, self.paths)
        self.activate.assert_not_called()

    def test_bar_keeps_complete_labels_on_one_line(self):
        menus = [dashboard_menu.Menu(group, "a") for group in range(4)]
        for width in range(20, 180):
            closed = list(dashboard_menu.bar(width, None))
            for menu in [None, *menus]:
                items = list(dashboard_menu.bar(width, menu))
                opener = ("[Esc] ", "Close") if menu else ("[Tab] ", "Menu")
                self.assertEqual(items[0][1:3], opener)
                self.assertEqual(items[-1][1:3], ("[Q] ", "Quit"))
                if len(closed) == 6:
                    self.assertEqual(items[1:], closed[1:])
                end = 0
                for x, key, label, _ in items:
                    self.assertGreaterEqual(x, end)
                    end = x + len(key) + len(label)
                    self.assertLessEqual(end, width)
                if width >= 79:
                    self.assertEqual([item[2] for item in items[1:-1]],
                                     ["Accounts", "Quota", "Failover", "Settings"])
                    self.assertTrue(all(item[1] for item in items))

    def test_each_enabled_shortcut_dispatches_its_own_key(self):
        keys = []
        for index, (_, items) in enumerate(dashboard_menu.GROUPS):
            for row, (shortcut, _, _) in enumerate(items):
                if shortcut == "P":
                    continue
                menu = dashboard_menu.Menu(index, "a", row)
                self.assertEqual(dashboard_menu.navigate(menu, 10, "a"), (None, ord(shortcut)))
                keys.append(shortcut)
        self.assertCountEqual(keys, "NIAREMCDVUFB1?WLGSTY")

    def test_dropdown_overlays_the_existing_rows_and_escape_restores_the_page(self):
        frames = []
        self.dashboard(curses.KEY_DOWN, curses.KEY_RIGHT, curses.KEY_F2,
                       curses.KEY_RIGHT, curses.KEY_RIGHT, curses.KEY_RIGHT, 27, frames=frames)
        _, _, before, *menus, restored = frames
        self.assertEqual(restored, before)
        self.assertEqual(len(menus), 4)
        self.activate.assert_not_called()
        table = next(i for i, row in enumerate(before) if row.startswith("Accounts"))
        selected = next(i for i, row in enumerate(before) if row.split()[:2] == [">", "b"])
        overview = next(i for i, row in enumerate(before) if row.startswith("Overview"))
        for frame in menus:
            self.assertTrue(frame[table].startswith("Accounts"))
            self.assertEqual(frame[selected].split()[:2], [">", "b"])
            self.assertEqual(frame[overview].rstrip(), before[overview].split(" | Left/Right")[0])
            self.assertEqual(frame[overview + 1], before[overview + 1])

    def test_dropdown_tracks_its_tab_and_moves_left_to_fit_the_right_edge(self):
        for width in (80, 120):
            frames = []
            self.dashboard(curses.KEY_F2, curses.KEY_F5, 27, size=(24, width), frames=frames)
            for frame, tab, label in [(frames[1], "[F2]", "Accounts"), (frames[2], "[F5]", "Settings")]:
                with self.subTest(width=width, label=label):
                    y = next(i for i, row in enumerate(frame) if tab in row)
                    anchor = frame[y].index(tab)
                    heading = frame[y + 1]
                    left = heading.index("+ " + label)
                    right = heading.index("+", left + 1)
                    self.assertGreater(left, 0)
                    popup_width = right - left + 1
                    self.assertLess(popup_width, width * 2 // 3)
                    self.assertEqual(left, min(anchor, width - 1 - popup_width))

    def test_active_function_key_closes_the_dropdown_without_dispatching(self):
        for key in (curses.KEY_F2, curses.KEY_F3, curses.KEY_F4, curses.KEY_F5):
            with self.subTest(key=key):
                frames = []
                self.dashboard(key, curses.KEY_DOWN, key, size=(14, 42), frames=frames)
                closed, opened, moved, restored = frames
                self.assertIn("[Tab] Menu", "\n".join(closed))
                for frame in (opened, moved):
                    self.assertIn("[Esc] Close", "\n".join(frame))
                self.assertEqual(restored, closed)
        self.activate.assert_not_called()

    def test_selected_action_and_help_fit_when_scrolling_or_resizing(self):
        wide = self.dashboard(curses.KEY_F3, curses.KEY_DOWN)
        self.assertIn("Contact Google", wide)
        narrow = self.dashboard(curses.KEY_F2, curses.KEY_UP, curses.KEY_RESIZE, size=(10, 42))
        self.assertIn("> Remove account...", narrow)
        self.assertIn("8/8", narrow)
        self.assertIn("Esc close", narrow)
        with patch.object(cli, "_confirm_remove_account") as confirm:
            small = self.dashboard(curses.KEY_F2, curses.KEY_UP, 10, 27, size=(8, 20))
            self.assertIn("Esc close", small)
            confirm.assert_not_called()

    def test_quota_menu_and_hotkey_use_the_same_selected_account(self):
        with patch.object(cli, "_quota_pools_dashboard") as pools:
            self.dashboard(curses.KEY_DOWN, curses.KEY_F3, ord("j"), ord("k"), 10, ord("v"))
        self.assertEqual(pools.call_args_list, [call(ANY, self.paths, "b")] * 2)
        self.activate.assert_not_called()

    def test_escape_closes_the_menu_without_moving_or_activating_an_account(self):
        self.dashboard(ord("\t"), curses.KEY_DOWN, curses.KEY_DOWN, 27)
        self.activate.assert_not_called()
        self.dashboard(curses.KEY_DOWN, curses.KEY_F2, curses.KEY_DOWN, curses.KEY_UP, 27, 10)
        self.activate.assert_called_once_with(self.paths, "b")

    def test_removal_still_requests_confirmation_for_the_selected_standby(self):
        with patch.object(cli, "_confirm_remove_account", return_value=None) as confirm:
            self.dashboard(ord("j"), curses.KEY_F2, *[curses.KEY_DOWN] * 7, 10)
        confirm.assert_called_once_with(self.paths, "b")
        self.assertIn("b", manager.load_state(self.paths)["accounts"])
        self.activate.assert_not_called()

    def test_empty_manager_and_disabled_relay_keep_their_guards(self):
        self.paths = manager.build_paths(self.paths.root.parent / "empty")
        manager.save_state(self.paths, dict(live_dir=str(self.paths.root / "live/.gemini"),
                                            features={"relay": False, "auto-refresh": False, "log-watch": False}))
        with (patch.object(cli, "_dashboard_login", return_value="Cancelled") as login,
              patch.object(cli, "_relay_settings_dashboard") as relay,
              patch.object(cli, "_quota_pools_dashboard") as pools):
            text = self.dashboard(ord("\t"), 10, curses.KEY_F3, 10, curses.KEY_F4, *[ord("j")] * 3, 10)
        login.assert_called_once_with(self.paths)
        self.assertIn("No accounts available", text)
        self.assertIn("Relay is disabled", text)
        relay.assert_not_called()
        pools.assert_not_called()

    def test_menu_respects_an_in_progress_usage_refresh(self):
        with (patch.object(cli, "_start_usage_refresh_worker") as refresh,
              patch.object(cli, "_setup_dashboard") as setup):
            text = self.dashboard(ord("u"), curses.KEY_F4, 10)
        refresh.assert_called_once_with(self.paths, "a", ANY, manual=True)
        setup.assert_not_called()
        self.assertIn("Refresh in progress for a", text)

    def test_refresh_cannot_redirect_a_menu_action_to_a_different_account(self):
        for removed in (False, True):
            # The refresh completes between opening Quota on a and pressing Enter.
            initial = manager.get_status_snapshot(self.paths)
            updated = manager.get_status_snapshot(self.paths)
            if removed:
                updated["accounts"].pop("a")
                updated["active"] = None
            else:
                updated["accounts"]["a"]["created_at"] = "2026-06-01T00:00:00Z"
                updated["accounts"]["b"]["created_at"] = "2026-01-01T00:00:00Z"

            def complete(paths, name, queue):
                queue.put({"account": name, "ok": True})

            with (self.subTest(removed=removed),
                  patch.object(cli, "_pick_auto_refresh_target", side_effect=[("a", None), (None, None)]),
                  patch.object(cli, "_start_usage_refresh_worker", side_effect=complete) as refresh,
                  patch.object(cli, "_refresh_dashboard_snapshot",
                               side_effect=lambda _: updated if refresh.called else initial),
                  patch.object(cli, "_quota_pools_dashboard") as pools):
                self.dashboard(curses.KEY_F3, 10)
                refresh.assert_called_once()
                if removed:
                    pools.assert_not_called()
                else:
                    pools.assert_called_once_with(ANY, self.paths, "a")
                self.activate.assert_not_called()

    def test_proxy_item_stays_dim_when_focused_and_cannot_dispatch(self):
        menu, _ = dashboard_menu.navigate(None, curses.KEY_F5, "a")
        focused, _ = dashboard_menu.navigate(menu, curses.KEY_DOWN, "a")
        self.assertEqual(focused.items[focused.row][:2], ("P", "Account proxies (CLI only)"))
        snapshot = manager.get_status_snapshot(self.paths)
        for current in (menu, focused):
            screen = Mock()
            screen.getmaxyx.return_value = (24, 80)
            with patch.object(cli, "_color_attr", return_value=0):
                cli._draw_dropdown(screen, 3, 0, current, snapshot, 16)
            attrs = [c.args[3] for c in screen.addstr.call_args_list
                     if "Account proxies" in c.args[2] or c.args[2].strip() == "P"]
            self.assertEqual(len(attrs), 2)
            self.assertTrue(all(attr & curses.A_DIM for attr in attrs))
            for key in (ord("P"), ord("p")):
                self.assertEqual(dashboard_menu.navigate(current, key, "a"), (current, None))
        for key in (10, 13, curses.KEY_ENTER):
            self.assertEqual(dashboard_menu.navigate(focused, key, "a"), (focused, None))

    def test_proxy_shortcut_keeps_saved_settings_and_points_to_cli(self):
        manager.set_account_proxy(self.paths, "b", url="http://127.0.0.1:8080")
        before = self.paths.state_file.read_bytes()
        with patch.object(cli, "_proxy_dashboard") as proxy:
            for key in (ord("P"), ord("p")):
                text = self.dashboard(curses.KEY_DOWN, key)
                self.assertIn("proxy-list", text)
            self.dashboard(curses.KEY_F5, curses.KEY_DOWN, 10, ord("p"), 27)
            proxy.assert_not_called()
        self.activate.assert_not_called()
        self.assertEqual(self.paths.state_file.read_bytes(), before)
