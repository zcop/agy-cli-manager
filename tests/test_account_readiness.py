"""Active account checks work with the optional relay disabled."""
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import manager
from agy_cli_manager.account_readiness import AccountBlock, ReadyAccount, active_account, cached_quota_block


class AccountReadinessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name))
        self.home = manager.account_dir(self.paths, "a")
        self.token = self.home / ".gemini/antigravity-cli/antigravity-oauth-token"
        self.token.parent.mkdir(parents=True)
        self.token.write_text('{"token":{"access_token":"synthetic"}}')
        self.meta = {"enabled": True}
        self.state = {"accounts": {"a": self.meta}, "active": "a", "features": {"relay": False}}
        self.future = manager.utc_now() + timedelta(days=1)

    def test_profile_access_is_local_and_independent_of_switch_thresholds(self):
        proxy = {"enabled": True, "url": "http://localhost:9001", "label": "local"}
        self.meta.update(proxy=proxy, usage_status="known", usage_value=1, reset_at=self.future.isoformat())
        manager.save_state(self.paths, self.state)
        with (patch.dict("sys.modules", {"agy_cli_manager.relay": None}),
              patch.object(manager, "_refresh_native_locked", side_effect=AssertionError),
              patch.object(manager, "save_state", side_effect=AssertionError)):
            result = active_account(self.paths, manager.load_state(self.paths), family="gemini")
        self.assertEqual(result, ReadyAccount(self.home, proxy))
        self.assertFalse((self.paths.root / "relay").exists())

    def test_profile_and_family_checks_are_distinct(self):
        self.meta.update(usage_status="known", usage_value=0,
                         family_cooldowns={"gemini": self.future.isoformat()})
        self.assertIsInstance(active_account(self.paths, self.state), ReadyAccount)
        self.assertIsInstance(active_account(self.paths, self.state, family="other"), ReadyAccount)
        self.assertEqual(active_account(self.paths, self.state, family="gemini"), AccountBlock("all_quota_exhausted"))
        self.assertEqual(active_account(self.paths, self.state, family="gemini", check_quota=False),
                         AccountBlock("cooldown"))

    def test_earliest_reset_requires_both_windows_on_one_enabled_profile(self):
        def zero(days):
            return dict(status="known", value=0, reset_at=(self.future + timedelta(days=days)).isoformat())

        accounts = {"a": dict(usage_windows={"short": zero(1), "weekly": zero(3)}),
                    "b": dict(usage_windows={"short": zero(2)}),
                    "c": dict(enabled=False, usage_windows={"short": zero(0)})}
        self.assertEqual(cached_quota_block(accounts, "a", "gemini"),
                         AccountBlock("all_quota_exhausted", self.future + timedelta(days=2)))
        accounts["b"] = {}
        self.assertEqual(cached_quota_block(accounts, "a", "gemini"), AccountBlock("quota_exhausted"))

    def test_unavailable_accounts_return_structured_reasons(self):
        self.token.unlink()
        self.assertEqual(active_account(self.paths, self.state), AccountBlock("invalid_credential"))
        self.meta["enabled"] = False
        self.assertEqual(active_account(self.paths, self.state), AccountBlock("disabled"))
        self.state["active"] = None
        self.assertEqual(active_account(self.paths, self.state), AccountBlock("no_active_account"))
        self.state["accounts"].clear()
        self.assertEqual(active_account(self.paths, self.state), AccountBlock("empty_pool"))
