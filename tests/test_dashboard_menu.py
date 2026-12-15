"""Navigate the manager's menus on a fake screen with disposable accounts."""
import curses
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import ANY, Mock, call, patch

from agy_cli_manager import cli, dashboard_dialog, dashboard_menu, dashboard_relay, manager, profile_history
from agy_cli_manager.relay import server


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
        titles = ["Accounts", "Quota", "Failover", "Settings", "Relay"]
        menus = [dashboard_menu.Menu(group, "a") for group in range(len(titles))]
        for width in range(20, 180):
            closed = list(dashboard_menu.bar(width, None))
            for menu in [None, *menus]:
                items = list(dashboard_menu.bar(width, menu))
                opener = ("[Esc] ", "Close") if menu else ("[Tab] ", "Menu")
                self.assertEqual(items[0][1:3], opener)
                self.assertEqual(items[-1][1:3], ("[Q] ", "Quit"))
                if len(closed) == len(titles) + 2:
                    self.assertEqual(items[1:], closed[1:])
                end = 0
                for x, key, label, _ in items:
                    self.assertGreaterEqual(x, end)
                    end = x + len(key) + len(label)
                    self.assertLessEqual(end, width)
                if width >= 59:
                    self.assertEqual([item[2] for item in items[1:-1]], titles)
                if width >= 79:
                    self.assertEqual([item[1].strip() for item in items[1:-1]],
                                     ["[F2]", "[F3]", "[F4]", "[F5]", "[F6]"])

    def test_each_enabled_shortcut_dispatches_its_own_key(self):
        keys = []
        for index, (_, items) in enumerate(dashboard_menu.GROUPS):
            for row, (shortcut, _, _) in enumerate(items):
                if shortcut == "P":
                    continue
                menu = dashboard_menu.Menu(index, "a", row)
                self.assertEqual(dashboard_menu.navigate(menu, 10, "a"), (None, ord(shortcut)))
                keys.append(shortcut)
        self.assertCountEqual(keys, "NIAREMCDVUFB1?WHGSTY2L37465")
        self.assertEqual(len(keys), len(set(keys)))

    def test_relay_menu_is_reachable_by_function_key_and_arrow_keys(self):
        relay, action = dashboard_menu.navigate(None, curses.KEY_F6, "b")
        self.assertIsNone(action)
        self.assertEqual([shortcut for shortcut, _, _ in relay.items], ["2", "L", "3", "7", "4", "6", "5"])
        settings, _ = dashboard_menu.navigate(None, curses.KEY_F5, "b")
        self.assertEqual(dashboard_menu.navigate(settings, curses.KEY_RIGHT, "b"), (relay, None))
        self.assertEqual(dashboard_menu.navigate(None, curses.KEY_BTAB, "b"), (relay, None))
        self.assertEqual(dashboard_menu.navigate(relay, curses.KEY_RIGHT, "b"),
                         dashboard_menu.navigate(None, curses.KEY_F2, "b"))
        with patch.object(cli, "_relay_settings_dashboard", return_value="Cancelled") as settings_dialog:
            self.dashboard(curses.KEY_F6, curses.KEY_DOWN, 10, ord("L"))
        self.assertEqual(settings_dialog.call_args_list, [call(ANY, self.paths)] * 2)
        self.activate.assert_not_called()

    def test_launch_confirms_the_active_account_and_returns_to_the_dashboard(self):
        original = self.paths.state_file.read_bytes()
        frames = []
        with patch.object(server, "main", return_value=0) as run:
            self.dashboard(curses.KEY_DOWN, curses.KEY_F6, 10, 27, ord("2"), 10, frames=frames)
        run.assert_called_once_with([], root=self.paths.root)
        self.assertIn("Active account   a", "\n".join(frames[3]))
        self.assertIn("send project", "\n".join(frames[3]))
        self.assertIn("/quit", "\n".join(frames[3]))
        self.assertIn("Relay chat closed.", frames[-1][-1])
        self.activate.assert_not_called()
        self.assertEqual(original, self.paths.state_file.read_bytes())

    def test_launch_failure_or_interrupt_restores_dashboard(self):
        with patch.object(server, "main", side_effect=[KeyboardInterrupt(), OSError("missing AGY"), 7]):
            text = self.dashboard(*[ord("2"), 10] * 3)
        self.assertIn("Relay action interrupted.", text)
        self.assertIn("Relay error: missing AGY", text)
        self.assertIn("AGY exited with code 7", text)
        self.activate.assert_not_called()

    def test_no_launch_if_account_changed_or_the_confirmation_is_hidden(self):
        def switch_while_reviewing(*args, **kwargs):
            manager.save_state(self.paths, dict(manager.load_state(self.paths), active="b"))
            return True

        with patch.object(server, "main") as run:
            self.dashboard(ord("2"), 10, 27, size=(6, 28))
            with patch.object(dashboard_dialog, "show", side_effect=switch_while_reviewing):
                self.assertIn("Review the launch again", self.dashboard(ord("2")))
            run.assert_not_called()

    def test_relay_toggle_defaults_to_cancel_and_local_checks_work_while_off(self):
        state = manager.load_state(self.paths)
        state["relay_graceful_pending"] = {"automatic": True}
        manager.save_state(self.paths, state)
        self.dashboard(ord("5"), 10)
        self.assertTrue(manager.get_features(self.paths)["relay"])
        self.assertIn("relay_graceful_pending", manager.load_state(self.paths))
        with (patch.object(server, "main") as run,
              patch.object(dashboard_relay, "requirements", return_value=[("Checked", "good")]) as checks):
            text = self.dashboard(curses.KEY_F6, curses.KEY_UP, 10, 9, 10, ord("2"), ord("4"), ord("r"), 27)
        self.assertIn("Relay is disabled", text)
        self.assertEqual(checks.call_count, 2)
        self.assertNotIn("relay_graceful_pending", manager.load_state(self.paths))
        self.assertFalse(manager.get_features(self.paths)["relay"])
        run.assert_not_called()
        self.dashboard(ord("5"), 10)
        self.assertTrue(manager.get_features(self.paths)["relay"])
        self.assertFalse(manager.get_features(self.paths)["auto-refresh"])

    def test_clicking_a_standby_selects_it_and_mouse_can_open_and_cancel_a_chat(self):
        frames = []
        self.dashboard(curses.KEY_F6, 10, 27, frames=frames)

        def find(frame, label):
            y, line = next((y, line) for y, line in enumerate(frame) if label in line)
            return 0, line.index(label), y, 0, curses.BUTTON1_PRESSED

        clicks = [find(frames[0], "standby"), find(frames[0], "[F6]"),
                  find(frames[1], "Start AGY"), find(frames[2], "Cancel")]
        mouse_frames = []
        with (patch.object(curses, "getmouse", side_effect=clicks),
              patch.object(curses, "mousemask", return_value=(1, 0)) as mask,
              patch.object(server, "main") as run):
            self.dashboard(*[curses.KEY_MOUSE] * len(clicks), frames=mouse_frames)
        self.assertIn("Chat launch cancelled.", mouse_frames[-1][-1])
        self.assertTrue(any(line.split()[:2] == [">", "b"] for line in mouse_frames[-1]))
        self.assertEqual(mask.call_args_list, [call(curses.BUTTON1_PRESSED), call(0)])
        self.activate.assert_not_called()
        run.assert_not_called()

    def test_mouse_changes_relay_settings_only_after_save(self):
        before = self.paths.state_file.read_bytes()
        with patch.object(dashboard_dialog, "click", side_effect=[(18, 2), (20, 3), (26, 23)]):
            self.dashboard(ord("L"), *[curses.KEY_MOUSE] * 3)
        self.assertEqual(self.paths.state_file.read_bytes(), before)
        with patch.object(dashboard_dialog, "click", side_effect=[(18, 2), (20, 3), (16, 23)]):
            self.dashboard(ord("L"), *[curses.KEY_MOUSE] * 3)
        self.assertEqual(manager.load_state(self.paths)["relay_settings"],
                         {"failover": True, "continuation": "off"})

    def test_mouse_can_review_a_preset_and_cancel_the_feature_editor(self):
        before = self.paths.state_file.read_bytes()
        with patch.object(dashboard_dialog, "click", side_effect=[(6, 3), (21, 23), (16, 5), (13, 23)]):
            text = self.dashboard(ord("1"), curses.KEY_MOUSE, curses.KEY_MOUSE, 27,
                                  ord("G"), curses.KEY_MOUSE, curses.KEY_MOUSE)
        self.assertIn("Review Manual", text)
        self.assertIn("Feature changes cancelled", text)
        self.assertEqual(self.paths.state_file.read_bytes(), before)

    def test_sessions_scroll_and_refresh_only_on_request(self):
        with patch.object(dashboard_relay, "sessions", return_value=[(str(i), "info") for i in range(15)]) as view:
            text = self.dashboard(ord("3"), curses.KEY_NPAGE, curses.KEY_DOWN, ord("R"), 27, size=(10, 44))
        self.assertEqual(view.call_count, 2)
        self.assertIn("Active relay sessions", text)
        self.assertIn("8-13/15", text)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_approvals_remain_reachable_while_the_relay_holds_the_profile_lock(self):
        manager.update_features(self.paths, {"log-watch": True})
        with patch.object(cli, "poll_quota_logs", side_effect=BlockingIOError) as poll:
            text = self.dashboard(curses.KEY_F6, *[curses.KEY_DOWN] * 3, 10, 27, ord("7"), 27)
        self.assertFalse(poll.call_args.kwargs["blocking"])
        self.assertEqual(text.count("No requests awaiting confirmation"), 2)
        self.assertNotIn("Log-watch error", text)
        manager.update_features(self.paths, {"relay": False, "log-watch": False})
        self.assertIn("Relay is disabled", self.dashboard(ord("7")))

    def test_history_requires_explicit_consent_and_preserves_chats_when_unlinked(self):
        local = manager.account_dir(self.paths, "a") / profile_history.CONVERSATIONS
        local.mkdir(parents=True)
        name = "00000000-0000-0000-0000-000000000001.db"
        (local / name).write_bytes(b"test")
        before = self.paths.state_file.read_bytes()
        text = self.dashboard(curses.KEY_F4, curses.KEY_UP, 10, 10)
        self.assertIn("All saved accounts", text)
        self.assertIn("Chats to copy    1", text)
        self.assertEqual(self.paths.state_file.read_bytes(), before)
        self.assertFalse(local.is_symlink())
        with patch.object(profile_history, "_check_idle"):
            text = self.dashboard(ord("H"), 9, 10, 10)
            self.assertIn("Shared history enabled", text)
            self.assertIn("Keep the backup", text)
            self.assertEqual(len(list(self.paths.root.glob("history-backup-*"))), 1)
            shared = local.resolve()
            self.assertTrue(local.is_symlink())
            self.dashboard(ord("H"), 10)
            self.assertTrue(local.is_symlink())
            text = self.dashboard(ord("H"), curses.KEY_LEFT, 10, 10)
            self.assertIn("History links removed", text)
            self.assertFalse(local.is_symlink())
            self.assertEqual((shared / name).read_bytes(), b"test")

    def test_changed_history_preview_must_be_reviewed_again(self):
        def replace_profile(*args, **kwargs):
            if "action" not in kwargs:
                return False
            state = manager.load_state(self.paths)
            state["accounts"].pop("b")
            manager.save_state(self.paths, state)
            return True

        with patch.object(dashboard_dialog, "show", side_effect=replace_profile) as dialog:
            self.dashboard(ord("H"))
            self.assertIn("history changed", str(dialog.call_args))
        self.assertNotIn("shared_conversations", manager.load_state(self.paths))

    def test_history_from_setup_is_independent_of_saving_a_preset(self):
        with patch.object(profile_history, "_check_idle"):
            text = self.dashboard(ord("1"), 10, ord("H"), 9, 10, 10, ord("q"))
        self.assertIn("Press H to review", text)
        self.assertIn("Shared history enabled", text)
        self.assertIn("No failover preset saved", text)
        self.assertIn("shared_conversations", manager.load_state(self.paths))
        self.assertFalse(manager.get_features(self.paths)["auto-refresh"])

    def test_bar_clicks_match_visible_labels_and_keyboard_navigation(self):
        controls = {"Menu": 9, "Close": 27, "Setup": ord("1"), "Quit": ord("Q")}
        for width in (120, 80, 68, 42, 24):
            for menu in (None, dashboard_menu.Menu(4, "a")):
                for left, key, label, group in dashboard_menu.bar(width - 1, menu):
                    activation = controls[label] if group is None else dashboard_menu.FUNCTION_KEYS[group]
                    expected = dashboard_menu.navigate(menu, activation, "b")
                    for x in (left, left + len(key) + len(label) - 1):
                        with self.subTest(width=width, menu=menu, x=x, label=label):
                            self.assertEqual(dashboard_menu.click(menu, "b", width=width, height=24,
                                                                  action_y=2, anchor=0, x=x, y=2), expected)

    def test_popup_click_hits_the_painted_item_and_outside_click_only_closes(self):
        frames = []
        self.dashboard(curses.KEY_F6, 27, frames=frames)
        frame = frames[1]
        bar_y = next(i for i, line in enumerate(frame) if "[F6]" in line)
        anchor = frame[bar_y].index("[F6]")
        menu, _ = dashboard_menu.navigate(None, curses.KEY_F6, "a")

        def click(x, y, opened=menu):
            return dashboard_menu.click(opened, "a", width=80, height=24, action_y=bar_y, anchor=anchor, x=x, y=y)

        left = frame[bar_y + 1].index("+ Relay")
        right = frame[bar_y + 1].index("+", left + 1)
        for y, (shortcut, _, _) in enumerate(menu.items, bar_y + 2):
            self.assertIn(f" {shortcut} |", frame[y])
            for x in (left + 1, left + 3, right - 1):
                self.assertEqual(click(x, y), (None, ord(shortcut)))
        for x, y in ((left, bar_y + 2), (right, bar_y + 2), (left + 3, bar_y + 1), (1, 7), (70, 20)):
            self.assertEqual(click(x, y), (None, None))
            self.assertIsNone(click(x, y, opened=None))

    def test_popup_click_respects_scrolling_disabled_items_and_tiny_screens(self):
        menu = dashboard_menu.Menu(0, "a", 7)
        layout = dict(width=42, height=9, action_y=1, anchor=12)
        self.assertEqual(dashboard_menu.dropdown_geometry(42, 9, 2, 12, menu), (0, 39, 4, 4))
        self.assertEqual(dashboard_menu.click(menu, "a", x=3, y=3, **layout), (None, ord("E")))
        self.assertEqual(dashboard_menu.click(menu, "a", x=3, y=6, **layout), (None, ord("D")))
        settings = dashboard_menu.Menu(3, "a")
        self.assertEqual(dashboard_menu.click(settings, "a", x=3, y=4, **layout),
                         (dashboard_menu.Menu(3, "a", 1), None))
        for width, height in ((20, 9), (42, 5)):
            self.assertIsNone(dashboard_menu.dropdown_geometry(width, height, 2, 12, menu))
            self.assertEqual(dashboard_menu.click(menu, "a", width=width, height=height, action_y=1,
                                                  anchor=12, x=3, y=3), (None, None))

    def test_dropdown_overlays_the_existing_rows_and_escape_restores_the_page(self):
        frames = []
        self.dashboard(curses.KEY_DOWN, curses.KEY_RIGHT, curses.KEY_F2,
                       curses.KEY_RIGHT, curses.KEY_RIGHT, curses.KEY_RIGHT, curses.KEY_RIGHT, 27, frames=frames)
        _, _, before, *menus, restored = frames
        self.assertEqual(restored, before)
        self.assertEqual(len(menus), 5)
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
            self.dashboard(curses.KEY_F2, curses.KEY_F5, curses.KEY_F6, 27, size=(24, width), frames=frames)
            for frame, tab, label in [(frames[1], "[F2]", "Accounts"), (frames[2], "[F5]", "Settings"),
                                      (frames[3], "[F6]", "Relay")]:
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
        for key in dashboard_menu.FUNCTION_KEYS:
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
            text = self.dashboard(ord("\t"), 10, curses.KEY_F3, 10, curses.KEY_F6, ord("j"), 10)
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
