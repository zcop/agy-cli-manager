"""Interactive Bash routing in disposable homes with no AGY PTY or network."""
from contextlib import closing
import curses
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from agy_cli_manager import cli, manager, monitor
from agy_cli_manager.relay import autostart


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux Bash startup")
class StartupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.rc = self.home / ".bashrc"
        self.rc.write_bytes(b"# local settings\nexport KEEP_ME=yes")  # No trailing newline
        self.rc.chmod(0o600)
        self.paths = manager.build_paths(self.home / "root with 'quotes' and $variables")
        self.project = self.home / "project"
        self.project.mkdir()

    def command(self, *args):
        argv = ["agy-cli-manager", "--root", str(self.paths.root), "relay", "auto-start", *args, "--json"]
        with patch.object(sys, "argv", argv), patch.object(sys, "stdout", io.StringIO()) as out:
            self.assertEqual(cli.main(), 0)
        return json.loads(out.getvalue())

    def test_preview_is_local_and_repeated_setup_preserves_unrelated_edits(self):
        original = self.rc.read_bytes()
        preview = self.command("enable", "--preview")
        self.assertFalse(preview["enabled"])
        self.assertTrue(preview["would_change"])
        self.assertFalse(preview["changed"])
        self.assertEqual(self.rc.read_bytes(), original)
        self.assertFalse(self.paths.root.exists())
        self.assertTrue(self.command("enable")["changed"])
        self.assertFalse(self.command("enable")["changed"])
        self.assertEqual(self.rc.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.command()["current_install"])
        self.assertFalse(self.command()["ready"])
        self.assertEqual(self.rc.read_bytes().count(autostart._START), 1)
        self.assertTrue(self.command("disable", "--preview")["enabled"])
        with self.rc.open("ab") as out:
            out.write(b"\n# new settings\n")
        self.assertTrue(self.command("disable")["changed"])
        self.assertFalse(self.command("disable")["changed"])
        self.assertEqual(self.rc.read_bytes(), original + b"\n# new settings\n")

    def test_disabled_feature_and_broken_state_never_prevent_uninstall(self):
        self.rc.unlink()
        self.command("enable")
        self.assertEqual(self.rc.stat().st_mode & 0o777, 0o600)
        manager.update_features(self.paths, {"relay": False})
        self.assertFalse(self.command()["relay_enabled"])
        self.assertTrue(self.command("disable")["changed"])
        with self.assertRaisesRegex(ValueError, "disabled"):
            autostart.configure(self.paths, "enable")
        manager.update_features(self.paths, {"relay": True})
        self.command("enable")
        self.paths.state_file.write_text("{")
        self.assertFalse(self.command("disable")["enabled"])
        self.assertEqual(self.rc.read_bytes(), b"")

    def test_tui_asks_before_each_change_and_allows_removal_after_disabling_relay(self):
        screen = Mock()
        screen.getmaxyx.return_value = (24, 80)
        original = self.rc.read_bytes()
        with patch.object(cli, "_color_attr", return_value=0):
            screen.getch.side_effect = [10]
            cli._dashboard_relay_action(screen, self.paths, ord("6"))
            self.assertEqual(self.rc.read_bytes(), original)
            screen.getch.side_effect = [curses.KEY_LEFT, 10, 10]
            cli._dashboard_relay_action(screen, self.paths, ord("6"))
            self.assertTrue(self.command()["enabled"])
            manager.update_features(self.paths, {"relay": False})
            screen.getch.side_effect = [9, 10, 10]
            cli._dashboard_relay_action(screen, self.paths, ord("6"))
            self.assertEqual(self.rc.read_bytes(), original)

    def test_conflicting_or_modified_setup_is_never_overwritten(self):
        for data in (b"alias agy=/bin/false\n", b"function agy { :; }\n", b"agy() { :; }\n",
                     autostart._START, autostart._END):
            self.rc.write_bytes(data)
            with self.assertRaises(ValueError):
                autostart.configure(self.paths, "enable")
            self.assertEqual(self.rc.read_bytes(), data)
        self.rc.write_bytes(b"")
        self.command("enable")
        other = manager.build_paths(self.home / "different")
        with self.assertRaisesRegex(ValueError, "another manager root"):
            autostart.configure(other, "disable")
        edited = self.rc.read_bytes().replace(b"function agy", b"# extra\n    function agy")
        self.rc.write_bytes(edited)
        for action in ("enable", "disable"):
            with self.assertRaisesRegex(ValueError, "edited"):
                autostart.configure(self.paths, action)
            self.assertEqual(self.rc.read_bytes(), edited)

    def test_refuse_redirected_startup_files_and_failed_replacement(self):
        original = self.rc.read_bytes()
        with patch.object(os, "replace", side_effect=OSError("write failed")), self.assertRaises(OSError):
            autostart.configure(self.paths, "enable")
        self.assertEqual(self.rc.read_bytes(), original)
        self.assertFalse(list(self.home.glob(".agy-bashrc-*")))
        real = self.rc.rename(self.home / "original")
        self.rc.symlink_to(real)
        with self.assertRaises(ValueError):
            autostart.configure(self.paths, "enable")
        self.assertEqual(real.read_bytes(), original)

    def bash(self, script, *, interactive=True):
        # Pipes only. The native executable is a sentinel, never a real AGY.
        return subprocess.run(["/bin/bash", "--noprofile", "--rcfile", str(self.rc),
                               "-ic" if interactive else "-c", script],
                              env=dict(HOME=str(self.home), PATH=f"{self.home}:/usr/bin:/bin",
                                       PYTHONPATH=str(self.project), HISTFILE="/dev/null"),
                              cwd=self.project, stdin=subprocess.DEVNULL, text=True,
                              capture_output=True, timeout=10)

    def test_bash_selects_the_correct_root_and_never_falls_back_to_native(self):
        native = self.home / "agy"
        native.write_text("#!/bin/sh\ntouch native-was-called\nexit 99\n")
        native.chmod(0o700)
        (self.project / "agy_cli_manager.py").write_text("raise RuntimeError('untrusted import')")
        self.command("enable")
        status = self.bash("type -t agy; type -P agy; echo \"$KEEP_ME\"")
        self.assertEqual(status.stdout.splitlines(), ["function", str(native), "yes"])
        stopped = self.bash("agy")
        self.assertEqual(stopped.returncode, 2, stopped.stderr)
        self.assertIn("monitor start", stopped.stderr)
        manager.ensure_layout(self.paths)
        with closing(monitor.Session(self.paths)) as owner:
            owner.connect()
            blocked = self.bash("agy --mode plan")
            self.assertEqual(blocked.returncode, 2, blocked.stderr)
            self.assertIn("Relay cannot apply --mode", blocked.stderr)
        self.assertFalse((self.project / "native-was-called").exists())
        self.assertEqual(self.bash('source "$HOME/.bashrc"; type -t agy', interactive=False).stdout.strip(), "file")
        self.command("disable")
        self.assertEqual(self.bash("type -t agy").stdout.strip(), "file")

    def test_bash_arguments_are_forwarded_verbatim_in_the_project(self):
        fake = self.home / "launch ' script.py"
        fake.write_text("import json, os, sys\nprint(json.dumps([os.getcwd(), *sys.argv[1:]]))\n")
        with patch.object(autostart, "__file__", str(fake)):
            self.command("enable")
        proc = self.bash("""agy --conversation 'name with spaces' -p '$(touch injected) $HOME' "" """)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), [str(self.project), str(self.paths.root),
                         "--conversation", "name with spaces", "-p", "$(touch injected) $HOME", ""])
        self.assertFalse((self.project / "injected").exists())
