"""Account rows and paged overview must fit within terminal height."""
import unittest
from datetime import datetime, timezone
from unittest import mock

from agy_cli_manager import cli
from agy_cli_manager.cli import _overview_layout, _draw_labeled_value_cell, _summarize_problem_counts, _overview_quotas


class OverviewLayoutTests(unittest.TestCase):
    def test_sub_percent_quota_stays_distinct_from_a_reported_zero(self):
        windows = {"short": {"value": 0.01}, "weekly": {"value": 0}}
        self.assertEqual(cli._format_usage({"usage_windows": windows}), "<1%/0%")
        self.assertEqual(cli._format_usage_value({"value": 0.99}), "<1%")
        self.assertEqual(cli._format_usage_value({"value": 1}), "1%")

    def test_single_pool_keeps_plain_values_and_matching_resets(self):
        screen = mock.Mock()
        screen.getmaxyx.return_value = (24, 120)
        now = datetime(2026, 12, 13, tzinfo=timezone.utc)
        meta = {"quota_pools": {"Claude and GPT models": [
            {"window": "weekly", "remaining_percent": 90, "reset_at": "2026-12-14T00:00:00+00:00"}]}}
        layout = cli._account_table_layout(120, ["Claude and GPT models"])
        with mock.patch.object(cli, "_color_attr", return_value=0), mock.patch.object(cli, "_pool_color") as color:
            cli._draw_account_table_header(screen, 0, layout)
            cli._draw_account_row(screen, 1, meta, "a", False, layout, None, now, {})
            color.assert_not_called()
        text = "".join(call.args[2] for call in screen.addstr.call_args_list)
        self.assertIn("Claude/GPT", text)
        self.assertIn("-/90%", text)
        self.assertIn("-/24h", text)
        self.assertNotIn("[", text)

    def test_multiple_pool_colors_match_headers_and_brackets(self):
        now = datetime(2026, 12, 13, tzinfo=timezone.utc)
        meta = {"quota_pools_refreshed_at": now.isoformat(), "quota_pools": {
            pool: [{"window": key, "remaining_percent": value, "reset_at": "2026-12-14T00:00:00+00:00"}
                   for key, value in zip(("5h", "weekly"), values)]
            for pool, values in (("Gemini Models", (69, 90)), ("Claude and GPT models", (100, 100)))}}
        for match in ("any", "all"):
            policy = {"configured": True, "match": match, "pools": sorted(meta["quota_pools"]),
                      "max_age_seconds": 1800, "threshold_percent": 70}
            pools = cli._table_pools({"quota_policy": policy})
            layout = cli._account_table_layout(80, pools)
            screen = mock.Mock()
            screen.getmaxyx.return_value = (24, 80)
            with mock.patch.object(cli, "_color_attr", side_effect=lambda pair, extra=0: pair | extra):
                cli._draw_account_table_header(screen, 0, layout)
                cli._draw_account_row(screen, 1, meta, "a", True, layout, None, now, policy)
                colors = [cli._pool_color(i) for i in range(2)]
            cells = [call.args for call in screen.addstr.call_args_list]
            self.assertNotEqual(*colors)
            self.assertEqual([attr for _, _, text, attr in cells if text == "["], colors)
            self.assertEqual([attr for _, _, text, attr in cells if text.strip() in ("Gemini", "Claude/GPT")],
                             [c | cli.curses.A_UNDERLINE for c in colors])
            self.assertIn("[69%/90%][100%/100%]", "".join(t for y, _, t, _ in cells if y).replace(" ", ""))
            self.assertTrue(any(t == "69%" and attr == cli.COLOR_BAD | cli.curses.A_BOLD for _, _, t, attr in cells))

    def test_quota_rows_are_stable_for_disabled_and_uncached_profiles(self):
        now = datetime(2026, 12, 13, tzinfo=timezone.utc)
        active = {"status": "active", "quota_pools_refreshed_at": now.isoformat(),
                  "quota_pools": {"Gemini Models": [{"window": "weekly", "remaining_percent": 91}]}}
        disabled = {"status": "disabled", "quota_pools": {
            "Gemini Models": [{"label": "Weekly Limit Remaining", "remaining_percent": 63}],
            "Gemini 4 Argon": [{"label": "Weekly Limit Remaining", "remaining_percent": 100}]}}
        legacy = {"status": "disabled", "usage_windows": {"short": {"value": 42}}}
        for meta in (active, disabled, legacy, {}):
            rows = _overview_quotas(meta, now, 1800)
            self.assertEqual([name for name, _ in rows], ["Gemini Models", "Claude and GPT models"])
        self.assertEqual(_overview_quotas(disabled, now, 1800)[0][1], "5h - | wk 63% (stale)")
        self.assertEqual(_overview_quotas(legacy, now, 1800)[0][1], "5h 42% | wk - (stale)")
        self.assertEqual(_overview_quotas({}, now, 1800)[0][1], "5h - | wk - (no data)")

    def test_global_summary_counts_all_accounts(self):
        accounts = {str(i): {"problem_status": "ok" if i < 2 else "disabled"} for i in range(5)}
        summary, counts = _summarize_problem_counts(accounts)
        self.assertEqual(summary, "All accounts: 2 OK, 3 disabled")
        self.assertEqual(counts, {"disabled": 3})

    def test_split_only_when_details_overflow_overview_budget(self):
        for height, width, columns, pages in ((46, 208, 1, 1), (40, 208, 2, 1),
                                              (30, 208, 3, 1), (30, 80, 1, 3)):
            with self.subTest(height=height, width=width):
                layout = _overview_layout(height, width, 7, 13, account_count=5)
                self.assertEqual(layout['columns'], columns)
                self.assertEqual(layout['pages'], pages)
                self.assertGreaterEqual(layout['list_rows'], 5)
                self.assertLessEqual(layout['rows'], (height - 7 - 6) * 2 // 5)

    def test_small_account_count_does_not_expand_overview(self):
        for accounts in (1, 5, 40):
            layout = _overview_layout(30, 120, 7, 12, account_count=accounts)
            self.assertEqual((layout["list_rows"], layout["rows"]), (11, 6))
            self.assertEqual(layout["pages"], 1)

    def test_right_cell_does_not_erase_left_quota(self):
        screen = mock.Mock()
        screen.getmaxyx.return_value = (24, 120)
        row = list(" " * 120)

        def paint(y, x, text, attr):
            row[x:x + len(text)] = text

        screen.addstr.side_effect = paint
        with mock.patch("agy_cli_manager.cli._severity_attr", return_value=0):
            _draw_labeled_value_cell(screen, 12, 0, 58, "Gemini Models", "5h 99% | wk 1%")
            _draw_labeled_value_cell(screen, 12, 61, 58, "Failures", "0")
        self.assertTrue("".join(row).startswith("Gemini Models: 5h 99% | wk 1%"))
        self.assertTrue("".join(row[61:]).startswith("Failures: 0"))

    def test_wide_short_terminal_still_uses_two_columns(self):
        layout = _overview_layout(24, 120, 7, 14)
        self.assertEqual(layout['columns'], 2)
        self.assertGreaterEqual(layout['list_rows'], 3)
        self.assertLessEqual(layout['rows'], layout['list_rows'])

    def test_many_pools_never_grow_overview_into_list_or_footer(self):
        for height, width, header in ((24, 80, 9), (24, 120, 7), (40, 160, 6), (18, 80, 8)):
            for count in (4, 14, 100):
                with self.subTest(height=height, width=width, count=count):
                    layout = _overview_layout(height, width, header, count)
                    self.assertGreaterEqual(layout['list_rows'], 1)
                    list_last = header + 2 + layout['list_rows'] - 1
                    self.assertLess(list_last, layout['top'] - 1)
                    self.assertLess(layout['top'] + layout['rows'], height - 2)
                    self.assertLessEqual(layout['rows'], layout['list_rows'])

    def test_pagination_reaches_every_detail_and_clamps_after_resize(self):
        count = 37
        initial = _overview_layout(24, 120, 7, count)
        seen = []
        for page in range(initial['pages']):
            layout = _overview_layout(24, 120, 7, count, page)
            seen.extend(range(layout['start'], min(count, layout['start'] + layout['capacity'])))
        self.assertEqual(seen, list(range(count)))
        layout = _overview_layout(40, 160, 5, 3, 99)
        self.assertEqual(layout['page'], 0)

    def test_tiny_terminal_does_not_allocate_negative_space(self):
        layout = _overview_layout(10, 40, 8, 20)
        self.assertEqual(layout['capacity'], 0)
        self.assertEqual(layout['list_rows'], 0)


if __name__ == '__main__':
    unittest.main()
