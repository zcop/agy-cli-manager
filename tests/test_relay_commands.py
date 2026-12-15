from contextlib import redirect_stderr
from datetime import datetime, timezone
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_cli_manager import manager
from agy_cli_manager.relay import commands, server
from agy_cli_manager.relay.history import Chat
from agy_cli_manager.relay.sessions import TurnBlocked
from agy_cli_manager.relay.translator import extract_turn, observed_effort


class SlashCommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paths = manager.build_paths(Path(temp.name))
        self.sid = str(uuid4())
        self.chat = Chat(str(uuid4()), str(uuid4()), Path("test"), 0, 0)
        self.catalog = Mock(return_value=[self.chat])
        self.router = commands.Commands(self.paths, self.catalog)

    def send(self, text):
        return self.router.handle(self.sid, text, str(uuid4()))

    def test_local_usage_no_worker_or_secrets(self):
        manager.save_state(self.paths, {"active": "private", "accounts": {"private": {
            "quota_pools": {"Gemini Models": [{"label": "5h", "remaining_percent": 42}]},
            "last_error": "secret", "proxy": {"url": "private"},
        }}})
        with patch("subprocess.Popen", side_effect=AssertionError):
            self.assertIn("42%", self.send("/usage"))
            for cmd in ("/relay usage", "/login secret", "/logout", "/mcp", "/skills", "/config"):
                reply = self.send(cmd)
                self.assertNotIn("secret", reply)
                self.assertNotIn("private", reply)

    def test_cancel_without_picker_is_local(self):
        self.assertIn("No pending", self.send("/relay cancel"))
        self.assertIn("Unsupported", self.send("/relay cancel other"))
        self.assertFalse(self.router.stopped)

    def test_only_explicit_relay_usage_refresh_requests_a_live_check(self):
        check = self.router.refresh_usage = Mock(return_value="checked")
        for prompt in ("/usage", "/relay usage", "/usage refresh", "/relay usage refresh extra"):
            self.assertIsNotNone(self.send(prompt))
        check.assert_not_called()
        self.assertEqual(self.router.handle(self.sid, "/relay usage refresh", "once"), "checked")
        with self.assertRaises(TurnBlocked):
            self.router.handle(self.sid, "/relay usage refresh", "once")
        check.assert_called_once_with()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_live_usage_follows_switch_and_preserves_cached_readings_on_timeout(self):
        for name in ("first", "second"):
            folder = manager.account_dir(self.paths, name) / ".gemini/antigravity-cli"
            folder.mkdir(parents=True)
            (folder / "antigravity-oauth-token").write_text('{"token":{"access_token":"synthetic"}}')
        manager.save_state(self.paths, dict(active="first", live_dir=None, accounts={
            "first": {"enabled": True}, "second": {"enabled": True}}))
        worker = server.ManagedWorker(Path("/fake/agy"), self.paths.root)
        path = str(self.paths.root / "relay.sock")
        with (server._request_server(path, self.paths.root, worker, {}, {}, False, None) as relay,
              patch.object(server, "worker_turn", side_effect=AssertionError),
              patch.object(manager, "ensure_active_account", side_effect=AssertionError),
              patch.object(subprocess, "run") as run):
            self.router = relay.commands
            for name, fraction, display in (("first", .37, "37%"), ("second", .0012, "0.12%")):
                state = manager.load_state(self.paths)
                state["active"] = name
                manager.save_state(self.paths, state)
                groups = [{"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": fraction}]}]
                run.side_effect = [Mock(returncode=0, stdout="1.5.31"),
                                   Mock(returncode=0, stdout=json.dumps({"command": {"data": {"groups": groups}}}))]
                reply = self.send("/relay usage refresh")
                self.assertIn("· Live", reply)
                self.assertIn(display, reply)
                self.assertNotIn(name, reply)
                self.assertEqual(run.call_args.args[0], ["/fake/agy", "usage", "--json"])
                self.assertEqual(run.call_args.kwargs["env"]["HOME"], str(manager.account_dir(self.paths, name)))
                self.assertNotIn("AGY_LLM_GATEWAY_URL", run.call_args.kwargs["env"])
                self.assertIn(display, self.send("/relay usage"))
            run.side_effect = subprocess.TimeoutExpired("private", 15)
            reply = self.send("/relay usage refresh")
            self.assertIn("Live quota check failed", reply)
            self.assertIn("· Cached", reply)
            self.assertIn("0.12%", reply)
            self.assertNotIn("private", reply)
            self.assertEqual(run.call_count, 5)
            self.assertEqual(manager.load_state(self.paths)["active"], "second")
            self.assertFalse(relay.opened)

    def test_usage_groups_windows_and_shows_cache_age_in_the_header(self):
        now = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
        pools = {
            "Gemini Models": [
                dict(window="weekly", label="Weekly Limit Remaining", remaining_percent=0.12,
                     reset_at="2026-12-17T14:00:00Z"),
                dict(window="5h", label="Five Hour Limit Remaining", remaining_percent=82.8962,
                     reset_at="2026-12-15T11:20:00Z")],
            "Claude and GPT models": [
                dict(window="weekly", remaining_percent=96, reset_at="2026-12-15T10:35:00Z")],
        }
        meta = dict(quota_pools=pools, quota_pools_refreshed_at="2026-12-15T09:57:00Z")
        state = dict(active="test", accounts={"test": meta})
        manager.save_state(self.paths, state)
        with patch.object(manager, "utc_now", return_value=now):
            cached = self.send("/relay usage")
            live = commands.usage_text(state, refreshed=True)
        self.assertEqual(cached.splitlines(), [
            "Quota left (time to reset) · Cached 3m ago",
            "Gemini · 5h 82.9% (1h 20m) · Weekly 0.12% (2d 4h)",
            "Claude/GPT · Weekly 96% (35m)",
        ])
        self.assertEqual(live, cached.replace("Cached 3m ago", "Live"))

    def test_usage_distinguishes_due_unknown_and_nearly_empty(self):
        pools = {"Argon": [
            dict(window="5h", remaining_percent=0, reset_at="2000-01-01T00:00:00Z"),
            dict(label="Daily", remaining_percent=.001, reset_at="invalid"),
        ]}
        manager.save_state(self.paths, dict(active="a", accounts={"a": dict(quota_pools=pools)}))
        self.assertIn("Argon · 5h 0% (due) · Daily <0.01% (?)", self.send("/relay usage"))

    def test_usage_keeps_fallback_readings_and_leaves_policy_to_switch_status(self):
        state = dict(active="a", accounts={"a": {"enabled": True}},
                     quota_policy=dict(configured=True, pools=["Argon"]))
        manager.save_state(self.paths, state)
        self.assertIn("Use /relay usage refresh", self.send("/relay usage"))
        state["accounts"]["a"].update(usage_status="known", usage_value=28)
        manager.save_state(self.paths, state)
        reply = self.send("/relay usage")
        self.assertIn("Gemini · 5h 28% (?)", reply)
        self.assertNotIn("Argon", reply)
        self.assertIn("Argon", self.send("/relay switch status"))

    def test_command_scoping_and_duplicate_clear(self):
        self.assertIsNone(self.send("/home/user/file needs review"))
        self.assertIsNone(self.send("explain /clear"))
        self.assertIsNone(self.send("/compact"))
        self.assertIn("Unsupported", self.send("/compact now"))
        self.assertIn("Unsupported", self.send("/relay compact --yes"))
        self.assertIn("Unsupported", self.send("/relay unexpected"))
        self.router.handle(self.sid, "/clear", "req")
        route = self.router.route(self.sid, {self.sid: self.chat.front}, set())
        self.assertNotEqual(route[0], self.chat.front)
        self.assertFalse(route[1])
        self.assertEqual(self.router.route("other", {}, set()), ("other", False))
        with self.assertRaises(TurnBlocked):
            self.router.handle(self.sid, "/clear", "req")
        self.assertEqual(self.router.route(self.sid, {}, {route[0]}), (route[0], True))
        self.send("/new")
        self.assertNotEqual(self.router.route(self.sid, {}, set()), route)

    def test_resume_only_unique_catalog_match_and_keep_old_route_on_failure(self):
        self.assertIn(self.chat.back, self.send("/resume"))
        self.send("/relay resume " + self.chat.back[:8].upper())
        self.catalog.assert_called_with(self.chat.back[:8])
        for matches in ([], [self.chat, self.chat]):
            self.catalog.return_value = matches
            self.assertIn("ambiguous", self.send("/resume ab"))
            with self.assertRaisesRegex(TurnBlocked, "Routing paused"):
                self.router.route(self.sid, {}, set())
            self.catalog.return_value = [self.chat]
            self.assertIn(self.chat.back, self.send("/relay current"))
            self.assertEqual(self.router.route(self.sid, {}, set()), (self.chat.front, True))
        self.catalog.reset_mock()
        self.assertIn("Expected", self.send("/resume *"))
        self.catalog.assert_not_called()

    def test_native_picker_return_after_override_uses_original_mapping(self):
        aliases = {self.sid: str(uuid4()), self.chat.back: self.chat.front}
        for override in ("/relay resume " + self.chat.back, "/relay new"):
            with self.subTest(override=override):
                self.router.handle(self.sid, override, str(uuid4()), aliases=aliases)
                self.router.handle(self.sid, "same display", str(uuid4()), aliases=aliases)
                self.assertNotEqual(self.router.route(self.sid, aliases, set())[0], aliases[self.sid])
                self.router.handle(self.chat.back, "other display", str(uuid4()), aliases=aliases)
                self.router.handle(self.sid, "back", str(uuid4()), aliases=aliases)
                self.assertEqual(self.router.route(self.sid, aliases, set()), (aliases[self.sid], True))
                self.assertNotIn(self.sid, self.router.selected)
                self.assertIn(self.sid, self.router.redirected)
                self.assertNotIn(self.chat.back, self.router.redirected)

    def test_native_switch_does_not_clear_failed_selection(self):
        aliases = {self.sid: str(uuid4()), self.chat.back: self.chat.front}
        self.send("/relay resume " + self.chat.back)
        self.send("/relay resume bad-id")
        self.router.handle(self.chat.back, "other", str(uuid4()), aliases=aliases)
        with self.assertRaises(TurnBlocked):
            self.router.route(self.sid, aliases, set())
        self.assertIn(self.chat.back, self.send("/relay current"))

    def test_stop_and_restart_preserve_routing_without_replaying_requests(self):
        close = self.router.set_stopped = Mock()
        self.send("/relay resume " + self.chat.back)
        self.send("/relay effort medium")
        self.assertIn("Unsupported", self.send("/relay stop now"))
        self.assertIsNone(self.send("/stop"))
        close.assert_not_called()
        self.assertIn("stopped", self.router.handle(self.sid, "/relay stop", "stop-id"))
        close.assert_called_once_with(True)
        self.assertIn("stayed local", self.router.handle("other", "discard", "discard-id"))
        self.assertIn("stayed local", self.send("/compact"))
        self.assertIn("stayed local", self.send("/relay compact"))
        self.assertIn(self.chat.back, self.send("/relay current"))
        self.assertIsNone(commands.Commands(self.paths, self.catalog).handle(self.sid, "hello", "other"))
        self.assertIn("fresh worker", self.send("/relay restart"))
        close.assert_called_with(False)
        for request, text in [("stop-id", "/relay stop"), ("discard-id", "discard")]:
            with self.assertRaises(TurnBlocked):
                self.router.handle("other", text, request)
        self.assertIsNone(self.send("continue"))
        self.assertEqual(self.router.route(self.sid, {}, set()), (self.chat.front, True))
        self.assertEqual(self.router.choices, {"effort": "medium"})

    def test_restart_failure_keeps_generation_stopped(self):
        self.router.set_stopped = Mock(side_effect=OSError)
        with self.assertRaises(OSError):
            self.send("/relay restart")
        self.assertIn("stayed local", self.send("discard"))
        self.router.set_stopped.side_effect = None
        self.send("/relay restart")
        self.assertIsNone(self.send("continue"))

    def test_choices_are_session_local_and_validate_values(self):
        self.send("/relay model gemini-3.1-pro-low")
        self.send("/effort medium")
        for invalid in ("/model --dangerously-skip-permissions", "/model x y", "/effort extreme"):
            self.send(invalid)
        self.assertEqual(self.router.choices, {"model": "gemini-3.1-pro-low", "effort": "medium"})
        self.assertFalse(commands.Commands(self.paths, self.catalog).choices)
        self.send("/model default")
        self.send("/relay effort default")
        self.assertFalse(self.router.choices)

    def test_next_request_effort_changes_and_manual_precedence(self):
        path = "/v1beta/models/gemini-3.1-pro-preview:streamGenerateContent?alt=sse"
        for budget, effort in ((1024, "low"), (-1, "high"), (8192, None), (-1.0, None), ("-1", None)):
            body = {"generationConfig": {"thinkingConfig": {"thinkingBudget": budget}}}
            self.assertEqual(observed_effort(path, body), effort)
            self.assertIsNone(observed_effort(path.replace("3.1-pro", "other"), body))
        self.router.observe(self.sid, "low")
        self.assertEqual(self.router.effective_choices(self.sid), {})
        self.router.observe(self.sid, "high")
        self.assertEqual(self.router.effective_choices(self.sid), {"effort": "high"})
        self.assertEqual(self.router.effective_choices("other"), {})
        self.send("/relay model claude-test")
        self.assertEqual(self.router.effective_choices(self.sid), {"model": "claude-test"})
        self.send("/relay model default")
        self.send("/relay effort low")
        self.assertEqual(self.router.effective_choices(self.sid), {"effort": "low"})
        self.send("/relay effort default")
        self.router.observe(self.sid, "low")
        self.assertEqual(self.router.effective_choices(self.sid), {"effort": "low"})
        self.router.observe(self.sid, None)
        self.assertEqual(self.router.effective_choices(self.sid), {})
        self.assertIn("cannot rename", self.send("/rename synthetic"))

    def test_model_choice_controls_quota_family(self):
        from agy_cli_manager.relay import quota
        for model, expected in (("gemini-3.1-pro", "gemini"), ("claude-test", "other"),
                                ("gpt-test", "other"), ("custom-model", None)):
            self.send("/model " + model)
            with patch.object(server, "active_profile", return_value=(self.paths.root, {})) as profile, \
                    patch.object(server, "worker_turn", side_effect=quota.WorkerFailure("quota")), \
                    patch.object(quota, "verify_locked", return_value="checked") as verify:
                with self.assertRaisesRegex(server.AccountError, "checked"):
                    server.backend("agy", "next", None, root=self.paths.root, choices=self.router.choices)
                self.assertEqual(profile.call_args.kwargs["family"], expected)
                self.assertEqual(verify.call_args.kwargs["family"], expected)
        accounts = {"demo": {"enabled": True, "usage_families": {"other": {
            "short": {"status": "known", "value": 0}}}}}
        server.check_cached_quota(accounts, "demo", "gemini")
        with self.assertRaisesRegex(server.QuotaBlocked, "Claude/GPT"):
            server.check_cached_quota(accounts, "demo", "other")

    def test_native_command_only_for_exact_compaction(self):
        with patch.object(server, "execute_worker", return_value=(self.sid, "")) as worker:
            self.assertIn("compacted", server.worker_turn("agy", "/compact", self.sid, {})[1])
            self.assertEqual(worker.call_args.args[0], ["agy"])
            server.worker_turn("agy", "/compact extra", self.sid, {})
            self.assertIn("--disable-slash-commands", worker.call_args.args[0])
            with self.assertRaises(ValueError):
                server.worker_turn("agy", "/compact", None, {})

    def test_native_compaction_envelope(self):
        def user(text):
            return {"role": "user", "parts": [{"text": text}]}
        def request(*items):
            return {"systemInstruction": {"parts": [{"text": "Conversation ID: " + self.sid}]},
                    "contents": list(items)}
        summary = user("You have been working on the task described above but have not yet completed\n"
                       "it. Write a continuation summary that will allow you to resume.")
        compact = user("<USER_REQUEST>\n/compact\n</USER_REQUEST>")
        next_turn = user("<USER_REQUEST>\nnext\n</USER_REQUEST>")
        self.assertEqual(extract_turn(request(compact, summary)), (self.sid, "/compact"))
        with self.assertRaises(ValueError):
            extract_turn(request(next_turn, summary))
        history = user("<CONTEXT_SUMMARY>\nprior task\n</CONTEXT_SUMMARY>")
        self.assertEqual(extract_turn(request(history, next_turn)), (self.sid, "next"))

    def test_launch_flags_skip_prompt_text(self):
        self.assertEqual(commands.launch_choices(["-p", "--model=fake", "--effort=high"]), {"effort": "high"})
        self.assertEqual(commands.launch_choices(["--model", "gemini-3.1-pro-high", "--", "--effort=low"]),
                         {"model": "gemini-3.1-pro-high"})

    def test_continuation_is_an_explicit_frontend_option(self):
        from agy_cli_manager import cli

        base = ["agy-cli-manager", "--root", str(self.paths.root), "relay", "run", "--failover"]
        for mode in (None, "off", "text", "tools"):
            flags = ["--continuation", mode] if mode else []
            expected = {"continuation_mode": mode} if mode else {}
            argv = [*base, *flags, "--", "--continue"]
            with (self.subTest(mode=mode), patch("sys.argv", argv),
                  patch.object(server, "main", return_value=0) as launch):
                self.assertEqual(cli.main(), 0)
                launch.assert_called_once_with(["--continue"], root=self.paths.root, failover=True, **expected)

    def test_invalid_continuation_settings_stop_before_launch(self):
        from agy_cli_manager import cli

        base = ["agy-cli-manager", "--root", str(self.paths.root), "relay", "run"]
        for flags, message in [
            (["--continuation", "tools"], "requires --failover"),
            (["--failover", "--decisions", "--continuation", "text"], "cannot be used with --decisions"),
            (["--failover", "--decisions", "--continuation", "tools"], "cannot be used with --decisions"),
            (["--failover", "--continuation", "unknown"], "invalid choice"),
        ]:
            with (self.subTest(flags=flags), patch("sys.argv", [*base, *flags]),
                  patch.object(server, "run") as launch, redirect_stderr(io.StringIO()) as output):
                with self.assertRaises(SystemExit) as error:
                    cli.main()
                self.assertEqual(error.exception.code, 2)
                self.assertIn(message, output.getvalue())
                launch.assert_not_called()

    def test_launch_rejects_unsupported_permission_overrides(self):
        for args in (["--mode", "plan"], ["--mode=accept-edits"], ["-mode", "auto"],
                     ["--permission-mode=plan"], ["--approval-mode", "default"], ["--sandbox"],
                     ["--settings", "private"], ["--agent=private"], ["--dangerously-skip-permissions"],
                     ["-p", "private", "--mode=plan"], ["--model", "gemini", "--mode", "plan"]):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "active saved profile") as error:
                commands.launch_choices(args)
            self.assertNotIn("private", str(error.exception))
        for command in ("/mode plan", "/permissions", "/relay mode auto"):
            self.assertIn("backend", self.send(command).lower())

    def test_permission_flags_are_literal_in_prompts_and_after_terminator(self):
        for flag in ("-p", "--print", "--prompt", "-i", "--prompt-interactive"):
            for args in ([flag, "--mode=plan"], [flag + "=--dangerously-skip-permissions"],
                         [flag, "--sandbox"], [flag, "Explain --mode plan"]):
                with self.subTest(args=args):
                    self.assertEqual(commands.launch_choices([*args, "--effort=high"]), {"effort": "high"})
        self.assertEqual(commands.launch_choices(["--", "--mode", "plan"]), {})

    def test_unsupported_execution_flags_stop_before_launch(self):
        from agy_cli_manager import cli

        with (patch.object(server, "active_profile", side_effect=AssertionError),
              patch.object(server, "resolve_agy_binary", side_effect=AssertionError),
              patch("subprocess.Popen", side_effect=AssertionError)):
            for flags in ([], ["--decisions", "--failover"]):
                argv = ["agy-cli-manager", "--root", str(self.paths.root), "relay", "run",
                        *flags, "--", "--mode=plan", "-p", "private"]
                output = io.StringIO()
                with patch("sys.argv", argv), redirect_stderr(output), self.assertRaises(SystemExit) as error:
                    cli.main()
                self.assertEqual(error.exception.code, 2)
                self.assertIn("cannot apply --mode", output.getvalue())
                self.assertNotIn("private", output.getvalue())
            with self.assertRaisesRegex(ValueError, "cannot apply --sandbox"):
                server.run(None, self.paths.root, ["--sandbox"], Mock())
            with self.assertRaisesRegex(server.AccountError, "model and effort"):
                server.backend("agy", "demo", None, root=self.paths.root, choices={"mode": "plan"})
            with self.assertRaisesRegex(server.AccountError, "model and effort"):
                server.worker_turn("agy", "demo", None, {}, choices={"permissions": "private"})

    def test_only_adjust_structured_input_and_known_print_commands(self):
        for args in ([], ["--resume", "abc"], ["-p", "explain /usage"], ["--print=/home/me/file"]):
            self.assertEqual(commands.frontend_args(args), args)
        for args in (["-p", "/usage"], ["--prompt=/login"], ["--input-format", "stream-json"]):
            updated = commands.frontend_args(args)
            self.assertEqual(updated, ["--disable-slash-commands", *args])
            self.assertEqual(commands.frontend_args(updated), updated)
