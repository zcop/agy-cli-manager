import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agy_cli_manager import cli, get_features, manager, update_features, watch


class FeatureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name))

    def command(self, *args):
        argv = ["agy-cli-manager", "--root", str(self.paths.root), *args]
        with patch("sys.argv", argv), patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(), 0)
            return out.getvalue()

    def test_flags_persist_only_in_target_root(self):
        before = get_features(self.paths)
        self.assertTrue(all(before.values()))
        result = json.loads(self.command("features", "disable", "auto-refresh", "relay", "--json"))
        expected = {**before, "auto-refresh": False, "relay": False}
        self.assertEqual(result["features"], expected)
        self.assertEqual(json.loads(self.command("features", "--json")), result)
        self.assertEqual(manager.get_status_snapshot(self.paths)["features"], expected)
        self.assertEqual(get_features(manager.build_paths(self.paths.root / "other")), before)
        self.command("features", "enable", "relay")
        self.assertEqual(get_features(self.paths), {**expected, "relay": True})

    def test_accounts_required_and_invalid_changes_are_atomic(self):
        before = get_features(self.paths)
        for invalid in ({"accounts": False}, {"unknown": True}, {"log-watch": 1}):
            with self.assertRaises(ValueError):
                update_features(self.paths, {"dashboard": False, **invalid})
            self.assertEqual(get_features(self.paths), before)
        state = manager.load_state(self.paths)
        state["features"] = {"accounts": False}
        manager.save_state(self.paths, state)
        self.assertTrue(get_features(self.paths)["accounts"])

    def test_accounts_only(self):
        update_features(self.paths, dict.fromkeys(manager.OPTIONAL_FEATURES, False))
        with patch.object(cli, "run_dashboard") as dashboard:
            self.assertEqual(self.command(), self.command("list"))
            dashboard.assert_not_called()
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            for args in (["dashboard"], ["proxy-dashboard"], ["watch", "--once"], ["relay", "run"]):
                with self.subTest(args=args), self.assertRaises(SystemExit) as ex:
                    self.command(*args)
                self.assertEqual(ex.exception.code, 2)
                self.assertIn("features enable", err.getvalue())
        self.assertTrue(json.loads(self.command("status", "--json"))["features"]["accounts"])

    def test_no_background_work_when_disabled(self):
        update_features(self.paths, {"auto-refresh": False, "log-watch": False})
        with patch.object(watch, "consume_log_events") as read, patch.object(manager, "ensure_active_account") as ensure:
            with self.assertRaisesRegex(ValueError, "log-watch is disabled"):
                watch.poll_quota_logs(self.paths)
            self.assertIsNone(manager.refresh_due_account(self.paths))
            self.assertIsNone(manager.pick_due_refresh_account(self.paths))
            self.assertEqual(json.loads(self.command("refresh-due", "--json"))["reason"], "auto_refresh_disabled")
            read.assert_not_called()
            ensure.assert_not_called()
        snapshot = {"features": get_features(self.paths), "accounts": {"demo": {}}}
        with patch.object(cli, "_account_due_for_refresh", return_value=True):
            self.assertEqual(cli._pick_auto_refresh_target(snapshot, manager.utc_now()), (None, None))

    def test_dashboard_draft_cancel_and_save(self):
        screen = Mock()
        screen.getmaxyx.return_value = (24, 90)
        for key, expected in [(27, True), (ord("s"), False)]:
            screen.getch.side_effect = [ord("j"), ord(" "), key]
            cli._feature_dashboard(screen, self.paths)
            self.assertEqual(get_features(self.paths)["log-watch"], expected)

    def test_running_relay_rechecks_before_worker(self):
        from agy_cli_manager.relay import server
        update_features(self.paths, {"relay": False})
        with patch.object(server, "worker_turn") as worker:
            with self.assertRaisesRegex(ValueError, "relay is disabled"):
                server.backend("agy", "hello", None, root=self.paths.root)
            worker.assert_not_called()

    def test_share_history_preview_works_without_relay(self):
        manager.set_live_dir(self.paths, self.paths.root / "live/.gemini")
        preview = json.loads(self.command("relay", "share-history", "--json"))
        update_features(self.paths, {"relay": False})
        with patch.dict("sys.modules", {"agy_cli_manager.relay.shared": None}):
            self.assertEqual(json.loads(self.command("share-history", "--json")), preview)
        self.assertFalse(preview["applied"])
        with patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit):
            self.command("relay", "share-history", "--json")
        self.assertIn("relay is disabled", err.getvalue())

    def test_reenabling_relay_does_not_revive_a_pending_switch(self):
        state = manager.load_state(self.paths)
        state["relay_graceful_pending"] = {"source": "a", "target": "b"}
        state["relay_graceful"] = {"mode": "manual"}
        state["relay_last_switch_stop"] = "previous"
        manager.save_state(self.paths, state)
        update_features(self.paths, {"relay": False})
        update_features(self.paths, {"relay": True})
        result = manager.load_state(self.paths)
        self.assertNotIn("relay_graceful_pending", result)
        self.assertNotEqual(result["relay_last_switch_stop"], "previous")
        self.assertEqual(result["relay_graceful"], state["relay_graceful"])
