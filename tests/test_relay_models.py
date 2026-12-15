"""Profile model discovery and request translation with disposable AGY data."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from agy_cli_manager import manager, model_catalog
from agy_cli_manager.relay import commands, recovery, server, translator
from agy_cli_manager.relay.sessions import TurnBlocked


MODELS = {"gemini-4-neon-high": "Gemini 4 Neon (High)",
          "gemini-4-neon-xhigh": "Gemini 4 Neon (XHigh)",
          "claude-opus-5-5-low": "Claude Opus 5.5 (Low)",
          "gemini-pro-orchestrator-neon": "Orchestrator (Neon)"}


class RelayModelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name))
        self.home = manager.account_dir(self.paths, "first")
        self.sid = str(uuid4())
        self.router = commands.Commands(self.paths, lambda prefix: [], model_ids=tuple(MODELS))

    def send(self, text):
        return self.router.handle(self.sid, text, str(uuid4()))

    def test_launch_uses_only_supported_preference_and_mounts_no_account_settings(self):
        settings = self.home / ".gemini/antigravity-cli/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"model": "Claude Opus 5.5 (Low)", "extra": "private"}))
        with (patch.object(server.sys, "stdin") as stdin,
              patch.object(server, "active_profile", return_value=(self.home, {})),
              patch.object(model_catalog, "get_catalog", return_value=MODELS) as discover):
            stdin.isatty.return_value = True
            account, models, default = server._frontend_models(self.paths, Path("agy"), [], True)
        self.assertEqual(account, "first")
        self.assertEqual(default, "claude-opus-5-5-low")
        self.assertEqual(discover.call_args.args[-1]["HOME"], str(self.home))
        cmd = []
        server._mount_models(cmd, self.paths.root, models, default)
        self.assertEqual(cmd[-3::2], ["--ro-bind", "/etc/antigravity/admin_settings.json"])
        payload = Path(cmd[-2]).read_text()
        self.assertNotIn("private", payload)
        config = json.loads(payload)["models"]
        self.assertEqual(config["defaultModelId"], default)
        self.assertEqual([row["displayName"] for row in config["list"]], list(MODELS.values()))
        settings.write_text('{"model":"unavailable"}')
        self.assertEqual(server._preferred_model(models, self.home / ".gemini"), next(iter(models)))

    def test_profile_changes_or_failed_discovery_offer_only_the_backend_default(self):
        for home, error in ((self.paths.root / "other", None), (self.home, ValueError("private"))):
            with (patch.object(sys, "stdin") as stdin,
                  patch.object(server, "active_profile", side_effect=[(self.home, {}), (home, {})]),
                  patch.object(model_catalog, "get_catalog", return_value=MODELS, side_effect=error),
                  redirect_stderr(io.StringIO()) as notice):
                stdin.isatty.return_value = True
                account, models, default = server._frontend_models(self.paths, Path("agy"), [], True)
            self.assertNotIn("private", notice.getvalue())
            self.assertIsNone(account)
            self.assertEqual(models, {commands.BACKEND_DEFAULT: "Backend default"})
            self.router.model_ids = tuple(models)
            self.router.observe(self.sid, {"model": default})
            self.assertEqual(self.router.effective_choices(self.sid), {})
            self.assertIn("unavailable", self.send("/relay model other-id"))

    def test_models_command_shows_real_ids_without_opening_history_or_starting_a_worker(self):
        binary = Path(sys.executable)
        worker = server.ManagedWorker(binary, self.paths.root)
        with (patch.object(server, "active_profile", return_value=(self.home, {})),
              patch.object(model_catalog, "get_catalog", return_value=MODELS) as discover,
              patch.object(Path, "is_file", return_value=True),
              patch.object(server, "workspace_dir", side_effect=AssertionError),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(server.run(binary, self.paths.root, ["models"], worker), 0)
            self.assertEqual(model_catalog.parse_catalog(output.getvalue()), MODELS)
            discover.side_effect = ValueError("unavailable")
            with self.assertRaisesRegex(ValueError, "Could not list models"):
                server.run(binary, self.paths.root, ["models"], worker)

    def test_no_model_queries_for_print_structured_or_noninteractive_clients(self):
        with (patch.object(sys, "stdin") as stdin,
              patch.object(server, "active_profile", side_effect=AssertionError)):
            for args, interactive, tty in ((["-p", "message"], False, True), ([], False, True),
                                           (["--help"], True, True), ([], True, False)):
                stdin.isatty.return_value = tty
                self.assertIsNone(server._frontend_models(self.paths, Path("agy"), args, interactive))

    def test_wire_models_reach_worker_as_exact_backend_ids(self):
        ids = tuple(commands.gateway_id(model) for model in MODELS)
        for actual, gateway in zip(MODELS, ids):
            base, _, level = gateway.rpartition("-")
            endpoint = base if gateway.startswith("gemini-4-") else gateway
            body = {"generationConfig": {"thinkingConfig": {"thinkingLevel": level.upper()}}}
            path = f"/v1beta/models/{endpoint}:streamGenerateContent?alt=sse"
            seen = translator.observed_model(path, body, ids)
            self.router.observe(self.sid, {"model": seen})
            self.assertIn(actual, self.send("/relay model"))
            with patch.object(server, "execute_worker", return_value=(self.sid, "ok")) as worker:
                server.worker_turn("agy", "hello", None, {}, choices=self.router.effective_choices(self.sid))
            self.assertEqual(worker.call_args.args[0], ["agy", "--disable-slash-commands", "--model", actual])
        unknown = "/v1beta/models/gemini-4-neon:streamGenerateContent"
        for level in (None, "MEDIUM", {}, "HIGH/other"):
            body = {"generationConfig": {"thinkingConfig": {"thinkingLevel": level}}}
            self.assertIsNone(translator.observed_model(unknown, body, ids))
        for request in (None, "low", {"model": "unexpected"}, {"model": ids[0], "other": True}):
            with self.assertRaises(TurnBlocked):
                self.router.observe(self.sid, request)

    def test_orchestrator_alias_only_rewrites_real_launch_flags(self):
        model = "gemini-pro-orchestrator-neon"
        alias = commands.gateway_id(model)
        self.assertNotIn("orchestrator", alias)
        args = ["-i", "--model=" + model, "--model", model, "--", model]
        self.assertEqual(commands.frontend_args(args, model_ids=MODELS),
                         ["-i", "--model=" + model, "--model", alias, "--", model])
        self.assertEqual(commands.frontend_args(["-model=" + model], model_ids=MODELS), ["-model=" + alias])
        self.assertEqual(args[3], model)

    def test_overrides_are_limited_to_the_catalog_and_default_rejoins_the_picker(self):
        self.router.observe(self.sid, {"model": "gemini-4-neon-high"})
        self.assertIn("Unknown model", self.send("/relay model unknown-model"))
        self.assertIn("xhigh", self.send("/relay effort xhigh"))
        self.assertEqual(self.router.effective_choices(self.sid), {"model": "gemini-4-neon-xhigh"})
        with self.assertRaisesRegex(TurnBlocked, "does not offer"):
            self.send("/relay effort medium")
        self.assertEqual(self.router.choices, {"effort": "xhigh"})
        self.send("/relay effort default")
        self.send("/relay model claude-opus-5-5-low")
        self.router.observe(self.sid, {"model": "gemini-4-neon-xhigh"})
        self.assertIn("claude-opus-5-5-low", self.send("/relay model"))
        self.assertIn("gemini-4-neon-xhigh", self.send("/relay model default"))

    def test_relay_models_lists_active_catalog_and_only_refreshes_on_request(self):
        checks = []
        available = {"gemini-4-carbon-medium": "Gemini 4 Carbon (Medium)"}

        def catalog(refresh=False):
            checks.append(refresh)
            return available

        self.router.active_models = catalog
        self.router.observe(self.sid, {"model": "gemini-4-neon-high"})
        listing = self.send("/relay models")
        self.assertIn("gemini-4-carbon-medium", listing)
        self.assertIn("Gemini 4 Carbon (Medium)", listing)
        self.assertIn("unavailable", listing)
        self.assertNotIn("Gemini 4 Neon (High)", listing)
        self.assertEqual(checks, [False])
        self.assertEqual(self.router.choices, {})
        self.send("/relay models refresh extra")
        self.assertNotIn(True, checks)
        available = {"gemini-4-carbon-high": "Gemini 4 Carbon (High)"}
        refreshed = self.send("/relay models refresh")
        self.assertIn("gemini-4-carbon-high", refreshed)
        self.assertNotIn("gemini-4-carbon-medium", refreshed)
        self.assertEqual(checks.count(True), 1)
        self.assertEqual(self.router.choices, {})

    def test_profile_change_during_refresh_discards_the_stale_list(self):
        worker = server.ManagedWorker(Path("fake"), self.paths.root, model_ids=tuple(MODELS))
        replacement = manager.account_dir(self.paths, "second")
        with (patch.object(server, "active_profile", side_effect=[(self.home, {}), (replacement, {})]),
              patch.object(model_catalog, "get_catalog", return_value=MODELS) as discover):
            with self.assertRaisesRegex(server.AccountError, "account changed"):
                worker.active_models(refresh=True)
            self.assertEqual(discover.call_args.args[1], self.home)
            self.assertTrue(discover.call_args.kwargs["refresh"])
            self.assertEqual(worker.model_ids, tuple(MODELS))

    def test_model_override_after_switch_keeps_original_picker_validation(self):
        available = {"gemini-4-carbon-medium": "Gemini 4 Carbon (Medium)",
                     "gemini-4-carbon-high": "Gemini 4 Carbon (High)"}
        self.router.active_models = lambda refresh=False: available
        self.router.observe(self.sid, {"model": "gemini-4-neon-high"})
        self.assertIn("gemini-4-carbon-medium", self.send("/relay model gemini-4-carbon-medium"))
        self.assertEqual(self.router.model_ids, tuple(MODELS))
        with self.assertRaises(TurnBlocked):
            self.router.observe(self.sid, {"model": "gemini-4-carbon-medium"})
        self.router.observe(self.sid, {"model": "gemini-4-neon-xhigh"})
        self.assertEqual(self.router.effective_choices(self.sid), {"model": "gemini-4-carbon-medium"})
        self.send("/relay effort high")
        self.assertEqual(self.router.effective_choices(self.sid), {"model": "gemini-4-carbon-high"})
        selected = [line for line in self.send("/relay models").splitlines() if "(selected)" in line]
        self.assertEqual(len(selected), 1)
        self.assertIn("gemini-4-carbon-high", selected[0])
        before = self.router.choices.copy()
        self.assertIn("Unknown model", self.send("/relay model gemini-4-neon-high"))
        self.assertEqual(self.router.choices, before)
        with self.assertRaisesRegex(TurnBlocked, "does not offer"):
            self.send("/relay effort xhigh")
        self.assertEqual(self.router.choices, before)
        self.send("/relay effort default")
        self.assertEqual(self.router.effective_choices(self.sid), {"model": "gemini-4-carbon-medium"})
        available = MODELS
        self.send("/relay model default")
        self.assertEqual(self.router.choices, {})
        self.assertEqual(self.router.effective_choices(self.sid), {"model": "gemini-4-neon-xhigh"})

    def test_launch_without_model_list_can_recover_without_reopening_the_frontend(self):
        self.router.model_ids = (commands.BACKEND_DEFAULT,)
        self.router.observe(self.sid, {"model": commands.BACKEND_DEFAULT})
        self.router.active_models = lambda refresh=False: MODELS
        self.assertIn("gemini-4-neon-high", self.send("/relay models refresh"))
        self.send("/relay model gemini-4-neon-high")
        self.router.observe(self.sid, {"model": commands.BACKEND_DEFAULT})
        self.assertEqual(self.router.effective_choices(self.sid), {"model": "gemini-4-neon-high"})
        worker = server.ManagedWorker(Path("fake"), self.paths.root, model_ids=self.router.model_ids)
        with (patch.object(server, "active_profile", return_value=(self.home, {})),
              patch.object(model_catalog, "get_catalog", return_value={"other-model": "Other"}),
              patch.object(server, "worker_turn") as run):
            with self.assertRaisesRegex(server.AccountError, "does not offer"):
                worker("test", None, choices=self.router.effective_choices(self.sid))
            run.assert_not_called()
        self.send("/relay model default")
        self.assertEqual(self.router.effective_choices(self.sid), {})

    def test_restart_keeps_new_account_override_separate_from_native_picker(self):
        catalog = {"gemini-4-carbon-medium": "Gemini 4 Carbon (Medium)"}
        self.router.choices = {"model": "gemini-4-carbon-medium"}
        manager.ensure_layout(self.paths)
        snapshot = self.paths.root / "routes.json"
        recovery.save(snapshot, self.router, set())
        restored = commands.Commands(self.paths, lambda prefix: [], model_ids=tuple(MODELS),
                                     active_models=lambda refresh=False: catalog)
        recovery.restore(snapshot, restored, set())
        restored.observe(self.sid, {"model": "gemini-4-neon-high"})
        self.assertEqual(restored.effective_choices(self.sid), {"model": "gemini-4-carbon-medium"})

    def test_check_cached_catalog_on_every_dispatch_and_block_unsupported_turns(self):
        worker = server.ManagedWorker(Path("fake"), self.paths.root, catalog_account="first", model_ids=tuple(MODELS))
        replacement = manager.account_dir(self.paths, "second")
        with (patch.object(server, "active_profile", return_value=(replacement, {})),
              patch.object(server, "worker_turn", return_value=(self.sid, "ok")) as run,
              patch.object(model_catalog, "get_catalog", return_value={"gemini-4-neon-high": "Neon"}) as check):
            with self.assertRaisesRegex(server.AccountError, "does not offer"):
                worker("test", None, choices={"model": "claude-opus-5-5-low"})
            run.assert_not_called()
            self.assertEqual(worker("test", None, choices={"model": "gemini-4-neon-high"}), (self.sid, "ok"))
            check.return_value = {"gemini-4-carbon-high": "Carbon"}
            with self.assertRaisesRegex(server.AccountError, "does not offer"):
                worker("test", None, choices={"model": "gemini-4-neon-high"})
            run.assert_called_once()
            self.assertEqual([call.args[1] for call in check.call_args_list], [replacement] * 3)
            self.assertTrue(all(not call.kwargs.get("refresh") for call in check.call_args_list))
