"""Exercise the manager's follow-up editor without a terminal or AGY."""
from contextlib import ExitStack
import curses
import unittest
from unittest.mock import Mock, patch

from agy_cli_manager.relay import follow_up_dialog as dialog


class FollowUpDialogTests(unittest.TestCase):
    def setUp(self):
        self.screen = Mock()
        self.screen.getmaxyx.return_value = (24, 90)
        self.screen.getch.return_value = -1
        self.deliver = Mock(return_value="sent")
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.wrapper = stack.enter_context(patch.object(
            curses, "wrapper", side_effect=lambda fn, *args: fn(self.screen, *args)))
        stack.enter_context(patch.object(curses, "curs_set"))
        stack.enter_context(patch.object(curses, "set_escdelay", create=True))
        self.sleep = stack.enter_context(patch.object(dialog.time, "sleep"))

    def edit(self, initial, *keys):
        self.screen.get_wch.side_effect = keys
        dialog.compose(initial, lambda: True, self.deliver)
        return "\n".join(call.args[2] for call in self.screen.addstr.call_args_list)

    def test_initial_input_edits_and_enter_deliver_exactly_once(self):
        display = self.edit("ask  fr", curses.KEY_LEFT, "o", curses.KEY_END, "!", curses.KEY_BACKSPACE,
                            curses.KEY_HOME, curses.KEY_DC, "A", curses.KEY_ENTER)
        self.deliver.assert_called_once_with("Ask  for")
        for label in ("Send now", "Enter sends", "Esc cancels", "> ask  fr", "> Ask  for", "Sent to AGY."):
            self.assertIn(label, display)
        self.sleep.assert_called_once()
        self.assertLess(self.sleep.call_args.args[0], 1)

    def test_wide_text_and_horizontal_scrolling_keep_the_cursor_on_screen(self):
        self.screen.getmaxyx.return_value = (6, 33)
        display = self.edit("界" * 100, "A", curses.KEY_LEFT, "\x7f", "é", "\r")
        self.deliver.assert_called_once_with("界" * 99 + "éA")
        self.assertIn("界éA", display)
        for call in self.screen.move.call_args_list:
            y, x = call.args
            self.assertIn(y, range(6))
            self.assertIn(x, range(32))
        self.assertEqual(dialog._viewport("e\u0301界", 3, 10), ("e\u0301界", 3))

    def test_resize_does_not_send_unseen_input(self):
        self.screen.getmaxyx.side_effect = [(4, 24), (8, 50)]
        display = self.edit("Wait", "\n", "\x1b")
        self.assertIn("Resize", display)
        self.deliver.assert_not_called()

    def test_cancel_control_input_or_terminal_failure_never_send(self):
        for key in ("\x1b", "\x03", "\x04", curses.KEY_EXIT, "\t", "\u202e", "\nsecond line",
                    KeyboardInterrupt(), EOFError(), OSError()):
            with self.subTest(key=key):
                self.edit("draft", key, "\n")
                self.deliver.assert_not_called()
        self.screen.getch.return_value = ord("p")
        self.assertIn("Extra input", self.edit("draft", "\n"))
        self.deliver.assert_not_called()

    def test_invalid_initial_text_and_inactive_request_do_not_open_terminal(self):
        for value in (None, "a\nb", "a\rb", "a\x1b[200~", "a\u202e", "é" * 1025):
            with self.subTest(value=value):
                self.edit(value, "\n")
        dialog.compose("stale", lambda: False, self.deliver)
        self.wrapper.assert_not_called()
        self.deliver.assert_not_called()

    def test_utf8_limit_never_sends_truncated_text(self):
        self.assertIn("Too long", self.edit("é" * 1024, "!", "\n"))
        self.deliver.assert_not_called()
        self.edit("é" * 1023, "é", "\n")
        self.deliver.assert_called_once_with("é" * 1024)

    def test_empty_and_slash_commands_stay_in_the_editor(self):
        self.assertIn("Enter a follow-up", self.edit("  ", "\n", "\x1b"))
        for command in ("  /relay switch", "/my-custom-command", " !command", "@file"):
            self.assertIn("Use AGY for /, ! or @.", self.edit(command, "\n", "\x1b"))
        self.deliver.assert_not_called()

    def test_task_ending_during_input_or_before_delivery_discards_text(self):
        for key in ("\n", curses.error()):
            with self.subTest(key=key):
                active = Mock(return_value=True)

                def read():
                    active.return_value = False
                    if isinstance(key, Exception):
                        raise key
                    return key

                self.screen.get_wch.side_effect = read
                dialog.compose("Wait", active, self.deliver)
                self.deliver.assert_not_called()
                self.assertTrue(any("Nothing sent" in call.args[2] for call in self.screen.addstr.call_args_list))

    def test_closed_or_uncertain_delivery_shows_status_without_retrying(self):
        for result, notice in (("closed", "Nothing sent"), ("unknown", "Delivery unclear")):
            with self.subTest(result=result):
                self.screen.reset_mock()
                self.deliver.reset_mock()
                self.deliver.return_value = result
                display = self.edit("Check again", "\n")
                self.assertIn(notice, display)
                self.assertNotIn("Sent to AGY", display)
                self.deliver.assert_called_once_with("Check again")
