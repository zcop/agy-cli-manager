"""Manager-only quota checks with disposable profiles and no AGY calls."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import manager, quota_checks


class QuotaChecksTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name))
        manager.ensure_layout(self.paths)
        state = dict(active="a", switch_mode="auto", accounts={}, features={"relay": False})
        for name, value in (("a", 0), ("b", 85)):
            token = manager.account_dir(self.paths, name) / ".gemini" / manager.MANAGED_PROFILE_FILES[0]
            token.parent.mkdir(parents=True)
            token.write_text('{"token":{"access_token":"synthetic"}}')
            state["accounts"][name] = dict(enabled=True, usage_families={"gemini": {
                window: dict(status="known", value=value, reset_at="2099-01-01T00:00:00Z")
                for window in manager.USAGE_WINDOW_NAMES}})
        manager.save_state(self.paths, state)
        refresh = patch.object(manager, "_refresh_native_locked", side_effect=self.refresh)
        self.probe = refresh.start()
        self.addCleanup(refresh.stop)

    def refresh(self, paths, name, *args, **kwargs):
        state = manager.load_state(paths)
        state["accounts"][name]["quota_pools_refreshed_at"] = manager.utc_now().isoformat()
        manager.save_state(paths, state)

    def standby(self):
        return quota_checks.select_standby_locked(
            self.paths, manager.load_state(self.paths), family="gemini", binary="fake")

    def verify(self):
        return quota_checks.verify_active_locked(
            self.paths, manager.load_state(self.paths), "a", "fake", family="gemini", check_standby=True)

    def test_only_a_real_standby_probe_spends_the_interval(self):
        self.refresh(self.paths, "b")
        state, selected, _ = self.standby()
        self.assertEqual(selected, "b")
        self.assertNotIn("relay_graceful_standby_at", state)
        self.probe.assert_not_called()
        del state["accounts"]["b"]["quota_pools_refreshed_at"]
        manager.save_state(self.paths, state)
        self.probe.side_effect = ValueError("unavailable")
        self.assertIsNone(self.standby()[1])
        self.assertIsNone(self.standby()[1])
        self.probe.assert_called_once()

        # A genuine exhaustion can still verify the standby immediately.
        self.probe.side_effect = self.refresh
        result = self.verify()
        self.assertEqual((result.outcome, result.selected), ("ready", "b"))
        self.assertEqual(self.verify().outcome, "throttled")
        self.assertEqual([call.args[1] for call in self.probe.call_args_list], ["b", "a", "b"])
        self.assertEqual(manager.load_state(self.paths)["active"], "a")

    def test_rechecks_active_quota_after_refreshing_standby(self):
        def recover(paths, name, *args, **kwargs):
            self.refresh(paths, name)
            if name == "b":
                state = manager.load_state(paths)
                for reading in state["accounts"]["a"]["usage_families"]["gemini"].values():
                    reading["value"] = 90
                manager.save_state(paths, state)

        self.probe.side_effect = recover
        result = self.verify()
        self.assertEqual((result.outcome, result.selected), ("quota_changed", None))
        self.assertEqual(self.probe.call_count, 2)

    def test_auto_refresh_disabled_prevents_all_probes(self):
        manager.update_features(self.paths, {"auto-refresh": False})
        state = manager.load_state(self.paths)
        quota_checks.refresh_due_locked(self.paths, state, "fake")
        self.assertEqual(self.verify().outcome, "refresh_required")
        self.assertIsNone(self.standby()[1])
        self.probe.assert_not_called()

    def test_due_refresh_checks_profile_but_allows_cached_zero(self):
        state = manager.load_state(self.paths)
        state["accounts"]["a"]["enabled"] = False
        quota_checks.refresh_due_locked(self.paths, state, "fake")
        self.probe.assert_not_called()
        state["accounts"]["a"]["enabled"] = True
        state = quota_checks.refresh_due_locked(self.paths, state, "fake")
        quota_checks.refresh_due_locked(self.paths, state, "fake")
        self.probe.assert_called_once()
