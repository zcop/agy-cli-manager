"""Policy inputs must agree across cached snapshots, the CLI and Python."""
from contextlib import redirect_stdout
from datetime import timedelta
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import cli, manager


class PolicyMetadataTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = manager.build_paths(root / "manager")
        manager.ensure_layout(self.paths)
        self.now = manager.utc_now()
        self.reset = (self.now + timedelta(hours=2)).isoformat()
        state = dict(active="a", accounts={}, live_dir=str(root / "live/.gemini"),
                     credential_backend="file", features={"relay": False})
        for name, value in (("a", 9), ("b", 81)):
            token = manager.account_dir(self.paths, name) / ".gemini" / manager.MANAGED_PROFILE_FILES[0]
            token.parent.mkdir(parents=True)
            token.write_text(json.dumps({"token": {"access_token": name}}))
            pools = {
                pool: [dict(window=window, remaining_percent=amount, reset_at=self.reset)
                       for window in ("5h", "weekly")]
                for pool, amount in (("Gemini Models", value), ("Claude and GPT models", 76))
            }
            state["accounts"][name] = dict(enabled=True, quota_pools=pools,
                                           usage_families=manager._families_from_pools(pools),
                                           quota_pools_refreshed_at=self.now.isoformat())
        manager.save_state(self.paths, state)

    def test_legacy_update_preserves_other_windows_and_pool_freshness(self):
        before = manager.load_state(self.paths)["accounts"]["a"]
        result = manager.update_account_runtime_metadata(
            self.paths, "a", usage_status="known", usage_value="42", reset_at="2099-01-01T01:00:00+01:00")
        saved = manager.load_state(self.paths)["accounts"]["a"]
        for meta in (result, saved):
            short = dict(status="known", value=42, reset_at="2099-01-01T00:00:00+00:00")
            self.assertEqual(meta["usage_families"]["gemini"]["short"], short)
            self.assertEqual(meta["usage_windows"]["short"], short)
            self.assertEqual(meta["usage_windows"]["weekly"], before["usage_families"]["gemini"]["weekly"])
            self.assertEqual(meta["usage_families"]["other"], before["usage_families"]["other"])
            self.assertEqual(meta["usage_value"], 42)
            self.assertEqual(meta["reset_at"], short["reset_at"])
            self.assertEqual(meta["quota_pools"], before["quota_pools"])
            self.assertEqual(meta["quota_pools_refreshed_at"], before["quota_pools_refreshed_at"])
            self.assertIsNone(meta["last_live_check_at"])

    def test_cli_explicit_short_overrides_legacy_and_weekly_is_independent(self):
        argv = ["agy-cli-manager", "--root", str(self.paths.root), "update-meta", "a",
                "--usage-status", "unknown", "--usage-value", "99", "--reset-at", self.reset,
                "--short-usage-status", "known", "--short-usage-value", "0",
                "--short-reset-at", "2099-01-01T00:00:00Z", "--weekly-usage-status", "known",
                "--weekly-usage-value", "87.5", "--weekly-reset-at", self.reset, "--json"]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(), 0)
        result = json.loads(output.getvalue())
        expected = dict(short=dict(status="known", value=0, reset_at="2099-01-01T00:00:00+00:00"),
                        weekly=dict(status="known", value=87.5, reset_at=self.reset))
        self.assertEqual(result["usage_windows"], expected)
        self.assertEqual(result["usage_families"]["gemini"], expected)
        self.assertEqual(manager.load_state(self.paths)["accounts"]["a"]["usage_value"], 0)

    def test_explicit_live_timestamp_does_not_refresh_named_pools(self):
        manager.update_quota_policy(self.paths, pools=["Gemini Models"])
        stale = (self.now - timedelta(days=1)).isoformat()
        state = manager.load_state(self.paths)
        state["accounts"]["a"]["quota_pools_refreshed_at"] = stale
        manager.save_state(self.paths, state)
        meta = manager.update_account_runtime_metadata(
            self.paths, "a", weekly_usage_value=53, last_live_check_at=self.now)
        self.assertEqual(meta["last_live_check_at"], self.now.isoformat())
        self.assertEqual(meta["usage_windows"]["weekly"]["value"], 53)
        self.assertEqual(meta["quota_pools_refreshed_at"], stale)
        self.assertFalse(meta["quota_evaluation"]["fresh"])
        self.assertFalse(manager.ensure_active_account(self.paths).triggered)

    def test_invalid_percentages_leave_saved_metadata_unchanged(self):
        before = self.paths.state_file.read_bytes()
        for value in (True, -1, 101, "nan", "inf", "unknown"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                manager.update_account_runtime_metadata(self.paths, "a", short_usage_value=50, weekly_usage_value=value)
            self.assertEqual(self.paths.state_file.read_bytes(), before)

    def test_cached_cooldown_expires_without_syncing_display_status(self):
        manager.mark_bad(self.paths, "b", "test", 1)
        state = manager.load_state(self.paths)
        meta = state["accounts"]["b"]
        self.assertEqual(meta["status"], "cooldown")
        until = manager.parse_timestamp(meta["cooldown_until"])
        with patch.object(manager, "utc_now", return_value=until):
            selected, _, _ = manager._select_quota_standby(self.paths, state, required_family="gemini")
            self.assertEqual(selected, "b")
        meta["status"] = "standby"
        with patch.object(manager, "utc_now", return_value=until - timedelta(seconds=1)):
            self.assertEqual(manager._eligible_switch_candidates(state, exclude="a"), [])

    def test_enabled_toggle_preserves_default_family_mode(self):
        original = manager.get_quota_policy(self.paths)
        off = manager.update_quota_policy(self.paths, enabled=False)
        self.assertEqual(off, dict(original, enabled=False))
        self.assertEqual(manager.ensure_active_account(self.paths).active, "a")
        self.assertEqual(manager.update_quota_policy(self.paths, enabled=True), original)
        self.assertEqual(manager.decide_quota_failover(manager.load_state(self.paths)).source, "family")

    def test_enabled_toggle_preserves_selected_pools_and_empty_selection_guard(self):
        original = manager.update_quota_policy(
            self.paths, pools=["Gemini Models", "Claude and GPT models"], match="all")
        manager.update_quota_policy(self.paths, enabled=False)
        self.assertEqual(manager.update_quota_policy(self.paths, enabled=True), original)
        with self.assertRaisesRegex(ValueError, "Select at least one"):
            manager.update_quota_policy(self.paths, pools=[])
        self.assertEqual(manager.get_quota_policy(self.paths), original)
