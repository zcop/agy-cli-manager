"""Test the setup command and the manager's own dashboard without starting AGY."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from agy_cli_manager import cli, manager


class SetupCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name) / "manager")
        guard = patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess"))
        guard.start()
        self.addCleanup(guard.stop)

    def invoke(self, *args, status=0):
        argv = ["agy-cli-manager", "--root", str(self.paths.root), "setup", *args]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(), status)
        return json.loads(output.getvalue()) if "--json" in args else output.getvalue()

    def test_bare_setup_interactive_only_in_a_terminal(self):
        with (patch.object(sys.stdin, "isatty", return_value=True),
              patch.object(sys.stdout, "isatty", return_value=True),
              patch.object(cli.curses, "wrapper", return_value="Cancelled") as menu):
            # redirect_stdout uses a non-TTY stream, as when piping to a file.
            self.assertIn("Balanced", self.invoke())
            menu.assert_not_called()
            argv = ["agy-cli-manager", "--root", str(self.paths.root), "setup"]
            with patch.object(sys, "argv", argv), patch("builtins.print"):
                self.assertEqual(cli.main(), 0)
            menu.assert_called_once_with(cli._setup_dashboard, self.paths, standalone=True)
        self.assertFalse(self.paths.root.exists())

    def test_read_only_default_and_blocked_save(self):
        preview = self.invoke("--json")
        self.assertEqual(preview["preset"], "balanced")
        self.assertFalse(preview["applied"])
        self.assertTrue(preview["blockers"])
        blocked = self.invoke("--preset", "balanced", "--json", status=1)
        self.assertEqual(blocked, preview)
        self.assertIn("share-history", self.invoke("--preview"))
        self.assertFalse(self.paths.root.exists())

    def test_custom_override_preview_and_manual_save(self):
        preview = self.invoke("--preset", "custom", "--threshold", "12.5", "--at-threshold", "idle",
                              "--on-exhaustion", "switch", "--continuation", "automatic",
                              "--include-tool-work", "--preview", "--json")
        self.assertEqual(preview["settings"], dict(threshold_percent=12.5, at_threshold="idle",
                                                   on_exhaustion="switch", resume="automatic",
                                                   include_tool_work=True))
        self.assertFalse(self.paths.root.exists())
        self.assertTrue(self.invoke("--preset", "manual", "--json")["applied"])
        self.assertEqual(manager.load_state(self.paths)["switch_mode"], "manual")
        self.assertIn("Manual resume", self.invoke("--preset", "custom", "--preview"))

    def test_invalid_cli_combinations_leave_root_untouched(self):
        for args in (("--threshold", "20"), ("--preset", "balanced", "--at-threshold", "immediate"),
                     ("--preset", "custom"), ("--preset", "custom", "--threshold", "nan"),
                     ("--preset", "custom", "--continuation", "manual", "--include-tool-work"),
                     ("--preset", "custom", "--on-exhaustion", "notify", "--continuation", "automatic")):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.invoke(*args)
            self.assertEqual(error.exception.code, 2)
        self.assertFalse(self.paths.root.exists())

    def menu(self, *keys, dashboard=False, size=(24, 80)):
        screen = Mock()
        screen.getmaxyx.return_value = size
        screen.getch.side_effect = keys
        with (patch.object(cli, "_init_dashboard_colors"), patch.object(cli.curses, "curs_set"),
              patch.object(cli, "_color_attr", return_value=0)):
            if dashboard:
                self.assertEqual(cli._dashboard(screen, self.paths), 0)
            else:
                cli._setup_dashboard(screen, self.paths)
        return "\n".join(call.args[2] for call in screen.addstr.call_args_list)

    def test_missing_accounts_explain_blockers_instead_of_saving(self):
        text = self.menu(10, ord("s"), *[ord("j")] * 24, 27, 27, size=(13, 48))
        self.assertIn("Balanced (recommended)", text)
        self.assertIn("Setup incomplete", text)
        self.assertIn("H shared history", text)
        self.assertIn("open Accounts", text)
        self.assertNotIn("share-history --apply", text)
        self.assertNotIn("S save settings", text)
        self.assertFalse(self.paths.root.exists())

    def test_review_draws_separate_columns_and_keeps_cli_json_plain(self):
        screen = Mock()
        screen.getmaxyx.return_value = (24, 80)
        screen.getch.side_effect = [ord("k"), 10, 27, 27]
        with patch.object(cli, "_color_attr", return_value=0):
            cli._setup_dashboard(screen, self.paths)
        cells = [call.args[:3] for call in screen.addstr.call_args_list]
        y, x, heading = next(cell for cell in cells if cell[2].startswith("Interrupted chats"))
        self.assertEqual(x, 0)
        self.assertTrue(heading.endswith(" | "))
        self.assertTrue(any(row == y and col == len(heading) and text.startswith("Manual resume")
                            for row, col, text in cells))
        self.assertTrue(any(row == y + 1 and "-+-" in text for row, _, text in cells))
        self.assertTrue(any(text.startswith("S save settings") for _, _, text in cells))
        with patch.object(cli.shutil, "get_terminal_size", return_value=Mock(columns=80)):
            self.assertIn("-+-", self.invoke("--preset", "manual", "--preview"))
        with patch.object(cli.shutil, "get_terminal_size", return_value=Mock(columns=42)):
            narrow = self.invoke("--preset", "manual", "--preview")
            self.assertNotIn("-+-", narrow)
            self.assertIn("Manager switching\n  Manual,", narrow)
        data = self.invoke("--preset", "manual", "--preview", "--json")
        self.assertEqual(data["settings"]["resume"], "manual")
        self.assertFalse(self.paths.root.exists())

    def test_scrolling_into_a_note_keeps_its_heading_visible(self):
        for width in (42, 57):
            with self.subTest(width=width):
                screen = Mock()
                screen.getmaxyx.return_value = (9, width)
                screen.getch.side_effect = [ord("k"), 10, ord("j"), ord("q")]
                with patch.object(cli, "_color_attr", return_value=0):
                    cli._setup_dashboard(screen, self.paths)
                cells = [call.args[:3] for call in screen.addstr.call_args_list]
                self.assertIn((1, 0, "Manager switching"), cells)
        self.assertFalse(self.paths.root.exists())

    def test_dashboard_shortcut_works_before_login_and_requires_explicit_save(self):
        manager.update_features(self.paths, {"auto-refresh": False, "log-watch": False})
        original = self.paths.state_file.read_bytes()
        draft = [ord("1"), ord("k"), 10]
        text = self.menu(*draft, 27, 27, ord("q"), dashboard=True)
        self.assertIn("Review Manual", text)
        self.assertEqual(self.paths.state_file.read_bytes(), original)
        self.menu(*draft, ord("S"), ord("q"), dashboard=True)
        self.assertEqual(self.invoke("--preset", "custom", "--json", "--preview")["current"]["switch_mode"], "manual")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_custom_dashboard_controls_match_cli_choices(self):
        # Account and history eligibility are covered by test_failover_setup.
        with patch("agy_cli_manager.failover_setup._check_accounts"):
            self.invoke("--preset", "manual")
            before = self.paths.state_file.read_bytes()
            down, right = cli.curses.KEY_DOWN, cli.curses.KEY_RIGHT
            draft = [down, down, 10, right, down, right, down, right, down, down, right, 10]
            text = self.menu(*draft, 27, 27, 27)
            self.assertIn("Review Custom", text)
            self.assertIn("AGY may repeat", text)
            self.assertEqual(self.paths.state_file.read_bytes(), before)
            self.menu(*draft, ord("s"))
            self.assertEqual(self.invoke("--preset", "custom", "--preview", "--json")["settings"],
                             dict(threshold_percent=11, at_threshold="wait", on_exhaustion="switch",
                                  resume="automatic", include_tool_work=True))
            self.menu(10, ord("s"))
            self.assertEqual(manager.load_state(self.paths)["relay_settings"], dict(failover=True, continuation="text"))
