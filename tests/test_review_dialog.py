"""Local host approval UI checks using an in-memory screen."""
from contextlib import ExitStack
import curses
import unittest
from unittest.mock import Mock, patch

from agy_cli_manager.relay import review_dialog


OPERATION = '{"tool":"read_file","arguments":{"Path":"one   two.txt"}}'


class ReviewDialogTests(unittest.TestCase):
    def setUp(self):
        self.screen = Mock()
        self.screen.getmaxyx.return_value = (24, 90)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.wrapper = stack.enter_context(patch.object(
            curses, "wrapper", side_effect=lambda fn, *args: fn(self.screen, *args)))
        stack.enter_context(patch.object(curses, "curs_set"))
        stack.enter_context(patch.object(curses, "mousemask", return_value=(1, 0), create=True))
        self.flush = stack.enter_context(patch.object(curses, "flushinp"))

    def test_host_shows_the_exact_request_before_accepting_fresh_input(self):
        order = []
        self.screen.refresh.side_effect = lambda: order.append("draw")
        self.flush.side_effect = lambda: order.append("flush")
        keys = iter((9, 10))

        def read():
            order.append("read")
            return next(keys)

        self.screen.getch.side_effect = read
        self.assertTrue(review_dialog.choose(OPERATION, lambda: True))
        self.assertEqual(order, ["draw", "flush", "read", "draw", "read"])
        self.screen.timeout.assert_called_once_with(100)
        displayed = "\n".join(call.args[2] for call in self.screen.addstr.call_args_list)
        for text in (OPERATION, "single backend request", "Tab", "Enter", "Esc", "[ Allow once ]", "[ Cancel ]"):
            self.assertIn(text, displayed)

    def test_default_escape_interrupt_and_eof_cancel(self):
        for keys in ([10], [9, 27], [9, 3], [9, 4], [KeyboardInterrupt()], [EOFError()], [curses.error()]):
            with self.subTest(keys=keys):
                self.screen.getch.side_effect = keys
                self.assertFalse(review_dialog.choose(OPERATION, lambda: True))

    def test_mouse_click_must_hit_the_allow_button(self):
        def allow():
            for call in self.screen.addstr.call_args_list:
                y, x, text, _ = call.args
                if text == "[ Allow once ]":
                    return x + 1, y
            self.fail("Missing Allow once button")

        with patch.object(review_dialog.dashboard_dialog, "click", side_effect=allow):
            self.screen.getch.side_effect = [curses.KEY_MOUSE]
            self.assertTrue(review_dialog.choose(OPERATION, lambda: True))

    def test_inactive_request_or_invalid_operation_never_opens_the_terminal(self):
        self.assertFalse(review_dialog.choose(OPERATION, lambda: False))
        for invalid in (None, "", "a" * 3501, "one\ntwo", "\x1b[2J", "hidden\u202e"):
            with self.subTest(invalid=invalid):
                self.assertFalse(review_dialog.choose(invalid, lambda: True))
        self.wrapper.assert_not_called()

    def test_stale_request_cancels_during_poll_or_when_enter_is_pressed(self):
        for last_key in (-1, 10):
            with self.subTest(last_key=last_key):
                live = True
                keys = iter((9, last_key))

                def read():
                    nonlocal live
                    key = next(keys)
                    if key == last_key:
                        live = False
                    return key

                self.screen.getch.side_effect = read
                self.assertFalse(review_dialog.choose(OPERATION, lambda: live))

    def test_incomplete_render_cannot_grant_permission(self):
        def draw(y, x, text, style):
            if OPERATION in text:
                raise curses.error()

        self.screen.addstr.side_effect = draw
        self.screen.getch.side_effect = [9, 10]
        self.assertFalse(review_dialog.choose(OPERATION, lambda: True))
        self.screen.getch.assert_not_called()

    def test_long_request_requires_reading_the_last_page(self):
        self.screen.getmaxyx.return_value = (8, 42)
        self.screen.getch.side_effect = [9, 10, 10]
        self.assertFalse(review_dialog.choose("x" * 500, lambda: True))
        text = "\n".join(call.args[2] for call in self.screen.addstr.call_args_list)
        self.assertIn("Read more", text)
        self.assertNotIn("[ Allow once ]", text)
