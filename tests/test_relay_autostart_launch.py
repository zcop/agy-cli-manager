"""Managed shell launches use a live scheduler lease and a private relay per chat."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

from agy_cli_manager import manager, monitor
from agy_cli_manager.relay import autostart, server


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay and monitor leases")
class RelayAutostartLaunchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        rc = self.home / ".bashrc"
        rc.write_text("# Test shell\n")
        rc.chmod(0o600)
        env = patch.dict(os.environ, HOME=str(self.home), AGY_BINARY="/bin/false")
        env.start()
        self.addCleanup(env.stop)
        self.paths = self.root("test manager")
        relay = patch.object(server, "main", return_value=0)
        self.run_relay = relay.start()
        self.addCleanup(relay.stop)

    def root(self, name):
        paths = manager.build_paths(self.home / name)
        manager.update_features(paths, {"relay": True, "auto-refresh": False, "log-watch": False})
        return paths

    def dashboard(self, paths):
        owner = monitor.Session(paths)
        self.addCleanup(owner.close)
        owner.connect()
        return owner

    def launch(self, paths, argv):
        with patch("subprocess.Popen", side_effect=AssertionError("Unexpected direct AGY launch")):
            return autostart.launch(paths, argv)

    def test_live_dashboard_preserves_workspace_arguments_and_exit_code(self):
        self.dashboard(self.paths)
        autostart.configure(self.paths, "enable")
        self.run_relay.assert_not_called()
        project = self.home / "project directory"
        project.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(project)
        argv = ["--model", "demo", "-p", "literal 'quote' $HOME", "--", "--version"]

        def chat(args, *, root):
            self.assertEqual(Path.cwd(), project)
            return 17

        self.run_relay.side_effect = chat
        self.assertEqual(self.launch(self.paths, argv.copy()), 17)
        self.run_relay.assert_called_once_with(argv, root=self.paths.root)

    def test_missing_owner_and_stale_record_never_authorize_a_launch(self):
        autostart.configure(self.paths, "enable")
        with self.assertRaises(ValueError):
            self.launch(self.paths, [])
        self.dashboard(self.paths).close()
        # The PID in the record is still alive, but it no longer owns the lease.
        with self.assertRaises(ValueError):
            self.launch(self.paths, [])
        self.run_relay.assert_not_called()

    def test_stopping_or_damaged_record_blocks_launch_even_with_a_lease(self):
        autostart.configure(self.paths, "enable")
        self.dashboard(self.paths)
        for record in (json.dumps({"pid": os.getpid(), "status": "stopping"}), "{"):
            with self.subTest(record=record):
                (self.paths.root / "monitor.json").write_text(record)
                with self.assertRaises(ValueError):
                    self.launch(self.paths, [])
        self.run_relay.assert_not_called()

    def test_another_manager_root_cannot_supply_or_reuse_the_lease(self):
        other = self.root("other")
        autostart.configure(self.paths, "enable")
        self.dashboard(other)
        with self.assertRaises(ValueError):
            self.launch(self.paths, [])
        with self.assertRaises(ValueError):
            self.launch(other, [])
        self.run_relay.assert_not_called()

    def test_routing_and_relay_must_both_be_enabled(self):
        self.dashboard(self.paths)
        with self.assertRaises(ValueError):
            self.launch(self.paths, [])
        autostart.configure(self.paths, "enable")
        manager.update_features(self.paths, {"relay": False})
        with self.assertRaises(ValueError):
            self.launch(self.paths, [])
        manager.update_features(self.paths, {"relay": True})
        autostart.configure(self.paths, "disable")
        with self.assertRaises(ValueError):
            self.launch(self.paths, [])
        self.run_relay.assert_not_called()

    def test_detach_keeps_routing_available_until_the_monitor_stops(self):
        autostart.configure(self.paths, "enable")
        owner = self.dashboard(self.paths)
        self.assertEqual(self.launch(self.paths, []), 0)
        self.addCleanup(monitor.stop, self.paths)
        owner.detach()
        self.assertEqual(self.launch(self.paths, []), 0)
        self.assertEqual(monitor.stop(self.paths)["status"], "stopped")
        with self.assertRaises(ValueError):
            self.launch(self.paths, [])
        self.assertEqual(self.run_relay.call_args_list, [call([], root=self.paths.root)] * 2)

    def test_relay_failure_does_not_retry_or_bypass_isolation(self):
        autostart.configure(self.paths, "enable")
        self.dashboard(self.paths)
        self.run_relay.side_effect = ValueError("Cannot isolate frontend")
        with self.assertRaisesRegex(ValueError, "Cannot isolate frontend"):
            self.launch(self.paths, [])
        self.run_relay.assert_called_once_with([], root=self.paths.root)
