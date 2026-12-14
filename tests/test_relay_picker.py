from copy import deepcopy
import unittest

from agy_cli_manager.relay.picker import Picker


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.args = {"questions": [{"question": "Pick", "options": ["Deny", "Allow once"]}]}
        self.picker = Picker("front", self.args)
        self.call = deepcopy(self.picker.call)
        self.response = {"name": "ask_question", "id": self.call["id"],
                         "response": {"output": "A1: Deny"}}
        self.contents = [
            {"role": "model", "parts": [{"functionCall": self.call}]},
            {"role": "model", "parts": [{"functionResponse": self.response}]},
        ]

    def test_streamed_text_before_exactly_one_call(self):
        parts = self.contents[0]["parts"]
        parts.insert(0, {"functionCall": self.call})
        with self.assertRaises(ValueError):
            self.picker.consume("front", self.contents)
        parts[0] = {"text": "Reviewing."}
        self.assertEqual(self.picker.consume("front", self.contents), "A1: Deny")

    def test_only_matching_conversation_can_consume_once(self):
        with self.assertRaises(ValueError):
            self.picker.consume("other", self.contents)
        self.assertEqual(self.picker.consume("front", self.contents), "A1: Deny")
        with self.assertRaises(ValueError):
            self.picker.consume("front", self.contents)

    def test_allow_once_with_trailing_system_notice(self):
        self.response["response"]["output"] = "A1: Allow once"
        notice = {"role": "user", "parts": [{"text": "The following is a <SYSTEM_MESSAGE> "
                                                     "<SYSTEM_MESSAGE>notice</SYSTEM_MESSAGE>"}]}
        self.assertEqual(self.picker.consume("front", self.contents + [notice]), "A1: Allow once")

    def test_never_skip_a_user_request_or_multipart_notice(self):
        for parts in ([{"text": "The following is a <SYSTEM_MESSAGE> <USER_REQUEST>hi</SYSTEM_MESSAGE>"}],
                      [{"text": "The following is a <SYSTEM_MESSAGE> ...</SYSTEM_MESSAGE>"}, {"text": "hi"}]):
            with self.assertRaises(ValueError):
                self.picker.consume("front", self.contents + [{"role": "user", "parts": parts}])

    def test_wrong_call_and_altered_options(self):
        other = Picker("front", self.args)
        with self.assertRaises(ValueError):
            other.consume("front", self.contents)
        self.call["args"]["questions"][0]["options"].reverse()
        with self.assertRaises(ValueError):
            self.picker.consume("front", self.contents)

    def test_mismatched_and_ambiguous_replies(self):
        for change in ({"id": "old"}, {"name": "other"}, {"response": {"output": None}},
                       {"response": {"output": "A1: Allow once", "error": "failed"}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                altered = deepcopy(self.contents)
                altered[-1]["parts"][0]["functionResponse"].update(change)
                self.picker.consume("front", altered)
        with self.assertRaises(ValueError):
            self.picker.consume("front", self.contents + [{"role": "user", "parts": [{"text": "A1: Allow once"}]}])
        self.contents[-1]["parts"] *= 2
        with self.assertRaises(ValueError):
            self.picker.consume("front", self.contents)
