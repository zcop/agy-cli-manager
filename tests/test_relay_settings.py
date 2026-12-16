"""Relay settings persist per manager root and apply only to new launches."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from agy_cli_manager import cli, manager
from agy_cli_manager.relay import continuation, server, settings


class RelaySettingsTests(unittest.TestCase):
    defaults = {"failover": False, "continuation": "text"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name) / "manager")
        manager.save_state(self.paths, dict(live_dir=str(Path(tmp.name) / "live"), switch_mode="manual"))

    def invoke(self, *args, root=None):
        argv = ["agy-cli-manager", "--root", str(root or self.paths.root), "relay", *args]
        with (patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as out,
              patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess"))):
            self.assertEqual(cli.main(), 0)
        return json.loads(out.getvalue()) if "--json" in args else out.getvalue()

    def settings(self, *args, root=None):
        return self.invoke("settings", *args, "--json", root=root)

    def reject(self, *args):
        with (redirect_stderr(io.StringIO()), patch.object(server, "run") as launch,
              self.assertRaises(SystemExit) as error):
            self.invoke(*args)
        self.assertEqual(error.exception.code, 2)
        launch.assert_not_called()

    def launch_worker(self, *flags):
        with (patch.object(server, "resolve_agy_binary", return_value="fake-agy"),
              patch.object(server, "active_profile"), patch.object(server, "run", return_value=0) as run):
            self.invoke("run", *flags)
        run.assert_called_once()
        worker = run.call_args.args[-1]
        self.assertIsInstance(worker, server.ManagedWorker)
        return worker

    def launch(self, *flags):
        worker = self.launch_worker(*flags)
        mode = continuation.effective_mode(worker.failover, worker.continuation_mode, decisions=worker.decisions)
        return worker.failover, mode

    def test_show_edit_and_reset_are_local_to_one_root(self):
        rule = self.invoke("graceful", "--mode", "auto", "--json")["rule"]
        original = self.paths.state_file.read_bytes()
        self.assertEqual(self.settings(), self.defaults)
        self.assertIn("Automatic resume", self.invoke("settings"))
        self.assertEqual(self.paths.state_file.read_bytes(), original)
        self.assertEqual(self.settings("--failover", "on"), dict(failover=True, continuation="text"))
        self.assertEqual(self.settings("--continuation", "tools"), dict(failover=True, continuation="tools"))
        self.assertEqual(self.settings(root=self.paths.root.parent / "other"), self.defaults)
        self.assertEqual(self.settings("--failover", "off"), dict(failover=False, continuation="tools"))
        self.assertEqual(self.settings("--reset"), self.defaults)
        self.assertEqual(self.settings(), self.defaults)
        state = manager.load_state(self.paths)
        self.assertEqual(state["switch_mode"], "manual")
        self.assertEqual(state["relay_graceful"], rule)

    def test_plain_language_choices_preserve_old_commands_and_json(self):
        for name, old, title, example in [
            ("manual", "off", "Manual resume", "wait for you to resume"),
            ("before-reply-or-tools", "text", "Automatic resume", "editing a file"),
            ("including-tools", "tools", "Automatic resume", "run the same tests again"),
        ]:
            with self.subTest(name=name):
                expected = {"failover": True, "continuation": old}
                self.assertEqual(self.settings("--failover", "on", "--continuation", name), expected)
                self.assertEqual(self.settings("--continuation", old), expected)
                output = self.invoke("settings")
                self.assertIn("After failover", output)
                self.assertIn("Idle and finished chats wait for your next message.", output)
                self.assertIn(title, output)
                self.assertIn(example, output)
                if sys.platform.startswith("linux"):
                    self.settings("--continuation", "manual" if old != "off" else "including-tools")
                    self.assertEqual(self.launch("--continuation", name), (True, old))

    def test_help_explains_the_choices_for_saved_and_temporary_settings(self):
        for command in ("settings", "run"):
            with (self.subTest(command=command), redirect_stdout(io.StringIO()) as stdout,
                  self.assertRaises(SystemExit) as exit_code):
                cli.build_parser().parse_args(["relay", command, "--help"])
            self.assertEqual(exit_code.exception.code, 0)
            output = stdout.getvalue()
            self.assertIn("--continuation {manual,automatic}", output)
            self.assertIn("Manual resume", output)
            self.assertIn("Automatic resume", output)
            self.assertIn("--include-tool-work", output)
            self.assertIn("--task-timeout-seconds N", output)
            self.assertIn("--stream {compact,chat,full}", output)
            self.assertIn("--follow-up {queue,immediate}", output)
            self.assertIn("Queue is the recommended default.", " ".join(output.split()))
            self.assertIn(cli.FOLLOW_UP_WARNING, " ".join(output.split()))
            for tip in (*cli.STREAM_DESCRIPTIONS.values(), *cli.STREAM_WARNINGS.values(), cli.STREAM_THINKING):
                self.assertIn(tip, " ".join(output.split()))
            self.assertIn("Idle and finished chats wait", output)
            self.assertIn("AGY may repeat an action", output)

    def test_automatic_resume_and_tool_checkbox_are_independent(self):
        self.assertEqual(self.settings("--continuation", "automatic"), self.defaults)
        automatic = self.settings("--failover", "on", "--continuation", "automatic")
        self.assertEqual(automatic, {"failover": True, "continuation": "text"})
        opted_in = self.settings("--continuation", "automatic", "--include-tool-work")
        self.assertEqual(opted_in, {"failover": True, "continuation": "tools"})
        self.reject("settings", "--continuation", "manual", "--include-tool-work")
        self.reject("settings", "--reset", "--include-tool-work")
        self.assertEqual(self.settings(), opted_in)
        if sys.platform.startswith("linux"):
            self.assertEqual(self.launch("--continuation", "automatic"), (True, "text"))
            self.assertEqual(self.launch("--continuation", "manual"), (True, "off"))
            self.assertEqual(self.launch("--continuation", "automatic", "--include-tool-work"), (True, "tools"))
            self.reject("run", "--continuation", "manual", "--include-tool-work")
            self.reject("run", "--decisions", "--include-tool-work")
            self.reject("run", "--no-failover", "--include-tool-work")
        self.assertEqual(self.settings("--continuation", "automatic"), automatic)
        self.assertEqual(self.settings("--include-tool-work"), opted_in)

    def test_incomplete_or_invalid_records_cannot_enable_failover(self):
        state = manager.load_state(self.paths)
        for invalid in ({"failover": True}, {"failover": 1, "continuation": "tools"},
                        {"failover": True, "continuation": "unknown"},
                        {"failover": True, "continuation": "tools", "stream": True},
                        {"failover": True, "continuation": "tools", "stream": "unknown"},
                        {"failover": True, "continuation": "tools", "task_timeout_seconds": True}):
            with self.subTest(invalid=invalid):
                manager.save_state(self.paths, dict(state, relay_settings=invalid))
                self.assertEqual(self.settings(), self.defaults)

    def test_chat_stream_is_opt_in_and_preserves_other_settings(self):
        saved = self.settings("--task-timeout-seconds", "75", "--failover", "on")
        self.assertIn("Compact", self.invoke("settings"))
        for stream in ("chat", "full"):
            with self.subTest(stream=stream):
                self.assertEqual(self.settings("--stream", stream), dict(saved, stream=stream))
                text = self.invoke("settings")
                self.assertIn(cli.STREAM_DESCRIPTIONS[stream], text)
                self.assertIn(cli.STREAM_WARNINGS[stream], text)
                self.assertIn(cli.STREAM_THINKING, text)
                self.assertEqual(manager.load_state(self.paths)["relay_options"],
                                 dict(stream=stream, task_timeout_seconds=75))
        self.reject("settings", "--stream", "unknown")
        self.reject("settings", "--reset", "--stream", "compact")
        self.assertEqual(self.settings(), dict(saved, stream="full"))
        self.assertEqual(self.settings("--stream", "compact"), saved)
        state = manager.load_state(self.paths)
        self.assertEqual(state["relay_settings"], dict(failover=True, continuation="text"))
        self.assertEqual(state["relay_options"], dict(task_timeout_seconds=75))
        self.settings("--stream", "full")
        self.assertEqual(self.settings("--reset"), self.defaults)
        self.assertNotIn("relay_options", manager.load_state(self.paths))

    def test_display_options_can_never_authorize_a_switch(self):
        for invalid in ({"failover": True}, {"stream": "unknown"}, {"stream": "full", "continuation": "tools"},
                        {"follow_up": True}, {"follow_up": "unknown"}):
            state = dict(relay_options=invalid)
            self.assertEqual(settings.get_settings(state), self.defaults)
            state["relay_settings"] = dict(failover=True, continuation="text")
            self.assertEqual(settings.get_settings(state), state["relay_settings"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_chat_stream_override_keeps_the_chosen_backend_and_saved_setting(self):
        self.assertEqual(self.launch_worker().stream, "compact")
        saved = self.settings("--failover", "on", "--stream", "full")
        worker = self.launch_worker()
        self.assertEqual(worker.stream, "full")
        self.assertFalse(worker.decisions)
        self.assertEqual(self.launch(), (True, "text"))
        self.assertEqual(self.launch_worker("--stream", "compact").stream, "compact")
        self.assertEqual(self.launch_worker("--stream", "chat").stream, "chat")
        for stream in ("chat", "full"):
            worker = self.launch_worker("--decisions", "--stream", stream)
            self.assertTrue(worker.decisions)
            self.assertEqual(worker.stream, stream)
        self.reject("run", "--stream", "unknown")
        self.assertEqual(self.settings(), saved)

    def test_new_install_recommends_queue_without_saving_a_preference(self):
        self.paths = manager.build_paths(self.paths.root.parent / "fresh")
        self.assertFalse(self.paths.root.exists())
        self.assertIn("Queue (recommended default)", self.invoke("settings"))
        self.assertEqual(self.settings(), self.defaults)
        self.assertNotIn("follow_up", manager.load_state(self.paths).get("relay_options", {}))

        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        for size in ((24, 80), (14, 42)):
            with self.subTest(size=size):
                screen = self.dashboard(ord("l"), *([ord("j")] * 5), 27, ord("q"), size=size)
                self.assertIn("> [ ] Send follow-ups immediately", screen)
                self.assertIn("Leave unchecked (recommended)", screen)
                self.assertNotIn("[x] Send follow-ups immediately", screen)
        self.assertEqual(self.settings(), self.defaults)

    def test_follow_up_choice_preserves_queue_resume_and_other_options(self):
        self.assertEqual(tuple(cli.FOLLOW_UP_LABELS), settings.FOLLOW_UP_CHOICES)
        self.assertIn(cli.FOLLOW_UP_QUEUE, self.invoke("settings"))
        queued = self.settings("--failover", "on", "--include-tool-work", "--stream", "chat")
        immediate = self.settings("--follow-up", "immediate")
        self.assertEqual(immediate, dict(queued, follow_up="immediate"))
        self.assertEqual(manager.load_state(self.paths)["relay_options"], dict(stream="chat", follow_up="immediate"))
        text = self.invoke("settings")
        self.assertIn("Send immediately", text)
        self.assertIn(cli.FOLLOW_UP_WARNING, text)
        self.assertIn(cli.FOLLOW_UP_IMMEDIATE, text)
        self.assertIn("Manual resume", text)
        self.assertNotIn("Automatic resume", text)
        self.assertNotIn("Include tasks", text)
        self.reject("settings", "--follow-up", "unknown")
        self.reject("settings", "--reset", "--follow-up", "queue")
        self.assertEqual(self.settings(), immediate)
        self.assertEqual(self.settings("--follow-up", "queue"), queued)
        self.assertIn("Automatic resume", self.invoke("settings"))
        self.assertEqual(manager.load_state(self.paths)["relay_options"], dict(stream="chat"))
        self.settings("--follow-up", "immediate")
        self.assertEqual(self.settings("--reset"), self.defaults)
        self.assertNotIn("relay_options", manager.load_state(self.paths))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_immediate_launch_uses_decisions_and_queue_override_restores_resume(self):
        self.assertEqual(self.launch_worker().follow_up, "queue")
        self.settings("--failover", "on", "--include-tool-work")
        worker = self.launch_worker("--follow-up", "immediate")
        self.assertEqual((worker.follow_up, worker.decisions), ("immediate", True))
        self.assertEqual(self.launch(), (True, "tools"))
        saved = self.settings("--follow-up", "immediate")
        self.assertEqual(self.launch_worker().follow_up, "immediate")
        self.assertTrue(self.launch_worker().decisions)
        self.assertEqual(self.launch(), (True, "off"))
        self.assertEqual(self.launch("--follow-up", "queue"), (True, "tools"))
        self.assertEqual(self.launch("--follow-up", "queue", "--decisions"), (True, "off"))
        self.reject("run", "--continuation", "automatic")
        self.reject("run", "--follow-up", "unknown")
        self.assertEqual(self.settings(), saved)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_immediate_setting_only_changes_interactive_chats(self):
        self.settings("--follow-up", "immediate", "--failover", "on")
        for flags in (("-p", "demo"), ("--output-format", "json"), ("--input-format", "stream-json"),
                      ("acp",), ("--version",), ("models",)):
            with self.subTest(flags=flags):
                worker = self.launch_worker("--", *flags)
                self.assertFalse(worker.decisions)
                self.assertEqual(worker.follow_up, "queue")

    def test_task_limit_preserves_failover_and_zero_restores_unlimited(self):
        old = self.settings("--failover", "on", "--continuation", "tools")
        self.assertIn("Unlimited", self.invoke("settings"))
        saved = self.settings("--task-timeout-seconds", "120")
        self.assertEqual(saved, dict(old, task_timeout_seconds=120))
        self.assertIn("2 min", self.invoke("settings"))
        for value in ("-1", "0.5", "99999999999999999999999999999"):
            self.reject("settings", "--task-timeout-seconds", value)
        self.reject("settings", "--reset", "--task-timeout-seconds", "0")
        self.assertEqual(self.settings(), saved)
        self.assertEqual(self.settings("--task-timeout-seconds", "0"), old)
        self.settings("--task-timeout-seconds", "30")
        self.assertEqual(self.settings("--reset"), self.defaults)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_run_uses_saved_task_limit_and_allows_per_launch_override(self):
        self.assertEqual(self.launch_worker().task_timeout_seconds, 0)
        saved = self.settings("--task-timeout-seconds", "75")
        self.assertEqual(self.launch_worker("--decisions").task_timeout_seconds, 75)
        self.assertEqual(self.launch_worker("--task-timeout-seconds", "0").task_timeout_seconds, 0)
        worker = self.launch_worker("--task-timeout-seconds", "42", "--worker-idle-seconds", "13")
        self.assertEqual((worker.task_timeout_seconds, worker.idle_seconds), (42, 13))
        self.reject("run", "--task-timeout-seconds", "-1")
        self.assertEqual(self.settings(), saved)

    def test_invalid_or_disabled_edits_preserve_saved_settings(self):
        self.settings("--failover", "on", "--continuation", "tools")
        original = self.paths.state_file.read_bytes()
        for args in (("--reset", "--failover", "off"), ("--reset", "--continuation", "text"),
                     ("--failover", "off", "--continuation", "unknown"), ("--failover", "invalid")):
            with self.subTest(args=args):
                self.reject("settings", *args)
                self.assertEqual(self.paths.state_file.read_bytes(), original)
        manager.update_features(self.paths, {"relay": False})
        disabled = self.paths.state_file.read_bytes()
        self.reject("settings", "--reset")
        self.assertEqual(self.paths.state_file.read_bytes(), disabled)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_saved_mode_is_dormant_until_failover_is_enabled(self):
        self.assertEqual(self.launch(), (False, "off"))
        self.assertEqual(self.launch("--failover"), (True, "text"))
        self.settings("--continuation", "tools")
        self.assertEqual(self.launch(), (False, "off"))
        self.reject("run", "--continuation", "text")
        self.assertEqual(self.launch("--failover"), (True, "tools"))
        self.assertEqual(self.launch(), (False, "off"))
        self.settings("--failover", "on", "--continuation", "off")
        self.assertEqual(self.launch(), (True, "off"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_launch_overrides_and_decision_mode_do_not_change_saved_settings(self):
        saved = self.settings("--failover", "on", "--continuation", "tools")
        self.assertEqual(self.launch(), (True, "tools"))
        self.assertEqual(self.launch("--no-failover"), (False, "off"))
        self.assertEqual(self.launch("--continuation", "off"), (True, "off"))
        self.assertEqual(self.launch("--continuation", "text"), (True, "text"))
        self.assertEqual(self.launch("--decisions"), (True, "off"))
        self.reject("run", "--no-failover", "--continuation", "tools")
        for mode in ("text", "tools"):
            self.reject("run", "--decisions", "--continuation", mode)
        self.assertEqual(self.settings(), saved)
        self.assertEqual(self.launch(), (True, "tools"))

    def dashboard(self, *keys, size=(24, 80)):
        screen = Mock()
        screen.getmaxyx.return_value = size
        screen.getch.side_effect = keys
        with (patch.object(cli, "_init_dashboard_colors"), patch.object(cli.curses, "curs_set"),
              patch.object(cli, "_color_attr", return_value=0),
              patch("subprocess.Popen", side_effect=AssertionError("unexpected subprocess"))):
            self.assertEqual(cli._dashboard(screen, self.paths), 0)
        return "\n".join(call.args[2] for call in screen.addstr.call_args_list)

    def test_dashboard_saves_only_on_request_and_shares_defaults_with_cli(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        before = self.paths.state_file.read_bytes()
        draft = [ord("L"), ord(" "), cli.curses.KEY_DOWN, cli.curses.KEY_DOWN, cli.curses.KEY_RIGHT]
        text = self.dashboard(*draft, 27, ord("q"))
        self.assertIn("Relay Settings", text)
        self.assertIn("After failover", text)
        self.assertIn("( ) Manual resume", text)
        self.assertIn("(*) Automatic resume", text)
        self.assertIn("[ ] Include tasks that used tools", text)
        self.assertIn("[x] Include tasks that used tools", text)
        self.assertIn("Idle and finished chats wait", text)
        self.assertIn("editing a file", text)
        self.assertIn("run the same tests again", text)
        self.assertIn("AGY may repeat an action", text)
        narrow = self.dashboard(*draft, 27, ord("q"), size=(14, 42))
        self.assertIn("Automatic resume", narrow)
        self.assertIn("[x] Include tasks that used tools", narrow)
        self.assertIn("AGY may repeat an action", narrow)
        self.assertEqual(self.paths.state_file.read_bytes(), before)
        self.dashboard(*draft, ord("S"), ord("q"))
        self.assertEqual(self.settings(), {"failover": True, "continuation": "tools"})
        self.dashboard(ord("l"), ord("j"), cli.curses.KEY_LEFT, ord("s"), ord("q"))
        self.assertEqual(self.settings(), {"failover": True, "continuation": "off"})
        manual = self.dashboard(ord("l"), 27, ord("q"))
        self.assertIn("(*) Manual resume", manual)
        self.assertNotIn("Include tasks that used tools", manual)
        self.dashboard(ord("l"), ord("j"), ord(" "), ord("s"), ord("q"))
        self.assertEqual(self.settings(), {"failover": True, "continuation": "text"})
        self.dashboard(ord("l"), ord("D"), 27, ord("q"))
        self.assertTrue(self.settings()["failover"])
        self.dashboard(ord("l"), ord("D"), ord("s"), ord("q"))
        self.assertEqual(self.settings(), self.defaults)

    def test_dashboard_respects_disabled_relay(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False, "relay": False})
        with patch.object(cli, "_relay_settings_dashboard", side_effect=AssertionError("unexpected settings")):
            text = self.dashboard(ord("l"), ord("q"))
        self.assertIn("Relay is disabled", text)

    def test_dashboard_changes_task_limit_independently_of_failover(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        select = [ord("l"), ord("j"), ord("j"), ord("j")]
        text = self.dashboard(*select, cli.curses.KEY_RIGHT, 27, ord("q"))
        self.assertIn("Task time limit Unlimited", text)
        self.assertIn("clock pauses for questions and approvals", text)
        self.assertIn("Task time limit 5 min", text)
        self.assertEqual(self.settings(), self.defaults)
        self.dashboard(*select, ord(" "), ord("s"), ord("q"))
        self.assertEqual(self.settings(), dict(self.defaults, task_timeout_seconds=300))
        self.settings("--task-timeout-seconds", "75", "--continuation", "manual")
        text = self.dashboard(*select[:-1], cli.curses.KEY_LEFT, ord("s"), ord("q"))
        self.assertIn("Task time limit 75 s", text)
        self.assertEqual(self.settings(), dict(failover=False, continuation="off"))

    def test_stale_dashboard_cannot_overwrite_a_cli_change(self):
        original = settings.configure(self.paths)
        saved = self.settings("--continuation", "tools")
        with self.assertRaisesRegex(ValueError, "changed elsewhere"):
            settings.configure(self.paths, expected=original, failover=True, continuation="off")
        self.assertEqual(self.settings(), saved)

    def test_dashboard_chat_stream_save_cancel_and_defaults(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        select = [ord("l")] + [ord("j")] * 4
        for key, stream in ((cli.curses.KEY_RIGHT, "chat"), (cli.curses.KEY_LEFT, "full")):
            with self.subTest(stream=stream):
                narrow = self.dashboard(*select, key, 27, ord("q"), size=(14, 42))
                self.assertIn("Chat stream [Compact] Chat Full", " ".join(narrow.split()))
                self.assertIn(f"[{stream.capitalize()}]", narrow)
                for tip in (cli.STREAM_DESCRIPTIONS[stream], cli.STREAM_WARNINGS[stream], cli.STREAM_THINKING):
                    self.assertIn(tip, " ".join(narrow.split()))
                self.assertEqual(self.settings(), self.defaults)
        self.dashboard(*select, ord(" "), ord(" "), ord("s"), ord("q"))
        self.assertEqual(self.settings(), dict(self.defaults, stream="full"))
        self.settings("--continuation", "manual", "--task-timeout-seconds", "75")
        self.dashboard(*select[:-1], cli.curses.KEY_LEFT, ord("s"), ord("q"))
        self.assertEqual(self.settings(), dict(failover=False, continuation="off", stream="chat",
                                               task_timeout_seconds=75))
        self.dashboard(*select[:-1], cli.curses.KEY_LEFT, ord("s"), ord("q"))
        self.assertEqual(self.settings(), dict(failover=False, continuation="off", task_timeout_seconds=75))
        self.settings("--stream", "full")
        self.dashboard(ord("l"), ord("d"), ord("s"), ord("q"))
        self.assertEqual(self.settings(), self.defaults)

    def test_dashboard_mouse_selects_and_saves_chat_stream(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        for x, stream in ((37, "full"), (29, "chat"), (20, "compact")):
            with (self.subTest(stream=stream),
                  patch.object(cli.dashboard_dialog, "click", side_effect=[(x, 6), (16, 13)])):
                self.dashboard(ord("l"), cli.curses.KEY_MOUSE, cli.curses.KEY_MOUSE, ord("q"), size=(14, 42))
                self.assertEqual(self.settings().get("stream", "compact"), stream)

    def test_dashboard_follow_up_checkbox_focus_cancel_and_reset(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        saved = self.settings("--failover", "on", "--include-tool-work")
        select = [ord("l")] + [ord("j")] * 5
        text = self.dashboard(*select, ord(" "), 27, ord("q"), size=(14, 42))
        self.assertIn("> [ ] Send follow-ups immediately", text)
        self.assertIn("> [x] Send follow-ups immediately", text)
        self.assertIn("Manual resume (ACP)", text)
        for line in (cli.FOLLOW_UP_QUEUE, cli.FOLLOW_UP_WARNING, cli.FOLLOW_UP_IMMEDIATE):
            self.assertIn(line, " ".join(text.split()))
        self.assertEqual(self.settings(), saved)
        self.dashboard(*select, cli.curses.KEY_RIGHT, ord("s"), ord("q"))
        immediate = dict(saved, follow_up="immediate")
        self.assertEqual(self.settings(), immediate)
        text = self.dashboard(ord("l"), ord("j"), ord(" "), ord("s"), ord("q"))
        self.assertIn("Turn off immediate follow-ups", text)
        self.assertNotIn("Include tasks that used tools", text)
        self.assertEqual(self.settings(), immediate)
        text = self.dashboard(*select[:-1], cli.curses.KEY_LEFT, ord("s"), ord("q"))
        self.assertIn("> [ ] Send follow-ups immediately", text)
        self.assertIn("[x] Include tasks that used tools", text)
        self.assertEqual(self.settings(), saved)
        self.settings("--follow-up", "immediate")
        self.dashboard(ord("l"), ord("d"), ord("s"), ord("q"))
        self.assertEqual(self.settings(), self.defaults)

    def test_dashboard_mouse_and_launch_review_follow_up_choice(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        for y, choice in ((7, "immediate"), (6, "queue")):
            with (self.subTest(choice=choice),
                  patch.object(cli.dashboard_dialog, "click", side_effect=[(4, y), (16, 13)])):
                self.dashboard(ord("l"), cli.curses.KEY_MOUSE, cli.curses.KEY_MOUSE, ord("q"), size=(14, 42))
                self.assertEqual(self.settings().get("follow_up", "queue"), choice)
                review = self.dashboard(ord("2"), 27, ord("q"))
                self.assertIn("Follow-ups       " + cli.FOLLOW_UP_LABELS[choice], review)
                self.assertEqual(cli.FOLLOW_UP_WARNING in review, choice == "immediate")
                with patch.object(Path, "cwd", return_value=Path("/work")):
                    narrow = self.dashboard(ord("2"), 27, ord("q"), size=(14, 42))
                first_page = " ".join(line.strip("| ") for line in narrow.splitlines())
                self.assertEqual(cli.FOLLOW_UP_WARNING in first_page, choice == "immediate")

    def test_dashboard_launch_reviews_the_saved_stream_warning(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        for stream in ("chat", "full", "compact"):
            with self.subTest(stream=stream):
                self.settings("--stream", stream)
                text = self.dashboard(ord("2"), 27, ord("q"))
                self.assertIn("Chat stream      " + stream.capitalize(), text)
                for option, warning in cli.STREAM_WARNINGS.items():
                    self.assertEqual(warning in text, option == stream)
