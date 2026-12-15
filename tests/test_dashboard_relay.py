"""The dashboard reads local relay metadata without starting or controlling AGY."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import dashboard_relay as view, manager
from agy_cli_manager.relay import doctor, runtime


class RelayViewsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name) / "manager")
        guard = patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess"))
        guard.start()
        self.addCleanup(guard.stop)

    def test_preview_on_first_run_leaves_storage_untouched(self):
        rows = view.requirements(self.paths)
        text = "\n".join(line for line, _ in rows)
        self.assertIn("Bubblewrap", text)
        self.assertIn("network isolation", text)
        self.assertNotIn(str(self.paths.root), text)
        self.assertTrue(view.sessions(self.paths))
        self.assertFalse(self.paths.root.exists())

    def test_requirements_highlight_failures_without_exposing_custom_paths(self):
        report = {"static_checks_passed": False, "checks": {"Linux": True, "agy executable": False},
                  "manager_root": "/private/folder", "agy_binary": "/private/binary"}
        with patch.object(doctor, "inspect_relay", return_value=report) as inspect:
            rows = view.requirements(self.paths)
        inspect.assert_called_once_with(self.paths.root)
        self.assertEqual(rows[0][1], "bad")
        self.assertIn(("Pass   | Linux", "good"), rows)
        self.assertIn(("Failed | agy executable", "bad"), rows)
        self.assertNotIn("/private", str(rows))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay registrations")
    def test_sessions_distinguish_live_chats_across_folders_and_ignore_stale_records(self):
        from agy_cli_manager.relay.server import workspace_dir

        workspace = workspace_dir(self.paths.root)
        busy = runtime.Registration(workspace, failover=True)
        idle = runtime.Registration(workspace)
        stopped = runtime.Registration(workspace.parent / "other-private-folder")
        busy.started = "2026-01-02T03:04:05+00:00"
        with busy.active(), idle.active(), stopped.active():
            stopped.stopped = True
            stopped.publish()
            busy.publish({"state": "busy", "phase": "permission", "request": "private-request"})
            rows = view.sessions(self.paths)
            self.assertEqual(rows[0], ("This folder (2)", "label"))
            self.assertIn(("Other folders (1)", "label"), rows)
            self.assertTrue(any("Idle" in line and line.endswith("Off") for line, _ in rows))
            line, style = next(row for row in rows if "Awaiting approval" in row[0])
            self.assertEqual(style, "warn")
            self.assertTrue(line.startswith("2026-01-02 03:04:05"))
            self.assertTrue(line.endswith("On"))
            self.assertIn("/relay restart", str(rows))
            self.assertNotIn("private", str(rows))
            self.assertNotIn(busy.id, str(rows))
            busy.publish({"state": "busy", "phase": "tool"})
            idle.publish({"state": "idle"})
            self.assertIn("Idle", str(view.sessions(self.paths)))
            idle.info.write_text('{"worker": ["private"]}')
            rows = view.sessions(self.paths)
            self.assertIn("Running a tool", str(rows))
            self.assertIn("Unknown session", str(rows))
            self.assertNotIn("private", str(rows))
        busy.slot.touch()
        busy.publish()
        self.assertIn("No relay chats are open", str(view.sessions(self.paths)))
        self.assertFalse(self.paths.state_file.exists())
