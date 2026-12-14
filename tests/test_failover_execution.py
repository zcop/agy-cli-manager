"""The cached preview and the real manager must select the same account."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import manager as m, preview_failover


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.paths = m.build_paths(base / "manager")
        m.ensure_layout(self.paths)
        self.now = m.utc_now()
        self.live = base / "live/.gemini" / m.MANAGED_PROFILE_FILES[0]
        self.runtime = self.paths.runtime_dir / ".gemini" / m.MANAGED_PROFILE_FILES[0]
        state = dict(active=None, accounts={}, live_dir=str(base / "live/.gemini"),
                     credential_backend="file", features={"relay": False})
        for name in ("a", "b"):
            token = self.token(name)
            token.parent.mkdir(parents=True)
            token.write_text(json.dumps({"token": {"access_token": name}}))
            state["accounts"][name] = dict(enabled=True)
        m.save_state(self.paths, state)
        m.switch_account(self.paths, "a")
        self.usage((9, 90), (90, 90))

    def token(self, name):
        return m.account_dir(self.paths, name) / ".gemini" / m.MANAGED_PROFILE_FILES[0]

    def usage(self, active, standby):
        state = m.load_state(self.paths)
        for name, values in (("a", active), ("b", standby)):
            pools = {label: [dict(window=window, remaining_percent=value,
                                  reset_at=(self.now + timedelta(days=1)).isoformat())
                             for window in ("5h", "weekly")]
                     for label, value in zip(("Gemini Models", "Argon"), values)}
            state["accounts"][name].update(quota_pools=pools, usage_families=m._families_from_pools(pools),
                                            quota_pools_refreshed_at=self.now.isoformat())
        m.save_state(self.paths, state)

    def preview(self, **kwargs):
        before = {p: p.read_bytes() for p in (self.paths.state_file, self.paths.lock_file, self.live, self.runtime)}
        with (patch.object(m, "save_state", side_effect=AssertionError("preview wrote state")),
              patch.object(m, "_activate_account_locked", side_effect=AssertionError("preview activated")),
              patch.object(m.subprocess, "run", side_effect=AssertionError("preview launched a process"))):
            result = preview_failover(self.paths, **kwargs)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        return result

    def test_preview_uninitialized_manager_does_not_create_it(self):
        other = m.build_paths(self.paths.root / "other")
        self.assertEqual(preview_failover(other)["action"], "blocked")
        self.assertFalse(other.root.exists())

    def test_custom_default_family_threshold_controls_both_sides(self):
        m.update_switch_policy(self.paths, gemini_usage_threshold_percent=15)
        self.usage((14, 90), (13, 90))
        self.assertEqual(m.decide_quota_failover(m.load_state(self.paths)).action, "switch")
        plan = self.preview()
        self.assertEqual(plan["threshold_percent"], 15)
        self.assertEqual((plan["action"], plan["blocked_reason"]), ("blocked", "low_quota"))
        self.assertEqual(m.ensure_active_account(self.paths).active, "a")
        state = m.load_state(self.paths)
        self.assertIsNone(state["accounts"]["a"].get("cooldown_until"))
        self.assertFalse(state["accounts"]["a"].get("fail_count"))
        self.usage((14, 90), (16, 90))
        self.assertEqual(self.preview()["candidate"], "b")
        self.assertEqual(m.ensure_active_account(self.paths).switched_to, "b")
        self.assertIsNotNone(m.load_state(self.paths)["accounts"]["a"]["cooldown_until"])

    def test_manual_and_disabled_preview(self):
        m.set_switch_mode(self.paths, "manual")
        decision = self.preview()
        self.assertEqual((decision["action"], decision["candidate"]), ("warn", "b"))
        self.assertEqual(self.preview(force=True)["action"], "switch")
        self.assertFalse(m.ensure_active_account(self.paths).triggered)
        m.update_quota_policy(self.paths, enabled=False)
        self.assertEqual(self.preview(force=True)["reason"], "quota_disabled")
        self.assertEqual(m.ensure_active_account(self.paths, force=True).active, "a")

    def test_family_check_and_route_respect_named_pools(self):
        m.update_quota_policy(self.paths, match="all", pools=["Gemini Models", "Argon"])
        self.assertEqual(self.preview()["match"], "all")
        self.assertEqual(self.preview(required_family="gemini")["action"], "stay")
        self.assertEqual(m.ensure_active_account(self.paths, required_family="gemini").active, "a")
        route = m.resolve_route(self.paths, "gemini", fallback_strategy="strict-family")
        self.assertEqual((route.active, route.outcome), ("a", "switch_required"))
        m.update_quota_policy(self.paths, match="any")
        self.usage((9, 90), (90, 0))
        self.assertEqual(self.preview(required_family="gemini")["action"], "blocked")
        self.assertEqual(m.ensure_active_account(self.paths, required_family="gemini").active, "a")
        self.usage((9, 90), (90, 90))
        self.assertEqual(self.preview(required_family="gemini")["candidate"], "b")
        self.assertEqual(m.ensure_active_account(self.paths, required_family="gemini").switched_to, "b")

    def test_cooldown_applies_to_default_and_named_pools_but_allows_another_pool(self):
        state = m.load_state(self.paths)
        state["accounts"]["b"]["family_cooldowns"] = {"gemini": (self.now + timedelta(hours=1)).isoformat()}
        m.save_state(self.paths, state)
        self.assertEqual(self.preview()["action"], "blocked")
        m.update_quota_policy(self.paths, pools=["Gemini Models"])
        self.assertEqual(self.preview()["action"], "blocked")
        self.assertEqual(m.ensure_active_account(self.paths).active, "a")
        self.usage((0, 0), (90, 90))
        m.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="all")
        self.assertEqual(self.preview()["candidate"], "b")
        self.assertEqual(m.ensure_active_account(self.paths).switched_to, "b")

    def test_invalid_credentials_and_stale_readings_cannot_authorize_a_switch(self):
        state = m.load_state(self.paths)
        stale = (self.now - timedelta(hours=3)).isoformat()
        state["accounts"]["a"]["quota_pools_refreshed_at"] = stale
        m.save_state(self.paths, state)
        self.assertEqual(self.preview()["reason"], "usage_not_current")
        self.assertFalse(m.ensure_active_account(self.paths).triggered)
        self.usage((9, 90), (90, 90))
        state = m.load_state(self.paths)
        state["accounts"]["b"]["quota_pools_refreshed_at"] = stale
        m.save_state(self.paths, state)
        self.assertEqual(self.preview()["blocked_reason"], "unverified")
        self.assertEqual(m.ensure_active_account(self.paths).active, "a")
        self.usage((9, 90), (90, 90))
        self.token("b").write_text("{}")
        for pools in (None, ["Gemini Models"]):
            if pools:
                m.update_quota_policy(self.paths, pools=pools)
            self.assertEqual(self.preview()["action"], "blocked")
            self.assertEqual(m.ensure_active_account(self.paths).active, "a")
            self.assertEqual(self.live.read_bytes(), self.token("a").read_bytes())

    def test_simultaneous_checks_commit_one_switch(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(m.ensure_active_account, [self.paths] * 4))
        self.assertEqual(sum(r.triggered for r in results), 1)
        self.assertEqual(m.load_state(self.paths)["active"], "b")
        self.assertEqual(len(m.load_state(self.paths)["switch_history"]), 1)

    def test_external_quota_report_obeys_policy_and_preserves_failure_metadata(self):
        m.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="all")
        self.assertEqual(m.rotate_after_failure(self.paths, "quota").outcome, "not_triggered")
        self.usage((0, 0), (0, 0))
        blocked = m.rotate_after_failure(self.paths, "quota")
        self.assertEqual((blocked.outcome, blocked.active, blocked.marked_bad), ("no_candidate", "a", False))
        self.usage((0, 0), (90, 90))
        m.update_quota_policy(self.paths, enabled=False)
        self.assertEqual(m.rotate_after_failure(self.paths, "quota").outcome, "not_triggered")
        m.update_quota_policy(self.paths, enabled=True)
        rotated = m.rotate_after_failure(self.paths, "quota", cooldown_minutes=7, request_id="example")
        self.assertEqual((rotated.switched_to, rotated.cooldown_minutes), ("b", 7))
        history, = m.load_state(self.paths)["switch_history"]
        self.assertEqual(history["request_id"], "example")

    def test_real_failure_after_manual_switch_back_is_not_a_duplicate(self):
        self.assertEqual(m.rotate_after_failure(self.paths, "quota").switched_to, "b")
        self.assertEqual(m.rotate_after_failure(self.paths, "quota").outcome, "already_switched")
        m.clear_bad(self.paths, "a")
        m.switch_account(self.paths, "a")
        self.assertEqual(m.rotate_after_failure(self.paths, "quota").switched_to, "b")

    def test_failed_commit_restores_profiles_without_publishing_cooldowns(self):
        before = self.paths.state_file.read_bytes()
        with patch.object(m, "save_state", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                m.ensure_active_account(self.paths)
        self.assertEqual(before, self.paths.state_file.read_bytes())
        for token in (self.live, self.runtime):
            self.assertEqual(token.read_bytes(), self.token("a").read_bytes())

    def test_interrupt_after_atomic_save_keeps_the_new_credentials(self):
        save = m.save_state

        def interrupted(paths, state):
            save(paths, state)
            raise KeyboardInterrupt

        with patch.object(m, "save_state", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            m.ensure_active_account(self.paths)
        self.assertEqual(m.load_state(self.paths)["active"], "b")
        for token in (self.live, self.runtime):
            self.assertEqual(token.read_bytes(), self.token("b").read_bytes())
