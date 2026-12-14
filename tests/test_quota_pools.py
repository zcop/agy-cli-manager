"""Dynamic pool discovery is separate from the fixed family routing model."""
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agy_cli_manager import manager as m
from agy_cli_manager import cli
from agy_cli_manager.cli import _quota_pool_lines


USAGE = """Gemini Models\tWeekly Limit Remaining\t99%\t2026-11-27T06:14:42Z
Gemini Models\tFive Hour Limit Remaining\t99%\t2026-11-20T11:14:42Z
Claude and GPT models\tWeekly Limit Remaining\t100%\t2026-11-27T06:29:08Z
Claude and GPT models\tFive Hour Limit Remaining\t100%\t2026-11-20T11:29:08Z
Gemini 4 Argon\tGemini 4 Argon Weekly Limit\t100%\t2026-11-27T06:29:08Z
"""


class QuotaPoolTests(unittest.TestCase):
    def test_dashboard_drains_due_accounts_and_paints_weekly_values(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            paths = m.build_paths(base / "manager")
            with mock.patch.object(m, "default_live_dir", return_value=base / "live/.gemini"):
                m.ensure_layout(paths)
                for name in ("a", "b"):
                    token = base / name / ".gemini/antigravity-cli/antigravity-oauth-token"
                    token.parent.mkdir(parents=True)
                    token.write_text(json.dumps({"token": {"access_token": "synthetic"}, "email": "user@example.com"}))
                    m.add_account(paths, name, base / name)
            screen = mock.Mock()
            screen.getmaxyx.return_value = (24, 120)
            screen.getch.side_effect = [-1, -1, ord("q")]
            calls = []

            def worker(paths, name, queue):
                calls.append(name)
                result = m.refresh_account_usage(paths, name, agy_binary="/fake/agy")
                queue.put({"account": name, "ok": True, **vars(result)})

            with mock.patch.object(cli, "_start_usage_refresh_worker", side_effect=worker), \
                 mock.patch.object(cli, "_init_dashboard_colors"), mock.patch.object(cli.curses, "curs_set"), \
                 mock.patch.object(cli, "_color_attr", return_value=0), \
                 mock.patch.object(m.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=USAGE)), \
                 mock.patch.object(cli, "poll_quota_logs", return_value=mock.Mock(events=[], rotated=False)):
                self.assertEqual(cli._dashboard(screen, paths), 0)
            self.assertEqual(calls, ["a", "b"])
            painted = "\n".join(call.args[2] for call in screen.addstr.call_args_list)
            self.assertIn("99%/99%", painted)
            self.assertIn("wk 99%", painted)
            global_rows = {call.args[0] for call in screen.addstr.call_args_list
                           if "All accounts:" in call.args[2]}
            self.assertEqual(global_rows, {22})
            self.assertNotIn("Issues", painted)

    def test_incomplete_legacy_cache_refreshes_once_before_timer(self):
        now = datetime(2026, 12, 13, 8, 54, tzinfo=timezone.utc)
        legacy = {"last_live_check_at": "2026-12-13T08:47:29+00:00",
                  "next_live_check_at": "2026-12-13T09:17:29+00:00",
                  "refresh_policy_seconds": 1800,
                  "usage_windows": {"short": {"value": 90}, "weekly": {"value": None}}}
        accounts = {"standby": dict(legacy), "active": dict(legacy)}
        snapshot = {"active": "active", "accounts": accounts}
        self.assertEqual(cli._pick_auto_refresh_target(snapshot, now)[0], "active")
        self.assertEqual(cli._format_next_refresh(legacy, now), "due")
        self.assertEqual(cli._pick_auto_refresh_target(snapshot, now, {"active": now.timestamp()+60})[0], "standby")
        accounts["active"]["usage_source"] = "agy"
        self.assertEqual(cli._pick_auto_refresh_target(snapshot, now)[0], "standby")
        accounts["standby"]["usage_source"] = "cloud_code"
        self.assertIsNone(cli._pick_auto_refresh_target(snapshot, now)[0])
        for change in ({"last_live_check_error": "timeout"}, {"enabled": False},
                       {"status": "cooldown"}, {"usage_windows": {"weekly": {"value": 0}}}):
            self.assertFalse(m._account_due_for_refresh({**legacy, **change}, now))

    def test_main_refresh_projects_native_windows_into_table_and_policy(self):
        now = datetime(2026, 12, 13, 8, 49, tzinfo=timezone.utc)
        groups = [
            {"name": "Gemini Models", "buckets": [
                {"name": "Week", "window": "weekly", "remaining_fraction": 0.0114, "reset_time": "2026-12-17T05:52:51Z"},
                {"name": "Short", "window": "5h", "remaining_fraction": 0.9899, "reset_time": "2026-12-13T13:47:50Z"}]},
            {"name": "Claude and GPT models", "buckets": [
                {"window": "weekly", "remaining_fraction": 1}, {"window": "5h", "remaining_fraction": 1}]},
            {"name": "Gemini 4 Argon", "buckets": [{"window": "weekly", "remaining_fraction": 0.5}]},
        ]
        output = json.dumps({"command": {"data": {"groups": groups}}})
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            paths = m.build_paths(base / "manager")
            token = base / "a/.gemini/antigravity-cli/antigravity-oauth-token"
            token.parent.mkdir(parents=True)
            token.write_text(json.dumps({"token": {"access_token": "synthetic"}, "email": "user@example.com"}))
            with mock.patch.object(m, "default_live_dir", return_value=base / "live/.gemini"):
                m.ensure_layout(paths)
                m.add_account(paths, "a", base / "a")
            with mock.patch.object(m, "utc_now", return_value=now), \
                 mock.patch.object(m, "_cloudcode_request", side_effect=AssertionError), \
                 mock.patch.object(m, "ensure_active_account") as ensure, \
                 mock.patch.object(m.subprocess, "run", side_effect=[
                     mock.Mock(returncode=0, stdout="1.5.30"), mock.Mock(returncode=0, stdout=output)]) as run:
                result = m.refresh_account_usage(paths, "a", agy_binary="/fake/agy")
                ensure.assert_called_once_with(paths)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args.args[0], ["/fake/agy", "usage", "--json"])
            meta = m.get_status_snapshot(paths)["accounts"]["a"]
            self.assertEqual(cli._format_usage(meta), "99%/1%")
            self.assertEqual(cli._format_countdown(meta, now), "4h/93h")
            self.assertEqual(meta["last_live_check_at"], meta["quota_pools_refreshed_at"])
            self.assertEqual(result.usage_families["other"]["weekly"]["value"], 100)
            self.assertEqual(result.bucket_count, 5)
            self.assertTrue(m.evaluate_quota_policy(meta, {"pools": ["Gemini Models"]}, now)["triggered"])
            self.assertTrue(m._is_family_quota_exhausted(meta, now, family="gemini"))

    def test_cloud_fallback_does_not_label_multi_day_reset_as_short(self):
        now = datetime(2026, 12, 13, 8, 49, tzinfo=timezone.utc)
        bucket = {"modelId": "gemini-test", "remainingFraction": 0.01, "resetTime": "2026-12-17T05:52:51Z"}
        families, _ = m._parse_quota_families_from_model_buckets(
            {"buckets": [bucket, {**bucket, "window": "weekly"}]}, now)
        self.assertIsNone(families["gemini"]["short"]["value"])
        self.assertEqual(families["gemini"]["weekly"]["value"], 1)

    def test_missing_resets_are_visible_but_not_failover_evidence(self):
        pool = "Claude and GPT models"
        buckets = [{"name": "Weekly", "remaining_fraction": 1},
                   {"name": "Five Hour", "remaining_fraction": 0},
                   {"name": "Missing fraction"}, {"name": "Bad", "remaining_fraction": True}]
        structured = json.dumps({"command": {"data": {"groups": [{"name": pool, "buckets": buckets}]}}})
        legacy = f"{pool}\tWeekly\t100%\t\n{pool}\tFive Hour\t0%\t\n"
        pools = m._parse_usage_pools(structured)
        self.assertEqual(pools, m._parse_usage_pools(legacy))
        self.assertEqual([row["remaining_percent"] for row in pools[pool]], [100, 0])
        now = datetime.now(timezone.utc)
        lines = _quota_pool_lines({"pools": pools}, now)
        self.assertEqual(lines.count("    Reset unknown"), 2)
        result = m.evaluate_quota_policy({"quota_pools": pools, "quota_pools_refreshed_at": now.isoformat()},
                                         {"pools": [pool]}, now)
        self.assertEqual(result["pools"][pool], "unknown")
        self.assertFalse(result["triggered"])
        self.assertFalse(result["replacement_usable"])

    def test_utc_suffix_is_normalized_before_python_iso_parser(self):
        # Simulate Python 3.10 even when tests run on newer interpreters.
        native_datetime = m.datetime

        def python310_fromisoformat(value):
            if value.endswith("Z"):
                raise ValueError("UTC Z suffix unsupported")
            return native_datetime.fromisoformat(value)

        with mock.patch.object(m, "datetime", wraps=native_datetime) as datetime_mock:
            datetime_mock.fromisoformat.side_effect = python310_fromisoformat
            self.assertEqual(m.parse_timestamp("2026-11-27T06:29:08Z"),
                             native_datetime(2026, 11, 27, 6, 29, 8, tzinfo=timezone.utc))
            self.assertEqual(m.parse_timestamp("2026-11-27T08:29:08+02:00").utcoffset().total_seconds(), 7200)
            self.assertIsNone(m.parse_timestamp("invalid"))
            datetime_mock.fromisoformat.assert_any_call("2026-11-27T06:29:08+00:00")

    def test_opening_and_scrolling_pool_view_does_not_query_agy(self):
        screen = mock.Mock()
        screen.getmaxyx.return_value = (24, 80)
        screen.getch.side_effect = [cli.curses.KEY_DOWN, cli.curses.KEY_NPAGE, 27]
        payload = {"account": "a", "pools": m._parse_usage_pools(USAGE),
                   "refreshed_at": "2026-11-20T06:30:00Z", "source": "agy /usage"}
        with mock.patch.object(cli, "get_account_quota_pools", return_value=payload), \
             mock.patch.object(cli, "refresh_account_quota_pools") as refresh, \
             mock.patch.object(cli, "_color_attr", return_value=0):
            cli._quota_pools_dashboard(screen, None, "a")
        refresh.assert_not_called()
        painted = "\n".join(call.args[2] for call in screen.addstr.call_args_list)
        self.assertIn("Gemini 4 Argon", painted)
        self.assertIn("Quota Pools", painted)

    def test_discovers_three_pools_and_five_limits_without_merging_argon(self):
        pools = m._parse_usage_pools(USAGE)
        self.assertEqual(len(pools), 3)
        self.assertEqual(sum(map(len, pools.values())), 5)
        self.assertEqual(len(pools["Gemini 4 Argon"]), 1)
        self.assertEqual(pools["Gemini Models"][0]["remaining_percent"], 99)
        self.assertEqual(pools["Gemini 4 Argon"][0]["reset_at"], "2026-11-27T06:29:08+00:00")

    def test_future_pools_survive_and_invalid_rows_are_ignored(self):
        output = USAGE + "Future Pool\tDaily limit\t42.5%\t2026-11-21T00:00:00Z\n"
        output += "bad\tbad\t101%\t2026-11-21T00:00:00Z\n"
        output += "bad\tbad\t0%\tinvalid\n"
        pools = m._parse_usage_pools(output)
        self.assertIn("Future Pool", pools)
        self.assertNotIn("bad", pools)
        with self.assertRaises(ValueError):
            m._parse_usage_pools("Login required")

    def test_pool_screen_displays_week_only_pool_and_expired_cache(self):
        lines = _quota_pool_lines({"pools": m._parse_usage_pools(USAGE)},
                                  datetime(2026, 11, 21, tzinfo=timezone.utc))
        text = "\n".join(lines)
        self.assertIn("Gemini 4 Argon", text)
        self.assertEqual(text.count("% remaining"), 5)
        self.assertIn("due; refresh needed", text)

    def test_refresh_is_per_account_and_failure_preserves_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            paths = m.build_paths(base / "manager")
            with mock.patch.object(m, "default_live_dir", return_value=base / "live/.gemini"):
                m.ensure_layout(paths)
            for name in ("a", "b"):
                source = base / name
                token = source / ".gemini/antigravity-cli/antigravity-oauth-token"
                token.parent.mkdir(parents=True)
                token.write_text(json.dumps({"token": {"access_token": name}, "email": name + "@example.com"}))
                m.add_account(paths, name, source)
            live_token = base / "live/.gemini/antigravity-cli/antigravity-oauth-token"
            original_live = live_token.read_bytes()
            with mock.patch.object(m, "resolve_agy_binary", return_value="/fake/agy"), \
                 mock.patch.object(m.sys, "platform", "linux"), \
                 mock.patch.object(m.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=USAGE)) as run:
                payload = m.refresh_account_quota_pools(paths, "b")
            kwargs = run.call_args.kwargs
            self.assertEqual(run.call_args.args[0], ["/fake/agy", "-p", "/usage"])
            with mock.patch.object(m, "resolve_agy_binary", return_value="/fake/agy"), \
                 mock.patch.object(m.subprocess, "run", side_effect=[
                     mock.Mock(returncode=0, stdout="1.5.30\n"), mock.Mock(returncode=1)]) as run:
                with self.assertRaises(ValueError):
                    m.refresh_account_quota_pools(paths, "b")
                self.assertEqual(run.call_args.args[0], ["/fake/agy", "usage", "--json"])
                self.assertEqual(run.call_count, 2)
            self.assertEqual(kwargs["env"]["HOME"], str(m.account_dir(paths, "b")))
            self.assertEqual(kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"],
                             "unix:path=/tmp/agy-cli-manager-isolated-no-keyring")
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(len(payload["pools"]), 3)
            self.assertEqual(cli._format_usage(m.load_state(paths)["accounts"]["b"]), "99%/99%")
            self.assertEqual(m.load_state(paths)["active"], "a")
            self.assertEqual(live_token.read_bytes(), original_live)
            with mock.patch.object(m.subprocess, "run") as run:
                self.assertEqual(m.get_account_quota_pools(paths, "b"), payload)
                run.assert_not_called()
            for outcome in (mock.Mock(returncode=1), mock.Mock(returncode=0, stdout="bad output"),
                            subprocess.TimeoutExpired("agy", 30)):
                patch = (mock.patch.object(m.subprocess, "run", side_effect=outcome)
                         if isinstance(outcome, Exception)
                         else mock.patch.object(m.subprocess, "run", return_value=outcome))
                with mock.patch.object(m, "resolve_agy_binary", return_value="/fake/agy"), patch:
                    with self.assertRaises(ValueError):
                        m.refresh_account_quota_pools(paths, "b")
                self.assertEqual(m.get_account_quota_pools(paths, "b"), payload)


if __name__ == "__main__":
    unittest.main()
