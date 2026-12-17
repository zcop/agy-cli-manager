"""Regression coverage for manager state and account lifecycle bugs."""

from __future__ import annotations

import tempfile
import unittest
import json
import subprocess
import io
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agy_cli_manager import manager as m


def json_token(label: str) -> str:
    return json.dumps({"token": {"access_token": f"access-{label}", "refresh_token": f"refresh-{label}"}})


TOKEN_PATH = Path(".gemini/antigravity-cli/antigravity-oauth-token")


class ManagerRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agy-manager-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.live_home = self.base / "live"
        self.paths = m.build_paths(self.base / "manager")
        live_patch = mock.patch.object(m, "default_live_dir", return_value=self.live_home / ".gemini")
        live_patch.start()
        self.addCleanup(live_patch.stop)
        m.ensure_layout(self.paths)

    @staticmethod
    def token(home: Path) -> Path:
        return home / TOKEN_PATH

    def add(self, name: str) -> None:
        source = self.base / f"source-{name}"
        token = self.token(source)
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text(f"token-{name}", encoding="utf-8")
        m.add_account(self.paths, name, source)

    def test_account_paths_cannot_escape_or_follow_symlink(self) -> None:
        self.add("a")
        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel"
        sentinel.write_text("keep", encoding="utf-8")
        for name in ("../../outside", "../outside", ".", "..", "bad\\name"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                m.save_account_profile(self.paths, name, self.base / "source-a", overwrite=True)
        (self.paths.accounts_dir / "linked").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            m.save_account_profile(self.paths, "linked", self.base / "source-a", overwrite=True)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")

    def test_remove_standby_preserves_active_and_retains_private_recovery(self):
        self.add("a")
        self.add("b")
        live = self.token(self.live_home).read_bytes()
        runtime = self.token(self.paths.runtime_dir).read_bytes()
        result = m.remove_account(self.paths, "b")
        self.assertTrue(result["removed"])
        self.assertFalse(m.account_dir(self.paths, "b").exists())
        self.assertNotIn("b", m.get_status_snapshot(self.paths)["accounts"])
        self.assertEqual(m.load_state(self.paths)["active"], "a")
        self.assertEqual(self.token(self.live_home).read_bytes(), live)
        self.assertEqual(self.token(self.paths.runtime_dir).read_bytes(), runtime)
        self.assertEqual(self.token(Path(result["recovery_path"])).read_text(), "token-b")
        self.assertEqual(Path(result["recovery_path"]).parent.stat().st_mode & 0o777, 0o700)

    def test_remove_refuses_active_missing_unsafe_and_live_profiles(self):
        self.add("a")
        self.add("b")
        before = self.paths.state_file.read_bytes()
        for name in ("a", "missing", "../a"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                m.remove_account(self.paths, name)
        self.assertEqual(self.paths.state_file.read_bytes(), before)
        (self.paths.accounts_dir / "linked").symlink_to(self.base / "source-b", target_is_directory=True)
        with self.assertRaises(ValueError):
            m.remove_account(self.paths, "linked")
        state = m.load_state(self.paths)
        state["live_dir"] = str(m.account_dir(self.paths, "b") / ".gemini")
        m.save_state(self.paths, state)
        with self.assertRaises(ValueError):
            m.remove_account(self.paths, "b")

    def test_remove_state_failure_restores_saved_profile(self):
        self.add("a")
        self.add("b")
        before = self.paths.state_file.read_bytes()
        with mock.patch.object(m, "save_state", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                m.remove_account(self.paths, "b")
        self.assertEqual(self.paths.state_file.read_bytes(), before)
        self.assertEqual(self.token(m.account_dir(self.paths, "b")).read_text(), "token-b")

    def test_remove_confirmation_requires_exact_name(self):
        from agy_cli_manager import cli
        self.add("a")
        self.add("b")
        with mock.patch("builtins.input", return_value="yes"), redirect_stdout(io.StringIO()):
            self.assertIsNone(cli._confirm_remove_account(self.paths, "b"))
        self.assertTrue(m.account_dir(self.paths, "b").exists())
        with mock.patch("builtins.input", return_value="b"), redirect_stdout(io.StringIO()):
            self.assertTrue(cli._confirm_remove_account(self.paths, "b")["removed"])

    def test_interrupted_state_write_keeps_previous_state(self) -> None:
        self.add("a")
        old_state = self.paths.state_file.read_text(encoding="utf-8")

        def interrupted_dump(data, handle, **kwargs):
            handle.write('{"active":')
            raise OSError("simulated interrupted write")

        with mock.patch.object(m.json, "dump", side_effect=interrupted_dump):
            with self.assertRaises(OSError):
                m.save_state(self.paths, m.load_state(self.paths))
        self.assertEqual(self.paths.state_file.read_text(encoding="utf-8"), old_state)

    def test_status_read_does_not_revert_concurrent_switch(self) -> None:
        self.add("a")
        self.add("b")
        original_sync = m.sync_state_from_disk
        switched = False

        def interleaved_switch(paths, state):
            nonlocal switched
            result = original_sync(paths, state)
            if not switched:
                switched = True
                m.switch_account(paths, "b")
            return result

        with mock.patch.object(m, "sync_state_from_disk", side_effect=interleaved_switch):
            m.format_status(self.paths)
        self.assertEqual(m.load_state(self.paths)["active"], "b")

    def test_clearing_live_dir_stays_cleared_after_reload_and_switch(self) -> None:
        self.add("a")
        self.add("b")
        original_live = self.token(self.live_home).read_text(encoding="utf-8")
        m.set_live_dir(self.paths, None)
        self.assertIsNone(m.get_live_dir(m.load_state(self.paths)))
        m.switch_account(self.paths, "b")
        self.assertIsNone(m.get_live_dir(m.load_state(self.paths)))
        self.assertEqual(self.token(self.live_home).read_text(encoding="utf-8"), original_live)

    def test_failover_with_only_invalid_standbys_finishes_cleanly(self) -> None:
        self.add("a")
        self.add("b")
        self.token(m.account_dir(self.paths, "b")).unlink()
        result = m.rotate_after_failure(self.paths, "quota")
        state = m.load_state(self.paths)
        self.assertEqual(result.outcome, "no_candidate")
        self.assertIsNone(state["active"])
        self.assertEqual(state["switch_runtime"]["status"], "no_account")
        self.assertEqual(state["accounts"]["a"]["fail_count"], 1)

    def test_named_models_probe_does_not_touch_live_or_runtime_during_switch(self) -> None:
        for name in ("a", "b", "c"):
            self.add(name)

        def run_models(home, **kwargs):
            self.assertEqual(home, m.account_dir(self.paths, "b"))
            m.switch_account(self.paths, "c")
            return [{"name": "model"}]

        with mock.patch.object(m, "_run_agy_models_command", side_effect=run_models):
            m.list_models(self.paths, "b")
        self.assertEqual(m.load_state(self.paths)["active"], "c")
        self.assertEqual(self.token(self.live_home).read_text(encoding="utf-8"), "token-c")
        self.assertEqual(self.token(self.paths.runtime_dir).read_text(encoding="utf-8"), "token-c")

    def test_identity_probe_uses_selected_account_home(self) -> None:
        self.add("a")
        self.add("b")

        def run_probe(*args, **kwargs):
            self.assertEqual(kwargs["env"]["HOME"], str(m.account_dir(self.paths, "b")))
            if m.sys.platform.startswith("linux"):
                self.assertEqual(
                    kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"],
                    "unix:path=/tmp/agy-cli-manager-isolated-no-keyring",
                )
            m.switch_account(self.paths, "b")
            return subprocess.CompletedProcess(args[0], 0, "b@example.com", "")

        with mock.patch.object(m, "resolve_agy_binary", return_value="agy"), \
             mock.patch.object(m.subprocess, "run", side_effect=run_probe):
            identity = m.probe_profile_identity_via_usage(m.account_dir(self.paths, "b"))
        self.assertEqual(identity["account_name"], "b@example.com")
        self.assertEqual(self.token(self.live_home).read_text(encoding="utf-8"), "token-b")

    def test_active_usage_refresh_does_not_copy_new_active_token_to_old_account(self) -> None:
        self.add("a")
        self.add("b")
        payload = json.dumps({"token": {"access_token": "access-a"}})
        self.token(self.live_home).write_text(payload, encoding="utf-8")
        self.token(m.account_dir(self.paths, "a")).write_text(payload, encoding="utf-8")

        def fake_cloudcode(token, endpoint, body):
            self.assertEqual(token, "access-a")
            if endpoint == m.CODE_ASSIST_LOAD_PATH:
                m.switch_account(self.paths, "b")
                return {"cloudaicompanionProject": "project-a"}
            return {"groups": []}

        with mock.patch.object(m, "resolve_agy_binary", side_effect=ValueError("not installed")), \
             mock.patch.object(m, "_cloudcode_request", side_effect=fake_cloudcode), \
             mock.patch.object(m, "_best_effort_live_identity", return_value=None):
            result = m.refresh_account_usage(self.paths)
        self.assertEqual(result.account, "a")
        self.assertEqual(self.token(m.account_dir(self.paths, "a")).read_text(encoding="utf-8"), payload)
        self.assertEqual(self.token(self.live_home).read_text(encoding="utf-8"), "token-b")

    def test_failed_login_preserves_live_token(self) -> None:
        self.add("a")
        with mock.patch.object(m.os, "isatty", return_value=True), \
             mock.patch.object(m, "resolve_agy_binary", return_value="/fake/agy"), \
             mock.patch.object(m.subprocess, "Popen", side_effect=FileNotFoundError):
            with self.assertRaises(ValueError):
                m.login_account(self.paths, "b", None)
        self.assertEqual(self.token(self.live_home).read_text(encoding="utf-8"), "token-a")
        self.assertEqual(m.load_state(self.paths)["active"], "a")

    def test_successful_standby_login_keeps_current_live_account(self) -> None:
        self.add("a")

        def fake_login(*args, **kwargs):
            home = Path(kwargs["env"]["HOME"])
            self.assertNotEqual(home, self.live_home)
            token = self.token(home)
            token.parent.mkdir(parents=True)
            token.write_text("token-b", encoding="utf-8")
            return mock.Mock(poll=mock.Mock(return_value=0))

        with mock.patch.object(m.os, "isatty", return_value=True), \
             mock.patch.object(m, "resolve_agy_binary", return_value="/fake/agy"), \
             mock.patch.object(m.subprocess, "Popen", side_effect=fake_login), \
             mock.patch.object(m, "resolve_login_profile_identity", return_value={}), \
             redirect_stdout(io.StringIO()):
            self.assertEqual(m.login_account(self.paths, "b", None), "b")
        self.assertEqual(m.load_state(self.paths)["active"], "a")
        self.assertEqual(self.token(self.live_home).read_text(encoding="utf-8"), "token-a")
        self.assertEqual(self.token(m.account_dir(self.paths, "b")).read_text(encoding="utf-8"), "token-b")

    def test_unified_login_switch_and_rollback(self):
        self.add("a")
        payload = dict(json.loads(json_token("b")), unified=True, id_token_email="b@example.test")

        def login(home, *args, **kwargs):
            token = home / ".gemini" / m.UNIFIED_TOKEN
            token.parent.mkdir(parents=True)
            token.write_text(json.dumps(payload))
            (home / ".gemini" / m.UNIFIED_SESSION).touch()

        with mock.patch.object(m.os, "isatty", return_value=True), \
             mock.patch.object(m, "resolve_agy_binary", return_value="/fake/agy"), \
             mock.patch.object(m, "_run_interactive_agy_login", side_effect=login), \
             mock.patch.object(m, "_best_effort_live_identity", side_effect=AssertionError):
            self.assertEqual(m.login_account(self.paths, "b", None), "b")
        state = m.load_state(self.paths)
        self.assertEqual(state["active"], "a")
        self.assertEqual(state["accounts"]["b"]["identity"]["email"], "b@example.test")
        self.assertEqual(m._extract_access_token(m.account_dir(self.paths, "b")), "access-b")

        def check(label):
            for home in (self.live_home, self.paths.runtime_dir):
                if label == "a":
                    self.assertEqual(self.token(home).read_text(), "token-a")
                else:
                    self.assertEqual(m._extract_access_token(home), "access-b")
                self.assertEqual(self.token(home).exists(), label == "a")
                for filename in (m.UNIFIED_TOKEN, m.UNIFIED_SESSION):
                    self.assertEqual((home / ".gemini" / filename).is_file(), label == "b")

        check("a")
        m.switch_account(self.paths, "b")
        check("b")
        copy_profile = m._copy_account_profile

        def fail_runtime_copy(source, target):
            copy_profile(source, target)
            if target == self.paths.runtime_dir:
                raise OSError("disk full")

        with mock.patch.object(m, "_copy_account_profile", side_effect=fail_runtime_copy):
            with self.assertRaises(OSError):
                m.switch_account(self.paths, "a")
        check("b")
        m.switch_account(self.paths, "a")
        check("a")

    def test_session_marker_alone_is_not_a_login(self):
        profile = self.base / ".gemini"
        marker = profile / m.UNIFIED_SESSION
        marker.parent.mkdir(parents=True)
        marker.touch()
        self.assertFalse(m.profile_has_login_artifacts(profile))

    def test_file_login_does_not_inherit_desktop_credentials_or_xdg_paths(self) -> None:
        self.add("a")
        original_state = self.paths.state_file.read_bytes()
        original_runtime = self.token(self.paths.runtime_dir).read_bytes()

        def fake_login(*args, **kwargs):
            env = kwargs["env"]
            home = Path(env["HOME"])
            self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"],
                             "unix:path=/tmp/agy-cli-manager-isolated-no-keyring")
            for variable in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
                self.assertTrue(Path(env[variable]).is_relative_to(home))
            # A failed login must also leave the active profile and state intact.
            raise FileNotFoundError("simulated login launch failure")

        with mock.patch.dict(m.os.environ, {
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/desktop/bus",
            "XDG_CONFIG_HOME": str(self.live_home / ".config"),
            "XDG_DATA_HOME": str(self.live_home / ".local/share"),
        }), mock.patch.object(m.sys, "platform", "linux"), \
             mock.patch.object(m, "_effective_credential_backend", return_value="file"), \
             mock.patch.object(m.os, "isatty", return_value=True), \
             mock.patch.object(m, "resolve_agy_binary", return_value="/fake/agy"), \
             mock.patch.object(m.subprocess, "Popen", side_effect=fake_login):
            with self.assertRaises(ValueError):
                m.login_account(self.paths, "b", None)
        self.assertEqual(self.paths.state_file.read_bytes(), original_state)
        self.assertEqual(self.token(self.paths.runtime_dir).read_bytes(), original_runtime)
        self.assertEqual(self.token(self.live_home).read_text(), "token-a")

    def test_quota_summary_preserves_gemini_and_other_families(self) -> None:
        summary = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.5, "resetTime": "2026-09-27T19:20:24Z"},
                        {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.25, "resetTime": "2026-09-29T06:06:04Z"},
                    ],
                },
                {
                    "displayName": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
                    "buckets": [
                        {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 0.75, "resetTime": "2026-09-27T19:20:24Z"},
                        {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1.0, "resetTime": "2026-10-04T14:20:24Z"},
                    ],
                },
            ]
        }
        families, bucket_count = m._parse_quota_families_from_summary(summary)
        self.assertEqual(bucket_count, 4)
        self.assertEqual(families["gemini"]["short"]["value"], 50.0)
        self.assertEqual(families["gemini"]["weekly"]["value"], 25.0)
        self.assertEqual(families["other"]["short"]["value"], 75.0)
        self.assertEqual(families["other"]["weekly"]["value"], 100.0)

    def test_quota_requests_use_daily_cloud_code_backend(self) -> None:
        # The prod host reports every bucket as full; agy itself uses daily.
        self.assertEqual(m.CODE_ASSIST_BASE_URL, "https://daily-cloudcode-pa.googleapis.com")

    def test_refresh_reads_gemini_quota_from_model_buckets(self) -> None:
        self.add("a")
        self.token(m.account_dir(self.paths, "a")).write_text(json_token("a"), encoding="utf-8")
        summary = {
            "groups": [
                {
                    "displayName": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus, Claude Sonnet, GPT-OSS",
                    "buckets": [
                        {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 0.3069284, "resetTime": "2026-11-26T17:58:43Z"},
                        {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 0, "resetTime": "2026-11-19T22:58:43Z"},
                    ],
                }
            ]
        }
        model_quota = {
            "buckets": [
                {"tokenType": "WTUS", "modelId": "chat_20706", "remainingFraction": 1},
                {"tokenType": "WTUS", "modelId": "claude-opus-5-5-high", "remainingFraction": 0, "resetTime": "2026-11-19T22:58:43Z"},
                {"tokenType": "WTUS", "modelId": "gemini-2.5-pro", "remainingFraction": 0.0062278667, "resetTime": "2026-11-19T21:01:05Z"},
                {"tokenType": "WTUS", "modelId": "gemini-3-flash", "remainingFraction": 0.0062278667, "resetTime": "2026-11-19T21:01:05Z"},
                {"tokenType": "WTUS", "modelId": "tab_flash_lite_preview", "remainingFraction": 1},
            ]
        }

        def fake_cloudcode(token, endpoint, body):
            if endpoint == m.CODE_ASSIST_LOAD_PATH:
                return {"cloudaicompanionProject": "project-a"}
            if endpoint == m.CODE_ASSIST_QUOTA_SUMMARY_PATH:
                return summary
            if endpoint == m.CODE_ASSIST_QUOTA_PATH:
                return model_quota
            raise AssertionError(endpoint)

        with mock.patch.object(m, "resolve_agy_binary", side_effect=ValueError("not installed")), \
             mock.patch.object(m, "_cloudcode_request", side_effect=fake_cloudcode), \
             mock.patch.object(m, "_best_effort_live_identity", return_value=None), \
             mock.patch.object(m, "ensure_active_account"):
            result = m.refresh_account_usage(self.paths, "a")

        gemini = result.usage_families["gemini"]
        other = result.usage_families["other"]
        self.assertEqual(gemini["short"]["status"], "known")
        self.assertEqual(gemini["short"]["value"], 0.62)
        self.assertEqual(gemini["short"]["reset_at"], "2026-11-19T21:01:05+00:00")
        self.assertEqual(gemini["weekly"]["status"], "unknown")
        self.assertEqual(other["short"]["value"], 0.0)
        self.assertEqual(other["weekly"]["value"], 30.69)
        meta = m.load_state(self.paths)["accounts"]["a"]
        self.assertEqual(meta["usage_families"]["gemini"]["short"]["value"], 0.62)
        self.assertTrue(m._is_family_quota_exhausted(meta, family="gemini", now=m.parse_timestamp("2026-11-19T18:00:00+00:00")))
        self.assertTrue(m._is_family_quota_exhausted(meta, family="other", now=m.parse_timestamp("2026-11-19T18:00:00+00:00")))

    def test_expired_model_bucket_does_not_mask_current_blocking_bucket(self) -> None:
        now = m.parse_timestamp("2026-11-20T12:00:00+00:00")
        expired = {"modelId": "gemini-old", "remainingFraction": 0, "resetTime": "2026-11-20T10:00:00Z"}
        current = {"modelId": "gemini-current", "remainingFraction": 0.02, "resetTime": "2026-11-20T15:00:00Z"}
        for order in ([expired, current], [current, expired]):
            with self.subTest(first=order[0]["modelId"]):
                families, count = m._parse_quota_families_from_model_buckets({"buckets": order}, now=now)
                self.assertEqual(count, 2)
                short = families["gemini"]["short"]
                self.assertEqual(short["value"], 2.0)
                self.assertEqual(short["reset_at"], "2026-11-20T15:00:00+00:00")
                self.assertTrue(m._is_family_quota_exhausted({"usage_families": families}, now, family="gemini"))

    def test_expired_model_buckets_are_used_only_without_current_bucket(self) -> None:
        now = m.parse_timestamp("2026-11-20T12:00:00+00:00")
        buckets = [
            {"modelId": "gemini-a", "remainingFraction": 0.5, "resetTime": "2026-11-20T09:00:00Z"},
            {"modelId": "gemini-b", "remainingFraction": 0, "resetTime": "2026-11-20T10:00:00Z"},
        ]
        families, _ = m._parse_quota_families_from_model_buckets({"buckets": buckets}, now=now)
        self.assertEqual(families["gemini"]["short"]["value"], 0.0)
        self.assertFalse(m._is_family_quota_exhausted({"usage_families": families}, now, family="gemini"))

    def test_equal_fraction_model_buckets_keep_latest_reset(self) -> None:
        now = m.parse_timestamp("2026-11-20T12:00:00+00:00")
        later_check = m.parse_timestamp("2026-11-20T14:00:00+00:00")
        early = {"modelId": "gemini-2.5-pro", "remainingFraction": 0.01, "resetTime": "2026-11-20T13:00:00Z"}
        late = {"modelId": "gemini-3-flash", "remainingFraction": 0.01, "resetTime": "2026-11-20T15:00:00Z"}
        for order in ([early, late], [late, early]):
            with self.subTest(first=order[0]["modelId"]):
                families, _ = m._parse_quota_families_from_model_buckets({"buckets": order}, now=now)
                short = families["gemini"]["short"]
                self.assertEqual(short["value"], 1.0)
                self.assertEqual(short["reset_at"], "2026-11-20T15:00:00+00:00")
                meta = {"usage_families": families}
                self.assertTrue(m._is_family_quota_exhausted(meta, later_check, family="gemini"))

    def test_equal_fraction_model_bucket_without_reset_counts_as_latest(self) -> None:
        now = m.parse_timestamp("2026-11-20T12:00:00+00:00")
        timed = {"modelId": "gemini-2.5-pro", "remainingFraction": 0, "resetTime": "2026-11-20T13:00:00Z"}
        open_ended = {"modelId": "gemini-3-flash", "remainingFraction": 0}
        for order in ([timed, open_ended], [open_ended, timed]):
            with self.subTest(first=order[0]["modelId"]):
                families, _ = m._parse_quota_families_from_model_buckets({"buckets": order}, now=now)
                self.assertIsNone(families["gemini"]["short"]["reset_at"])

    def test_model_quota_failure_keeps_summary_usage(self) -> None:
        self.add("a")
        self.token(m.account_dir(self.paths, "a")).write_text(json_token("a"), encoding="utf-8")

        def fake_cloudcode(token, endpoint, body):
            if endpoint == m.CODE_ASSIST_LOAD_PATH:
                return {"cloudaicompanionProject": "project-a"}
            if endpoint == m.CODE_ASSIST_QUOTA_SUMMARY_PATH:
                return {"groups": [{"displayName": "Claude and GPT models", "buckets": [
                    {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 0.5, "resetTime": "2026-11-19T22:58:43Z"},
                ]}]}
            raise ValueError("Cloud Code request failed with HTTP 500.")

        with mock.patch.object(m, "resolve_agy_binary", side_effect=ValueError("not installed")), \
             mock.patch.object(m, "_cloudcode_request", side_effect=fake_cloudcode), \
             mock.patch.object(m, "_best_effort_live_identity", return_value=None), \
             mock.patch.object(m, "ensure_active_account"):
            result = m.refresh_account_usage(self.paths, "a")
        self.assertEqual(result.usage_families["other"]["short"]["value"], 50.0)
        self.assertEqual(result.usage_families["gemini"]["short"]["status"], "unknown")

    def test_legacy_usage_windows_migrate_to_gemini_family(self) -> None:
        meta = {
            "usage_windows": {
                "short": {"status": "known", "value": 42.0, "reset_at": None},
                "weekly": {"status": "known", "value": 84.0, "reset_at": None},
            }
        }
        m._sync_legacy_usage_fields(meta)
        self.assertEqual(meta["usage_families"]["gemini"], meta["usage_windows"])
        self.assertEqual(meta["usage_families"]["other"]["short"]["status"], "unknown")

    def test_family_aware_failover_uses_requested_family_quota(self) -> None:
        self.add("a")
        self.add("b")
        state = m.load_state(self.paths)
        for name, gemini_value, other_value in (
            ("a", 90.0, 0.0),
            ("b", 0.0, 80.0),
        ):
            state["accounts"][name]["usage_families"] = {
                "gemini": {
                    "short": {"status": "known", "value": gemini_value, "reset_at": "2099-01-01T00:00:00+00:00"},
                    "weekly": {"status": "known", "value": 90.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                },
                "other": {
                    "short": {"status": "known", "value": other_value, "reset_at": "2099-01-01T00:00:00+00:00"},
                    "weekly": {"status": "known", "value": 90.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                },
            }
            m._sync_legacy_usage_fields(state["accounts"][name])
        m.save_state(self.paths, state)
        m.switch_account(self.paths, "a")

        result = m.ensure_active_account(self.paths, required_family="other")

        self.assertTrue(result.triggered)
        self.assertEqual(result.reason, "other_quota_exhausted")
        self.assertEqual(result.switched_to, "b")
        updated = m.load_state(self.paths)
        self.assertEqual(updated["active"], "b")
        self.assertIsNone(updated["accounts"]["a"].get("cooldown_until"))
        self.assertIsNotNone(updated["accounts"]["a"]["family_cooldowns"]["other"])

    def test_family_aware_failover_does_not_select_depleted_candidate(self) -> None:
        self.add("a")
        self.add("b")
        state = m.load_state(self.paths)
        for name in ("a", "b"):
            state["accounts"][name]["usage_families"] = {
                family: {
                    "short": {"status": "known", "value": 0.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                    "weekly": {"status": "known", "value": 50.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                }
                for family in ("gemini", "other")
            }
            m._sync_legacy_usage_fields(state["accounts"][name])
        m.save_state(self.paths, state)
        m.switch_account(self.paths, "a")

        result = m.ensure_active_account(self.paths, required_family="gemini")

        self.assertIsNone(result.switched_to)
        self.assertIsNone(m.load_state(self.paths)["active"])

    def test_switch_policy_supports_per_family_thresholds(self) -> None:
        policy = m.update_switch_policy(
            self.paths,
            gemini_usage_threshold_percent=15.0,
            other_usage_threshold_percent=5.0,
        )
        self.assertEqual(policy["family_thresholds"], {"gemini": 15.0, "other": 5.0})

    def test_route_defaults_to_same_family_on_another_account(self) -> None:
        self.add("a")
        self.add("b")
        state = m.load_state(self.paths)
        for name, gemini_value in (("a", 0.0), ("b", 80.0)):
            state["accounts"][name]["usage_families"] = {
                "gemini": {
                    "short": {"status": "known", "value": gemini_value, "reset_at": "2099-01-01T00:00:00+00:00"},
                    "weekly": {"status": "known", "value": 80.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                },
                "other": {
                    "short": {"status": "known", "value": 90.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                    "weekly": {"status": "known", "value": 90.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                },
            }
            m._sync_legacy_usage_fields(state["accounts"][name])
        m.save_state(self.paths, state)
        m.switch_account(self.paths, "a")

        result = m.resolve_route(self.paths, "gemini")

        self.assertEqual(result.outcome, "account_switch")
        self.assertEqual(result.selected_family, "gemini")
        self.assertEqual(result.active, "b")

    def test_route_can_prefer_other_family_on_same_account(self) -> None:
        self.add("a")
        self.add("b")
        state = m.load_state(self.paths)
        for name, gemini_value in (("a", 0.0), ("b", 80.0)):
            state["accounts"][name]["usage_families"] = {
                "gemini": {
                    "short": {"status": "known", "value": gemini_value, "reset_at": "2099-01-01T00:00:00+00:00"},
                    "weekly": {"status": "known", "value": 80.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                },
                "other": {
                    "short": {"status": "known", "value": 90.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                    "weekly": {"status": "known", "value": 90.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                },
            }
            m._sync_legacy_usage_fields(state["accounts"][name])
        m.save_state(self.paths, state)
        m.switch_account(self.paths, "a")

        result = m.resolve_route(self.paths, "gemini", fallback_strategy="same-account-first")

        self.assertEqual(result.outcome, "family_fallback")
        self.assertEqual(result.selected_family, "other")
        self.assertEqual(result.active, "a")
        self.assertIsNone(result.switched_to)

    def test_weekly_exhaustion_triggers_family_failover(self) -> None:
        self.add("a")
        self.add("b")
        state = m.load_state(self.paths)
        for name, weekly_value in (("a", 0.0), ("b", 75.0)):
            state["accounts"][name]["usage_families"] = {
                "gemini": {
                    "short": {"status": "known", "value": 100.0, "reset_at": "2099-01-01T00:00:00+00:00"},
                    "weekly": {"status": "known", "value": weekly_value, "reset_at": "2099-01-02T00:00:00+00:00"},
                },
                "other": m._default_usage_windows(),
            }
            m._sync_legacy_usage_fields(state["accounts"][name])
        m.save_state(self.paths, state)
        m.switch_account(self.paths, "a")

        result = m.ensure_active_account(self.paths, required_family="gemini")

        self.assertEqual(result.reason, "gemini_quota_exhausted")
        self.assertEqual(result.switched_to, "b")

    def test_keyring_only_live_profile_can_be_imported(self) -> None:
        payload = json_token("keyring").encode()
        with mock.patch.object(m, "_effective_credential_backend", return_value="secret-service"), \
             mock.patch("agy_cli_manager.credential_store.read_linux_live_credential", return_value=payload), \
             mock.patch("agy_cli_manager.credential_store.write_linux_live_credential"), \
             mock.patch.object(m, "_agy_processes_running", return_value=[]):
            m.import_current(self.paths, "keyring-only", self.live_home / ".gemini")

        saved = self.token(m.account_dir(self.paths, "keyring-only"))
        self.assertEqual(saved.read_bytes(), payload)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)

    def test_failed_secret_service_switch_rolls_back_files_and_state(self) -> None:
        self.add("a")
        self.add("b")
        for name in ("a", "b"):
            self.token(m.account_dir(self.paths, name)).write_text(json_token(name), encoding="utf-8")
        m.switch_account(self.paths, "a")
        before_live = self.token(self.live_home).read_bytes()
        before_runtime = self.token(self.paths.runtime_dir).read_bytes()

        with mock.patch.object(m, "_effective_credential_backend", return_value="secret-service"), \
             mock.patch("agy_cli_manager.credential_store.read_linux_live_credential", return_value=json_token("a").encode()), \
             mock.patch("agy_cli_manager.credential_store.write_linux_live_credential", side_effect=ValueError("simulated store failure")), \
             mock.patch("agy_cli_manager.credential_store.restore_linux_live_credential"), \
             mock.patch.object(m, "_agy_processes_running", return_value=[]):
            with self.assertRaisesRegex(ValueError, "simulated store failure"):
                m.switch_account(self.paths, "b")

        self.assertEqual(m.load_state(self.paths)["active"], "a")
        self.assertEqual(self.token(self.live_home).read_bytes(), before_live)
        self.assertEqual(self.token(self.paths.runtime_dir).read_bytes(), before_runtime)

    def test_isolated_keyring_login_captures_new_and_restores_original(self) -> None:
        original = json_token("original").encode()
        captured = json_token("captured").encode()
        login_profile = self.base / "login-home" / ".gemini"
        login_profile.mkdir(parents=True)
        with mock.patch.object(m, "_effective_credential_backend", return_value="secret-service"), \
             mock.patch.object(m, "_agy_processes_running", return_value=[]), \
             mock.patch("agy_cli_manager.credential_store.read_linux_live_credential", side_effect=[original, captured]), \
             mock.patch("agy_cli_manager.credential_store.clear_linux_live_credential") as clear, \
             mock.patch("agy_cli_manager.credential_store.restore_linux_live_credential") as restore:
            with m._isolated_linux_login_credential({}, login_profile):
                pass

        self.assertEqual((login_profile / m.MANAGED_PROFILE_FILES[0]).read_bytes(), captured)
        clear.assert_called_once_with()
        restore.assert_called_once_with(original)

    def test_failed_keyring_login_restores_original_credential(self) -> None:
        original = json_token("original").encode()
        login_profile = self.base / "failed-login" / ".gemini"
        login_profile.mkdir(parents=True)
        with mock.patch.object(m, "_effective_credential_backend", return_value="secret-service"), \
             mock.patch.object(m, "_agy_processes_running", return_value=[]), \
             mock.patch("agy_cli_manager.credential_store.read_linux_live_credential", return_value=original), \
             mock.patch("agy_cli_manager.credential_store.clear_linux_live_credential"), \
             mock.patch("agy_cli_manager.credential_store.restore_linux_live_credential") as restore:
            with self.assertRaises(KeyboardInterrupt):
                with m._isolated_linux_login_credential({}, login_profile):
                    raise KeyboardInterrupt
        restore.assert_called_once_with(original)
        self.assertFalse((login_profile / m.MANAGED_PROFILE_FILES[0]).exists())

    def test_initial_keyring_activation_failure_does_not_publish_account(self) -> None:
        source = self.base / "source-initial"
        self.token(source).parent.mkdir(parents=True)
        self.token(source).write_text(json_token("initial"), encoding="utf-8")
        with mock.patch.object(m, "_effective_credential_backend", return_value="secret-service"), \
             mock.patch("agy_cli_manager.credential_store.read_linux_live_credential", return_value=None), \
             mock.patch("agy_cli_manager.credential_store.write_linux_live_credential", side_effect=ValueError("simulated store failure")), \
             mock.patch("agy_cli_manager.credential_store.restore_linux_live_credential"), \
             mock.patch.object(m, "_agy_processes_running", return_value=[]):
            with self.assertRaisesRegex(ValueError, "simulated store failure"):
                m.add_account(self.paths, "initial", source)

        self.assertNotIn("initial", m.load_state(self.paths)["accounts"])
        self.assertFalse(m.account_dir(self.paths, "initial").exists())
