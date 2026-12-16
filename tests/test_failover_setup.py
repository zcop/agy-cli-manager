"""Failover setup uses only the manager's saved profiles and cached quota."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import manager, profile_history
from agy_cli_manager.failover_setup import configure, summary


class FailoverSetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name).resolve() / "manager")
        for call in ("subprocess.Popen", "agy_cli_manager.credential_store.read_linux_live_credential",
                     "agy_cli_manager.manager._refresh_native_locked", "agy_cli_manager.manager._activate_account_locked"):
            guard = patch(call, side_effect=AssertionError(f"Unexpected setup call to {call}"))
            guard.start()
            self.addCleanup(guard.stop)

    def assert_blocked(self, preset, message):
        before = self.paths.state_file.read_bytes() if self.paths.state_file.exists() else None
        with patch.object(manager, "save_state") as save:
            result = configure(self.paths, preset, apply=True)
            save.assert_not_called()
        self.assertFalse(result["applied"])
        self.assertIn(message, " ".join(result["blockers"]))
        if before is None:
            self.assertFalse(self.paths.root.exists())
        else:
            self.assertEqual(self.paths.state_file.read_bytes(), before)

    def test_preview_and_blocked_setup_do_not_create_a_manager(self):
        for preset in ("manual", "balanced", "aggressive", "custom"):
            with self.subTest(preset=preset):
                self.assertFalse(configure(self.paths, preset)["applied"])
                self.assertFalse(self.paths.root.exists())
        self.assert_blocked("balanced", "share-history")
        self.assert_blocked("aggressive", "login")

    def test_manual_setup_standalone_keeps_disabled_features_and_relay_preferences(self):
        state = dict(features={"relay": False, "auto-refresh": False}, switch_mode="auto",
                     relay_settings={"failover": True, "continuation": "tools"})
        manager.save_state(self.paths, state)
        with patch.dict(sys.modules, {"agy_cli_manager.relay": None}):
            self.assert_blocked("balanced", "features enable relay")
            result = configure(self.paths, "manual", apply=True)
        self.assertTrue(result["applied"])
        saved = manager.load_state(self.paths)
        self.assertEqual(saved["switch_mode"], "manual")
        self.assertEqual(saved["features"], state["features"])
        self.assertEqual(saved["relay_settings"], state["relay_settings"])
        self.assertFalse((self.paths.root / "relay").exists())

    def test_invalid_choices_fail_before_initialization(self):
        for preset, choices in (
            ("unknown", {}), ([], {}), ("balanced", {"threshold_percent": 15}),
            ("custom", {"unrecognized": True}), ("custom", {"threshold_percent": True}),
            ("custom", {"threshold_percent": -1}), ("custom", {"threshold_percent": 101}),
            ("custom", {"threshold_percent": float("nan")}), ("custom", {"at_threshold": "later"}),
            ("custom", {"on_exhaustion": "wait"}), ("custom", {"resume": "always"}),
            ("custom", {"include_tool_work": 1}), ("custom", {"on_exhaustion": "notify", "resume": "automatic"}),
            ("custom", {"at_threshold": []}),
            ("custom", {"on_exhaustion": "switch", "resume": "manual", "include_tool_work": True}),
        ):
            with self.subTest(preset=preset, choices=choices), self.assertRaises(ValueError):
                configure(self.paths, preset, apply=True, **choices)
        self.assertFalse(self.paths.root.exists())

    def profiles(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux relay with shared history links")
        doctor = patch("agy_cli_manager.relay.doctor.inspect_relay", return_value={"static_checks_passed": True})
        doctor.start()
        self.addCleanup(doctor.stop)
        live = self.paths.root / "live"
        shared = live / profile_history.CONVERSATIONS
        shared.mkdir(parents=True)
        state = dict(active="a", accounts={}, credential_backend="file", switch_mode="manual",
                     live_dir=str(live / ".gemini"), shared_conversations=str(shared))
        for name, value in (("a", 9), ("b", 90)):
            link = manager.account_dir(self.paths, name) / profile_history.CONVERSATIONS
            link.parent.mkdir(parents=True)
            link.symlink_to(shared, target_is_directory=True)
            token = link.parent / "antigravity-oauth-token"
            token.write_text(json.dumps({"token": {"access_token": name}}))
            pools = {pool: [dict(window=w, remaining_percent=value, reset_at="2099-01-01T00:00:00Z")
                            for w in ("5h", "weekly")] for pool in ("Argon", "Gemini Models")}
            state["accounts"][name] = dict(enabled=True, quota_pools_refreshed_at=manager.utc_now().isoformat(),
                                            quota_pools=pools, usage_families=manager._families_from_pools(pools))
        manager.save_state(self.paths, state)
        return state

    def test_immediate_followups_keep_automatic_resume_for_queued_chats_only(self):
        state = self.profiles()
        state["relay_options"] = {"follow_up": "immediate"}
        manager.save_state(self.paths, state)
        result = configure(self.paths, "balanced", apply=True)
        self.assertTrue(result["applied"])
        self.assertIn("Immediate follow-ups require manual resume.", "\n".join(summary(result)))
        saved = manager.load_state(self.paths)
        self.assertEqual(saved["relay_options"], {"follow_up": "immediate"})
        self.assertEqual(saved["relay_settings"], dict(failover=True, continuation="text"))

    def test_changing_failover_preset_preserves_task_limit_and_chat_stream(self):
        state = self.profiles()
        state["relay_settings"] = dict(failover=False, continuation="off", task_timeout_seconds=1200)
        state["relay_options"] = {"stream": "full"}
        manager.save_state(self.paths, state)
        self.assertTrue(configure(self.paths, "balanced", apply=True)["applied"])
        saved = manager.load_state(self.paths)
        self.assertEqual(saved["relay_settings"], dict(failover=True, continuation="text"))
        self.assertEqual(saved["relay_options"], dict(task_timeout_seconds=1200, stream="full"))

    def test_balanced_updates_all_settings_once_without_changing_profiles(self):
        state = self.profiles()
        state["features"] = {"auto-refresh": False, "dashboard": False, "future": False}
        state["relay_switch_pause"] = {"source": "a", "reason": "no_standby"}
        manager.save_state(self.paths, state)
        before = self.paths.state_file.read_bytes()
        with patch.object(manager, "save_state", wraps=manager.save_state) as save:
            preview = configure(self.paths, "balanced")
            self.assertIn("auto-refresh", " ".join(preview["warnings"]))
            self.assertIn("paused", " ".join(preview["warnings"]))
            self.assertEqual(self.paths.state_file.read_bytes(), before)
            save.assert_not_called()
            result = configure(self.paths, "balanced", expected=preview, apply=True)
            self.assertTrue(result["applied"])
            save.assert_called_once()
        saved = manager.load_state(self.paths)
        self.assertEqual(saved["features"], {**state["features"], "auto-refresh": True})
        self.assertEqual(saved["switch_mode"], "auto")
        self.assertEqual(saved["switch_policy"]["family_thresholds"]["gemini"], 10)
        self.assertEqual(saved["relay_graceful"]["wait"], "hold")
        self.assertEqual(saved["relay_graceful"]["mode"], "auto")
        self.assertEqual(saved["relay_settings"], {"failover": True, "continuation": "text"})
        self.assertNotIn("follow_up", saved.get("relay_options", {}))
        for key, value in state.items():
            if key not in ("switch_mode", "features"):
                self.assertEqual(saved[key], value)
        for name in state["accounts"]:
            link = manager.account_dir(self.paths, name) / profile_history.CONVERSATIONS
            self.assertEqual(str(link.readlink()), state["shared_conversations"])
            token = link.parent / "antigravity-oauth-token"
            self.assertEqual(json.loads(token.read_text()), {"token": {"access_token": name}})

    def test_aggressive_keeps_selected_pools_and_standby_rule(self):
        state = self.profiles()
        state["accounts"]["b"]["quota_pools"]["Argon"][0]["remaining_percent"] = 0
        for match in ("any", "all"):
            with self.subTest(match=match):
                policy = dict(configured=True, enabled=False, pools=["Argon", "Gemini Models"],
                              match=match, threshold_percent=4, max_age_seconds=600)
                manager.save_state(self.paths, dict(state, quota_policy=policy))
                result = configure(self.paths, "aggressive", apply=True)
                self.assertTrue(result["applied"])
                warnings = " ".join(result["warnings"])
                self.assertIn("repeat", warnings)
                self.assertEqual("No standby" in warnings, match == "any")
                saved = manager.load_state(self.paths)
                self.assertEqual(saved["quota_policy"], dict(policy, enabled=True, threshold_percent=10))
                self.assertEqual(saved["relay_graceful"]["wait"], "immediate")
                self.assertEqual(saved["relay_settings"], {"failover": True, "continuation": "tools"})

    def test_custom_keeps_window_and_saves_independent_timing_and_resume_choices(self):
        state = self.profiles()
        state["relay_graceful"] = dict(mode="manual", wait="hold", family="gemini",
                                       window="weekly", threshold_percent=10)
        manager.save_state(self.paths, state)
        result = configure(self.paths, "custom", apply=True, threshold_percent=17.5, at_threshold="idle",
                           on_exhaustion="switch", resume="manual")
        self.assertTrue(result["applied"])
        saved = manager.load_state(self.paths)
        self.assertEqual(saved["relay_graceful"], dict(state["relay_graceful"], mode="auto", wait="idle",
                                                       threshold_percent=17.5))
        self.assertEqual(saved["switch_policy"]["family_thresholds"]["gemini"], 17.5)
        self.assertEqual(saved["relay_settings"], {"failover": True, "continuation": "off"})
        self.assertFalse(saved["quota_policy"]["configured"])

    def test_unusable_standby_or_missing_history_cannot_enable_automatic_switching(self):
        state = self.profiles()
        for invalid in (dict(enabled=False), dict(cooldown_until="2099-01-01T00:00:00Z")):
            with self.subTest(invalid=invalid):
                accounts = dict(state["accounts"], b={**state["accounts"]["b"], **invalid})
                manager.save_state(self.paths, dict(state, accounts=accounts))
                self.assert_blocked("balanced", "standby")
        manager.save_state(self.paths, dict(state, shared_conversations=None))
        self.assert_blocked("aggressive", "share-history")
        manager.save_state(self.paths, state)
        for name, reason in (("a", "active"), ("b", "standby")):
            link = manager.account_dir(self.paths, name) / profile_history.CONVERSATIONS
            target = link.readlink()
            link.unlink()
            self.assert_blocked("balanced", reason)
            self.assertFalse(link.is_symlink())
            link.symlink_to(target, target_is_directory=True)
        standby = manager.account_dir(self.paths, "b") / profile_history.CONVERSATIONS
        (standby.parent / "antigravity-oauth-token").write_text("{}")
        self.assert_blocked("aggressive", "standby")

    def test_stale_standby_warns_and_defers_verification_to_runtime(self):
        state = self.profiles()
        state["accounts"]["b"].pop("quota_pools_refreshed_at")
        manager.save_state(self.paths, state)
        result = configure(self.paths, "balanced", apply=True)
        self.assertTrue(result["applied"])
        self.assertIn("verification", " ".join(result["warnings"]))
        self.assertEqual(manager.load_state(self.paths)["accounts"], state["accounts"])

    def test_review_keeps_explanations_with_their_settings_at_80_columns(self):
        state = self.profiles()
        state["quota_policy"] = dict(configured=True, pools=["Gemini Models"])
        state["accounts"]["b"]["quota_pools"]["Gemini Models"][1]["remaining_percent"] = .84
        manager.save_state(self.paths, state)
        review = configure(self.paths, "balanced")
        lines = summary(review, width=79)  # curses reserves the final column
        self.assertLessEqual(len(lines), 21)  # 24 rows less the title, spacing and footer
        column = lines[0].index("|")
        groups = {}
        label = None
        for line in lines:
            self.assertLessEqual(len(line), 79)
            if line[column] == "+":
                self.assertEqual(len(line), 79)
                self.assertIsNotNone(label)
                label = None
                continue
            self.assertEqual(line[column], "|")
            heading, text = line.split("|", 1)
            if heading.strip():
                self.assertIsNone(label)
                label = heading.strip()
            self.assertIsNotNone(label)
            groups[label] = groups.get(label, "") + text
        self.assertIn("No standby", groups["Warning"])
        self.assertIn("Gemini Models", groups["Quota rule"])
        self.assertIn("0%", groups["Relay at threshold"])
        self.assertIn("pool rule", groups["Verified quota error"])
        self.assertIn("uses tools", groups["Interrupted chats"])
        self.assertIn("next message", groups["Idle chats"])
        self.assertIn("Relaunch", groups["When changes apply"])
        self.assertIn("Google", groups["Auto-refresh"])

    def test_review_stacks_headings_over_wrapped_text_on_narrow_screens(self):
        review = configure(self.paths, "manual")
        lines = summary(review, width=36)
        self.assertTrue(all(len(line) <= 36 for line in lines))
        self.assertEqual(lines[0], "Manager switching")
        self.assertIn("-" * 36, lines)
        for group in "\n".join(lines).split("\n" + "-" * 36 + "\n"):
            heading, *notes = group.splitlines()
            self.assertFalse(heading.startswith(" "))
            self.assertTrue(notes)
            self.assertTrue(all(note.startswith("  ") for note in notes))
        self.assertIn("  Manual resume.", lines[lines.index("Interrupted chats") + 1])

    def test_manual_preset_cancels_only_automatic_requests(self):
        state = self.profiles()
        state.update(switch_mode="auto", relay_settings={"failover": True, "continuation": "tools"},
                     relay_graceful=dict(mode="auto", wait="immediate", family="gemini",
                                         window="weekly", threshold_percent=10))
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                pending = dict(automatic=automatic, source="a")
                manager.save_state(self.paths, dict(state, relay_graceful_pending=pending))
                result = configure(self.paths, "manual", apply=True)
                self.assertTrue(result["applied"])
                self.assertEqual("cancels" in " ".join(result["warnings"]), automatic)
                saved = manager.load_state(self.paths)
                self.assertEqual(saved.get("relay_graceful_pending"), None if automatic else pending)
                self.assertEqual(saved["relay_graceful"]["mode"], "manual")
                self.assertEqual(saved["relay_settings"], {"failover": False, "continuation": "off"})

    def test_recovery_journals_survive_blocked_apply(self):
        state = self.profiles()
        manager.save_state(self.paths, dict(state, pending_relay_switch={"target": "b", "previous_active": "a"}))
        self.assert_blocked("manual", manager.SWITCH_RECOVERY_MESSAGE)
        self.assert_blocked("balanced", manager.SWITCH_RECOVERY_MESSAGE)
        manager.save_state(self.paths, {**state, profile_history.MIGRATION: {"published": True}})
        self.assert_blocked("aggressive", profile_history.RESUME)

    def test_stale_preview_cannot_silently_enable_new_usage_checks(self):
        state = self.profiles()
        preview = configure(self.paths, "balanced")
        manager.save_state(self.paths, dict(state, features={"auto-refresh": False}))
        before = self.paths.state_file.read_bytes()
        with self.assertRaises(ValueError):
            configure(self.paths, "balanced", apply=True, expected=preview)
        self.assertEqual(self.paths.state_file.read_bytes(), before)

    def test_same_number_of_pools_or_changed_launch_defaults_invalidate_review(self):
        state = self.profiles()
        state["quota_policy"] = dict(configured=True, pools=["Argon"])
        for update in (dict(quota_policy=dict(configured=True, pools=["Gemini Models"])),
                       dict(relay_settings=dict(failover=False, continuation="tools"))):
            with self.subTest(update=update):
                manager.save_state(self.paths, state)
                preview = configure(self.paths, "balanced")
                manager.save_state(self.paths, {**state, **update})
                before = self.paths.state_file.read_bytes()
                with self.assertRaisesRegex(ValueError, "changed elsewhere"):
                    configure(self.paths, "balanced", apply=True, expected=preview)
                self.assertEqual(self.paths.state_file.read_bytes(), before)
