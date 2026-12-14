"""The manager owns failover, including when no relay code can be loaded."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import manager, watch


class FailoverBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = manager.build_paths(root / "manager")
        manager.ensure_layout(self.paths)
        state = dict(active="a", accounts={}, live_dir=str(root / "live/.gemini"),
                     switch_mode="auto", credential_backend="file")
        for name, value in (("a", 9), ("b", 90)):
            token = manager.account_dir(self.paths, name) / ".gemini" / manager.MANAGED_PROFILE_FILES[0]
            token.parent.mkdir(parents=True)
            token.write_text(json.dumps({"token": {"access_token": name}}))
            state["accounts"][name] = dict(enabled=True, usage_families={"gemini": {
                window: dict(status="known", value=value, reset_at="2099-01-01T00:00:00Z")
                for window in manager.USAGE_WINDOW_NAMES}})
        manager.save_state(self.paths, state)
        manager.switch_account(self.paths, "a")
        self.live = root / "live/.gemini"

    def registration(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux relay")
        from agy_cli_manager.relay.runtime import Registration

        return Registration(self.paths.root / "relay/workspace").active()

    def quota_event(self):
        log = self.live / "antigravity-cli/log/cli-test.log"
        log.parent.mkdir(exist_ok=True)
        with log.open("a") as f:
            f.write("Individual quota reached\n")
        return watch.poll_quota_logs(self.paths, from_start=True)

    def test_live_relay_defers_default_and_explicit_family_before_any_mutation(self):
        with self.registration():
            before = self.paths.state_file.read_bytes()
            for family in (None, "gemini"):
                result = manager.ensure_active_account(self.paths, required_family=family)
                self.assertEqual((result.reason, result.triggered, result.cooldown_minutes),
                                 ("awaiting_relay", False, 0))
            with (patch.object(manager, "resolve_agy_binary", return_value="/fake/agy"),
                  patch.object(manager, "_refresh_native_locked")):
                manager.refresh_account_quota_pools(self.paths, "a")
            route = manager.resolve_route(self.paths, "gemini")
            self.assertEqual((route.outcome, route.active, route.recommended_account),
                             ("switch_required", "a", "b"))
            failure = manager.rotate_after_failure(self.paths, "quota")
            self.assertEqual((failure.outcome, failure.marked_bad), ("awaiting_relay", False))
            self.assertEqual(self.paths.state_file.read_bytes(), before)
            manager.update_quota_policy(self.paths, pools=["Argon"])
            result = manager.ensure_active_account(self.paths, required_family="gemini")
            self.assertEqual(result.reason, "awaiting_relay")
            forced = manager.ensure_active_account(self.paths, required_family="gemini", force=True)
            self.assertEqual(forced.switched_to, "b")

    def test_watcher_defers_to_live_session_and_resumes_after_disable(self):
        with self.registration():
            event = self.quota_event()
            self.assertEqual(event.rotation.outcome, "awaiting_relay")
            self.assertFalse(event.restart_required)
            self.assertEqual(manager.load_state(self.paths)["active"], "a")
            manager.update_features(self.paths, {"relay": False})
            event = self.quota_event()
            self.assertTrue(event.rotated)
            self.assertTrue(event.restart_required)
            self.assertEqual(event.rotation.switched_to, "b")

    def test_standalone_policy_ignores_old_session_files_and_preferences(self):
        manager.update_features(self.paths, {"relay": False})
        state = manager.load_state(self.paths)
        state["relay_graceful"] = {"mode": "manual"}
        state["relay_switch_pause"] = {"source": "a", "reason": "no_standby"}
        manager.save_state(self.paths, state)
        for directory in ("idle", "workspace/running"):
            (self.paths.root / "relay" / directory).mkdir(parents=True)
        with patch.dict(sys.modules, {"agy_cli_manager.relay": None,
                                     "agy_cli_manager.relay.runtime": None,
                                     "agy_cli_manager.relay.persistent": None}):
            manager.set_switch_mode(self.paths, "manual")
            self.assertFalse(manager.ensure_active_account(self.paths).triggered)
            manager.set_switch_mode(self.paths, "auto")
            result = manager.ensure_active_account(self.paths)
            self.assertEqual((result.reason, result.switched_to), ("quota_exhausted", "b"))
            self.assertIsNotNone(manager.load_state(self.paths)["accounts"]["a"]["cooldown_until"])
            self.assertEqual(manager.get_status_snapshot(self.paths)["active"], "b")
            token = self.live / manager.MANAGED_PROFILE_FILES[0]
            self.assertEqual(json.loads(token.read_text())["token"]["access_token"], "b")

    def test_unconfirmed_credentials_still_require_explicit_recovery_when_disabled(self):
        state = manager.load_state(self.paths)
        state["pending_relay_switch"] = dict(
            previous_active="a", target="b", request_id="synthetic", required_family="gemini",
            started_at=manager.utc_now().isoformat(), reason="quota")
        manager.save_state(self.paths, state)
        manager.update_features(self.paths, {"relay": False})
        with self.assertRaisesRegex(ValueError, "switch NAME"):
            manager.ensure_active_account(self.paths)
        manager.switch_account(self.paths, "b")
        recovered = manager.load_state(self.paths)
        self.assertNotIn("pending_relay_switch", recovered)
        self.assertEqual(recovered["switch_history"][-1]["outcome"], "recovered")
        self.assertEqual(recovered["active"], "b")
