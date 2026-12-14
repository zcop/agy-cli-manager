from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import cli, manager
from agy_cli_manager.relay import graceful, rules


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        self.low = dict(status="known", value=10, reset_at="2026-06-02T00:00:00Z")
        self.meta = dict(quota_pools_refreshed_at=self.now.isoformat(), usage_families={
            "gemini": {"short": {**self.low, "value": 11}, "weekly": self.low},
            "other": {"short": {**self.low, "value": 0}},
        })
        self.state = dict(active="a", accounts={"a": self.meta}, quota_policy={"max_age_seconds": 60})
        self.rule = rules.get_rule(self.state)

    def test_threshold_inclusive_by_family_and_window_in_both_modes(self):
        for mode in ("manual", "auto"):
            rule = dict(self.rule, mode=mode)
            for family, window, threshold, expected in (
                ("gemini", "either", 10, True), ("gemini", "short", 10, False),
                ("gemini", "weekly", 10, True), ("gemini", "weekly", 9.9, False),
                ("other", "short", 0, True), ("other", "weekly", 10, False),
            ):
                with self.subTest(mode=mode, family=family, window=window, threshold=threshold):
                    rule.update(family=family, window=window, threshold_percent=threshold)
                    self.assertEqual(rules.matches(self.state, rule, self.now), expected)
        self.state["active"] = "missing"
        self.assertFalse(rules.matches(self.state, self.rule, self.now))

    def test_requires_fresh_reading_and_future_reset(self):
        self.assertTrue(rules.matches(self.state, self.rule, self.now + timedelta(seconds=60)))
        self.assertFalse(rules.matches(self.state, self.rule, self.now + timedelta(seconds=61)))
        self.assertFalse(rules.matches(self.state, self.rule, self.now - timedelta(seconds=1)))
        for stamp in (None, 1, "invalid", "2026-06-01T00:00:00"):
            self.meta["quota_pools_refreshed_at"] = stamp
            self.assertFalse(rules.matches(self.state, self.rule, self.now))
        self.meta["quota_pools_refreshed_at"] = self.now.isoformat()
        for reset in (None, False, "invalid", "2026-06-02T00:00:00", self.now.isoformat()):
            self.low["reset_at"] = reset
            self.assertFalse(rules.matches(self.state, self.rule, self.now))

    def test_pool_notice_only_uses_valid_low_limits(self):
        self.state["quota_policy"].update(configured=True, pools=["Custom"], threshold_percent=8)
        valid = dict(window="weekly", remaining_percent=7, reset_at=self.low["reset_at"])
        self.meta["quota_pools"] = {"Custom": [
            dict(valid, window="5h", remaining_percent=8, reset_at="2026-06-03T00:00:00Z"),
            dict(valid, remaining_percent=0, reset_at=None),
            dict(valid, remaining_percent=0, reset_at=self.now.isoformat()),
            dict(valid, remaining_percent=False), valid,
        ]}
        self.assertEqual(rules.decision(self.state, self.rule, self.now).low_readings, {
            "Custom": dict(window="weekly", remaining_percent=7, last_reset_at="2026-06-03T00:00:00+00:00"),
        })
        self.assertFalse(rules.matches(self.state, self.rule, self.now + timedelta(seconds=61)))
        self.state["quota_policy"]["pools"] = []
        self.assertFalse(rules.matches(self.state, self.rule, self.now))

    def test_bad_data_cannot_request_a_switch(self):
        for value in (None, -1, 101, True, "9", float("nan"), float("inf")):
            self.low["value"] = value
            self.assertFalse(rules.matches(self.state, self.rule, self.now))
        self.low.update(status="unknown", value=0)
        self.assertFalse(rules.matches(self.state, self.rule, self.now))
        self.low["status"] = "known"
        for changes in (dict(wait="wrong"), dict(family="unknown"), dict(threshold_percent=True)):
            bad = dict(self.rule, mode="auto", **changes)
            self.assertFalse(rules.matches(self.state, bad, self.now))
            self.assertEqual(rules.get_rule({"relay_graceful": bad})["mode"], "manual")


class RelayRuleCLITests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name) / "manager")
        manager.save_state(self.paths, dict(live_dir=str(Path(tmp.name) / "live"), switch_mode="manual"))

    def invoke(self, *args, code=0):
        argv = ["agy-cli-manager", "--root", str(self.paths.root), "relay", *args]
        output = io.StringIO()
        with (patch.object(sys, "argv", argv), redirect_stdout(output),
              patch.object(manager, "_refresh_native_locked", side_effect=AssertionError)):
            self.assertEqual(cli.main(), code)
        return json.loads(output.getvalue()) if "--json" in args else output.getvalue()

    def test_read_preview_edit_and_return_to_manual(self):
        initial = self.paths.state_file.read_bytes()
        current = self.invoke("graceful", "--json")
        self.assertFalse(current["saved"])
        self.assertEqual(current["rule"], dict(mode="manual", family="gemini", window="either",
                                                threshold_percent=10, wait="hold"))
        options = ("--mode", "auto", "--family", "other", "--window", "weekly",
                   "--threshold", "8.5", "--wait", "idle")
        preview = self.invoke("graceful", *options, "--preview")
        for part in ("Preview only", "Claude/GPT", "weekly", "8.5%", "auto-refresh", "accepting prompts"):
            self.assertIn(part, preview)
        self.assertEqual(self.paths.state_file.read_bytes(), initial)
        result = self.invoke("graceful", *options, "--json")
        self.assertTrue(result["saved"])
        self.assertFalse(result["matches"])
        state = manager.load_state(self.paths)
        self.assertEqual(result["rule"], state["relay_graceful"])
        self.assertEqual(state["switch_mode"], "manual")
        manual = self.invoke("graceful", "--mode", "manual")
        self.assertIn("Warn when fresh cached usage", manual)
        self.assertIn("/relay switch", manual)
        self.assertEqual(self.invoke("graceful", "--json")["rule"], dict(result["rule"], mode="manual"))

    def test_immediate_requires_auto_and_returning_to_manual_restores_hold(self):
        initial = self.paths.state_file.read_bytes()
        with redirect_stderr(io.StringIO()) as message, self.assertRaises(SystemExit) as error:
            self.invoke("graceful", "--wait", "immediate")
        self.assertEqual(error.exception.code, 2)
        self.assertIn("requires --mode auto", message.getvalue())
        self.assertEqual(self.paths.state_file.read_bytes(), initial)
        description = self.invoke("graceful", "--mode", "auto", "--wait", "immediate")
        self.assertIn("interrupts other running chats", description)
        self.assertIn("Manual requests wait", description)
        self.assertEqual(self.invoke("graceful", "--json")["rule"]["wait"], "immediate")
        self.assertEqual(self.invoke("graceful", "--mode", "manual", "--json")["rule"], rules.DEFAULT)

    def test_only_changed_rules_clear_automatic_requests(self):
        for automatic in (True, False):
            state = manager.load_state(self.paths)
            state["relay_graceful"] = dict(rules.DEFAULT, mode="auto")
            state["relay_graceful_pending"] = {"automatic": automatic}
            state["relay_graceful_suppressed"] = {"source": "a"}
            manager.save_state(self.paths, state)
            self.invoke("graceful", "--mode", "manual", "--preview")
            self.invoke("graceful", "--mode", "auto")
            self.assertEqual(state, manager.load_state(self.paths))
            self.invoke("graceful", "--mode", "manual")
            updated = manager.load_state(self.paths)
            self.assertNotIn("relay_graceful_suppressed", updated)
            self.assertEqual("relay_graceful_pending" in updated, not automatic)

    def test_preview_reports_effective_pool_policy_without_saving(self):
        state = manager.load_state(self.paths)
        state.update(active="a", accounts={"a": {
            "quota_pools_refreshed_at": manager.utc_now().isoformat(),
            "quota_pools": {"Argon": [dict(remaining_percent=12, reset_at="2099-01-01T00:00:00Z")]},
        }})
        manager.save_state(self.paths, state)
        policy = manager.update_quota_policy(self.paths, pools=["Argon", "Other"], threshold_percent=12)
        initial = self.paths.state_file.read_bytes()
        options = ("graceful", "--mode", "auto", "--threshold", "1", "--preview")
        preview = self.invoke(*options, "--json")
        self.assertTrue(preview["matches"])
        self.assertEqual(preview["quota_source"], "pools")
        self.assertEqual(preview["quota_policy"], policy)
        self.assertEqual(list(preview["low_readings"]), ["Argon"])
        for part in ("Argon", "ANY", "12%", "inactive"):
            self.assertIn(part, self.invoke(*options))
        self.assertEqual(self.paths.state_file.read_bytes(), initial)
        manager.update_quota_policy(self.paths, match="all")
        self.assertFalse(self.invoke(*options, "--json")["matches"])
        manager.update_quota_policy(self.paths, enabled=False)
        self.assertEqual(self.invoke("graceful", "--json")["quota_source"], "disabled")

    def test_reject_invalid_threshold_without_saving(self):
        initial = self.paths.state_file.read_bytes()
        for value in ("-1", "101", "nan", "inf"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.invoke("graceful", "--mode", "auto", "--threshold", value)
            self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.paths.state_file.read_bytes(), initial)

    def test_request_and_cancel_delegate_to_shared_switch(self):
        with patch.object(graceful, "request") as request:
            request.return_value = dict(status="blocked", message="No verified standby.")
            self.assertEqual(self.invoke("switch", "--json", code=1), request.return_value)
            request.assert_called_once_with(self.paths, cancel=False)
            request.return_value = dict(status="cancelled", message="Switch cancelled.")
            self.assertEqual(self.invoke("switch", "--cancel").strip(), "Switch cancelled.")
            request.assert_called_with(self.paths, cancel=True)
