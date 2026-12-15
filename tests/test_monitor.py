"""Detached scheduling with disposable profiles and no AGY subprocesses."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

from agy_cli_manager import cli, manager, monitor, quota_checks, watch
from agy_cli_manager.relay import coordination


@unittest.skipUnless(os.name == "posix", "Detached monitoring uses Unix file locks")
class MonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = manager.build_paths(root / "manager")
        self.live = root / "live" / ".gemini"
        self.live.mkdir(parents=True)
        manager.ensure_layout(self.paths)
        manager.save_state(self.paths, dict(
            active=None, accounts={}, live_dir=str(self.live), switch_mode="manual",
            credential_backend="file", features={"auto-refresh": False, "relay": False},
        ))

    def session(self):
        session = monitor.Session(self.paths)
        self.addCleanup(session.close)
        session.connect()
        return session

    def dashboard(self, *keys):
        screen = Mock()
        screen.getmaxyx.return_value = (24, 100)
        screen.getch.side_effect = (key() if callable(key) else key for key in keys)
        output = io.StringIO()
        with (patch.object(sys, "stdout", output), patch.object(output, "isatty", return_value=True),
              patch.object(sys.stdin, "isatty", return_value=True),
              patch.object(cli.curses, "wrapper", side_effect=lambda fn, *args: fn(screen, *args)),
              patch.object(cli.curses, "curs_set"), patch.object(cli, "_init_dashboard_colors"),
              patch.object(cli, "_color_attr", return_value=0)):
            self.assertEqual(cli.run_dashboard(self.paths), 0)
        return output.getvalue(), "\n".join(c.args[2] for c in screen.addstr.call_args_list)

    def test_detach_key_waits_for_check_and_quit_after_reconnect_stops_monitor(self):
        self.addCleanup(monitor.stop, self.paths)

        def detach_during_check():
            check.call_args.args[2].put(dict(account="demo", ok=True))
            return 4

        with (patch.object(cli, "_pick_auto_refresh_target", return_value=("demo", None)),
              patch.object(cli, "_start_usage_refresh_worker") as check):
            output, _ = self.dashboard(ord("t"), detach_during_check, -1)
        check.assert_called_once()
        self.assertIn(f"--root {self.paths.root} monitor stop", output)
        self.assertNotIn("relay run", output)
        self.assertNotIn("type -t agy", output)
        self.assertEqual(monitor.status(self.paths)["status"], "running")
        with (patch.object(cli, "_pick_auto_refresh_target") as select, patch.object(cli, "poll_quota_logs") as poll):
            output, text = self.dashboard(ord("Q"))
        select.assert_not_called()
        poll.assert_not_called()
        self.assertIn("Redraw: 10s", text)
        self.assertIn("Monitor stopped.", output)
        self.assertEqual(monitor.status(self.paths)["status"], "stopped")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux Bash relay")
    def test_detach_explains_how_to_check_the_calling_shell_before_launch(self):
        self.addCleanup(monitor.stop, self.paths)
        manager.update_features(self.paths, {"relay": True, "log-watch": False})
        output, _ = self.dashboard(4)
        self.assertIn(f"--root {self.paths.root} relay run", output)
        self.assertIn("source ~/.bashrc", output)
        self.assertIn("type -t agy", output)
        self.assertIn("'file', agy runs directly", output)
        self.assertNotIn("/relay help", output)

    def test_disabling_dashboard_leaves_background_monitor_alone(self):
        self.addCleanup(monitor.stop, self.paths)
        started = monitor.start(self.paths)
        with patch.object(cli, "_feature_dashboard", side_effect=lambda *_:
                          manager.update_features(self.paths, {"dashboard": False})):
            self.dashboard(ord("g"))
        self.assertEqual(monitor.status(self.paths), started)

    def test_cli_outlives_launcher_and_detects_exhaustion_without_relay_or_dashboard(self):
        manager.update_features(self.paths, {"dashboard": False})
        log = self.live / "antigravity-cli" / "cli.log"
        log.parent.mkdir()
        log.touch()
        self.addCleanup(monitor.stop, self.paths)

        def command(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, "-B", "-m", "agy_cli_manager.cli", "--root", str(self.paths.root),
                 "monitor", *args, "--json"], cwd=Path(manager.__file__).resolve().parents[1], timeout=10,
            ))

        self.assertEqual(command()["status"], "stopped")
        self.assertFalse((self.paths.root / "monitor.json").exists())
        started = command("start")
        self.assertEqual(command("status"), started)
        deadline = time.monotonic() + 6
        while not watch.get_log_watch_snapshot(self.paths)["initialized"]:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)
        log.write_text("Individual quota reached. Resets in 1h.\n")
        while watch.get_log_watch_snapshot(self.paths)["last_kind"] != "individual_quota":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)
        self.assertEqual(command("stop"), {"status": "stopped", "pid": None})

    def test_detach_transfers_dashboard_lease_and_reconnect_reuses_child(self):
        owner = self.session()
        self.assertEqual(monitor.status(self.paths), {"status": "dashboard", "pid": os.getpid()})
        with self.assertRaises(ValueError):
            monitor.start(self.paths)
        view = {"selected": "work", "page": 1}
        self.addCleanup(monitor.stop, self.paths)
        running = owner.detach(view)
        self.assertIsNone(owner.lease)
        self.assertEqual(running["status"], "running")
        self.assertNotEqual(running["pid"], os.getpid())
        self.assertEqual(os.getsid(running["pid"]), running["pid"])
        deadline = time.monotonic() + 4
        while not watch.get_log_watch_snapshot(self.paths)["initialized"]:
            self.assertLess(time.monotonic(), deadline, "Monitor did not poll the synthetic log directory")
            time.sleep(.05)
        self.assertEqual(watch.load_log_watch_state(self.paths.root)["live_dir"], str(self.live))
        self.assertEqual(monitor.status(self.paths), running)
        self.assertEqual(monitor.start(self.paths), running)
        attached = self.session()
        self.assertTrue(attached.background)
        self.assertIsNone(attached.lease)
        self.assertEqual(attached.view, view)
        self.assertEqual(attached.detach(), running)
        for _ in range(2):
            self.assertEqual(monitor.stop(self.paths), {"status": "stopped", "pid": None})
        attached.connect()
        self.assertIsNotNone(attached.lease)
        self.assertFalse(attached.background)

    def test_stale_pid_is_never_signalled_and_damaged_record_can_be_reclaimed(self):
        record = self.paths.root / "monitor.json"
        record.write_text(json.dumps(dict(status="running", pid=os.getpid())))
        with patch.object(os, "kill", side_effect=AssertionError("unexpected signal")):
            self.assertEqual(monitor.stop(self.paths), {"status": "stopped", "pid": None})
        record.write_text("{")
        owner = self.session()
        self.assertIsNotNone(owner.lease)
        self.assertEqual(monitor.status(self.paths)["status"], "dashboard")

    def test_failed_detach_keeps_foreground_owner(self):
        owner = self.session()
        with patch.object(subprocess, "Popen", side_effect=OSError("launch failed")):
            with self.assertRaises((ValueError, OSError)):
                owner.detach()
        self.assertIsNotNone(owner.lease)
        self.assertIsNone(self.session().lease)
        self.assertEqual(monitor.status(self.paths)["status"], "dashboard")

    def test_monitor_skips_account_refreshed_by_relay_before_lock_acquisition(self):
        token = manager.account_dir(self.paths, "work") / ".gemini" / manager.MANAGED_PROFILE_FILES[0]
        token.parent.mkdir(parents=True)
        token.write_text('{"token":{"access_token":"synthetic"}}')
        state = manager.load_state(self.paths)
        state.update(active="work", accounts={"work": {"enabled": True}},
                     features={"auto-refresh": True, "log-watch": False, "relay": True})
        manager.save_state(self.paths, state)
        acquire = manager.manager_lock

        def acquire_after_relay(paths):
            # Finish the relay's check just as the monitor tries to take the
            # manager lock. Both schedulers initially saw the same due account.
            if lock.call_count == 1:
                with coordination.admission(paths):
                    fresh = quota_checks.refresh_due_locked(paths, manager.load_state(paths), "/fake/relay")
                    self.assertFalse(manager._account_due_for_refresh(fresh["accounts"]["work"]))
            return acquire(paths)

        def native(argv, **kwargs):
            usage = "Gemini Models\tWeekly Limit Remaining\t80%\t2099-01-01T00:00:00Z"
            return subprocess.CompletedProcess(argv, 0, stdout="1.5.30" if argv[1] == "--version" else usage)

        with (patch.object(manager, "resolve_agy_binary", return_value="/fake/monitor"),
              patch.object(manager, "manager_lock", side_effect=acquire_after_relay) as lock,
              patch.object(subprocess, "run", side_effect=native) as run):
            monitor._tick(self.paths, {})
        probes = [c.args[0] for c in run.call_args_list if c.args[0][1] != "--version"]
        self.assertEqual(probes, [["/fake/relay", "usage", "--json"]])

    def test_scheduled_checks_recheck_eligibility_without_blocking_manual_refresh(self):
        manager.account_dir(self.paths, "work").mkdir()
        state = manager.load_state(self.paths)
        for enabled, accounts in (
            (False, {"work": {"enabled": True}}),
            (True, {"work": {"enabled": False}}),
            (True, {"work": {"next_live_check_at": "2099-01-01T00:00:00Z"}}),
        ):
            state["features"]["auto-refresh"] = enabled
            state["accounts"] = accounts
            manager.save_state(self.paths, state)
            with (self.subTest(enabled=enabled, accounts=accounts),
                  patch.object(manager, "_refresh_native_locked") as native,
                  patch.object(manager, "_extract_access_token") as token):
                self.assertIsNone(manager._refresh_usage(self.paths, "work", scheduled=True, agy_binary="/fake"))
                with patch.object(manager, "resolve_agy_binary", side_effect=ValueError("no CLI")):
                    self.assertIsNone(manager._refresh_usage(self.paths, "work", scheduled=True))
                native.assert_not_called()
                token.assert_not_called()
        with patch.object(manager, "_refresh_native_locked") as native:
            result = manager.refresh_account_usage(self.paths, "work", agy_binary="/fake")
            self.assertIs(result, native.return_value)
            native.assert_called_once()

    def test_tick_obeys_feature_changes_and_refresh_backoff_by_account(self):
        state = manager.load_state(self.paths)
        state["active"] = "work"
        state["accounts"] = {
            "work": {"enabled": True},
            "backup": {"enabled": True},
            "already-checked": {"enabled": True, "next_live_check_at": "2099-01-01T00:00:00Z"},
            "archived": {"enabled": False},
        }
        for name in state["accounts"]:
            manager.account_dir(self.paths, name).mkdir()
        manager.save_state(self.paths, state)
        backoff = {}
        with (patch.object(watch, "poll_quota_logs") as poll,
              patch.object(manager, "_refresh_usage", side_effect=[ValueError("offline"), None, None]) as refresh):
            monitor._tick(self.paths, backoff)
            poll.assert_called_once_with(self.paths, rotate=True)
            refresh.assert_not_called()
            manager.update_features(self.paths, {"auto-refresh": True, "log-watch": False})
            monitor._tick(self.paths, backoff)
            self.assertGreater(backoff["work"], time.time())
            monitor._tick(self.paths, backoff)
            backoff["work"] = 0
            monitor._tick(self.paths, backoff)
            self.assertEqual(backoff, {})
            manager.update_features(self.paths, {"auto-refresh": False})
            monitor._tick(self.paths, backoff)
            self.assertEqual(refresh.call_args_list, [
                call(self.paths, "work", scheduled=True), call(self.paths, "backup", scheduled=True),
                call(self.paths, "work", scheduled=True),
            ])
            poll.assert_called_once()

    def test_failed_log_poll_does_not_prevent_refresh_but_stop_does(self):
        manager.account_dir(self.paths, "work").mkdir()
        manager.update_features(self.paths, {"auto-refresh": True})
        with (patch.object(watch, "poll_quota_logs", side_effect=OSError("unreadable log")),
              patch.object(manager, "_refresh_usage") as refresh):
            monitor._tick(self.paths, {}, lambda: False)
            refresh.assert_not_called()
            monitor._tick(self.paths, {}, lambda: True)
            refresh.assert_called_once_with(self.paths, "work", scheduled=True)
