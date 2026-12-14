"""The CLI and dashboard render a manager decision without applying it."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agy_cli_manager import cli, manager


class PreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name) / "manager")
        self.decision = dict(
            active="primary", action="switch", reason="pool_quota_exhausted",
            candidate="backup", source="pools", required_family=None,
            low_readings={"Argon": {"remaining_percent": 3.5, "window": "weekly"}},
            blocked_reason=None, reset_at=None,
        )

    def command(self, *args):
        argv = ["agy-cli-manager", "--root", str(self.paths.root), "ensure-active", *args]
        with patch("sys.argv", argv), patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(cli.main(), 0)
            return output.getvalue()

    def test_json_preview_forwards_options_and_never_applies_decision(self):
        with (patch.object(manager, "preview_failover", return_value=self.decision) as preview,
              patch.object(cli, "ensure_active_account", side_effect=AssertionError("unexpected switch"))):
            payload = json.loads(self.command("--preview", "--force", "--family", "other", "--json"))
        self.assertEqual(payload, self.decision)
        preview.assert_called_once_with(self.paths, force=True, required_family="other")
        self.assertFalse(self.paths.root.exists())

    def test_text_preview_explains_block_and_reset_without_terminal_controls(self):
        self.decision.update(action="blocked", candidate=None, blocked_reason="low_quota",
                             reset_at="2099-01-01T00:00:00Z", active="primary\n\033[2J")
        with patch.object(manager, "preview_failover", return_value=self.decision):
            text = self.command("--preview")
        for fragment in ("No changes", "Switch blocked", "low quota", "2099-01-01", "Argon (weekly)", "3.5%"):
            self.assertIn(fragment, text)
        self.assertNotIn("\033", text)
        self.assertNotIn("primary\n", text)

    def test_no_standby_is_never_reported_as_active_ok(self):
        for reason in ("no_candidate", "pool_quota_exhausted"):
            result = manager.EnsureActiveResult(False, "auto", "primary", "primary", None, reason, 0)
            with self.subTest(reason=reason), patch.object(cli, "ensure_active_account", return_value=result):
                self.assertIn("No eligible standby", self.command())

    def test_preview_explains_exhaustion_without_changing_the_profile(self):
        manager.ensure_layout(self.paths)
        token = manager.account_dir(self.paths, "primary") / ".gemini" / manager.MANAGED_PROFILE_FILES[0]
        token.parent.mkdir(parents=True)
        token.write_text('{"token":{"access_token":"synthetic"}}')
        manager.save_state(self.paths, dict(
            active="primary", accounts={"primary": dict(enabled=True, usage_status="known", usage_value=0)},
            live_dir=str(self.paths.root / "live/.gemini"), credential_backend="file", features={"relay": False},
        ))
        before = self.paths.state_file.read_bytes()
        text = self.command("--preview", "--family", "gemini")
        self.assertIn("Would clear the active selection", text)
        self.assertIn("min (gemini)", text)
        self.assertEqual(self.paths.state_file.read_bytes(), before)
        self.assertIn("Active selection cleared", self.command("--family", "gemini"))
        self.assertIsNone(manager.load_state(self.paths)["active"])

    def dashboard(self, *keys):
        screen = Mock()
        screen.getmaxyx.return_value = (24, 120)
        screen.getch.side_effect = keys
        with (patch.object(cli, "_init_dashboard_colors"), patch.object(cli.curses, "curs_set"),
              patch.object(cli, "_color_attr", return_value=0), patch.object(cli.time, "sleep")):
            self.assertEqual(cli._dashboard(screen, self.paths), 0)
        return "\n".join(call.args[2] for call in screen.addstr.call_args_list)

    def test_dashboard_only_previews_on_request_and_reuses_snapshot_while_scrolling(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False, "relay": False})
        with (patch.object(manager, "preview_failover", return_value=self.decision) as preview,
              patch.object(cli, "_start_usage_refresh_worker", side_effect=AssertionError("unexpected refresh"))):
            text = self.dashboard(-1, ord("?"), ord("j"), -1, 27, ord("q"))
        preview.assert_called_once_with(self.paths)
        self.assertIn("Preview Switch", text)
        self.assertIn("backup", text)
        self.assertIn("Argon (weekly)", text)

    def test_dashboard_does_not_wait_on_lock_during_background_refresh(self):
        manager.update_features(self.paths, {"log-watch": False})
        with (patch.object(cli, "_pick_auto_refresh_target", return_value=("primary", None)),
              patch.object(cli, "_start_usage_refresh_worker") as worker,
              patch.object(manager, "preview_failover", side_effect=AssertionError("preview blocked"))):
            text = self.dashboard(ord("?"), ord("q"))
        worker.assert_called_once()
        self.assertIn("Refresh in progress for primary", text)

    def test_dashboard_toggle_and_edit_preserve_default_family_until_pools_selected(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        original = manager.get_quota_policy(self.paths)
        text = self.dashboard(ord("b"), ord("q"))
        self.assertIn("OFF | Gemini family", text)
        self.assertEqual(manager.get_quota_policy(self.paths), dict(original, enabled=False))
        text = self.dashboard(ord("f"), ord("e"), ord("s"), ord("q"))
        self.assertIn("ON | Gemini family", text)
        self.assertEqual(manager.get_quota_policy(self.paths), original)

    def test_dashboard_distinguishes_manual_switch_mode_from_disabled_quota_policy(self):
        manager.update_features(self.paths, {"log-watch": False, "auto-refresh": False})
        manager.set_switch_mode(self.paths, "manual")
        policy = manager.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="all")
        text = self.dashboard(ord("b"), ord("q"))
        self.assertIn("Switch: manual", text)
        self.assertIn("Quota policy: ALL", text)
        self.assertIn("Quota policy: OFF", text)
        self.assertEqual(manager.get_quota_policy(self.paths), dict(policy, enabled=False))
