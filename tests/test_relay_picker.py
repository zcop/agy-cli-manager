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


class GatewayPickerTests(unittest.TestCase):
    def setUp(self):
        self.args = {"questions": [{"question": "Pick", "options": ["Blue", "Green"]}]}
        self.picker = Picker("front", self.args, gateway=True)
        # AGY 1.5.31 echoes the gateway signature but drops both IDs.
        self.part = deepcopy(self.picker.part)
        self.key = self.part["functionCall"].pop("id")
        self.response = {"name": "ask_question", "response": {"output": "A1: Blue"}}
        self.contents = [
            {"role": "model", "parts": [self.part]},
            {"role": "user", "parts": [{"functionResponse": self.response}]},
        ]

    def test_tagged_pair_with_streamed_text_and_system_notice_is_single_use(self):
        self.assertEqual(set(self.part), {"functionCall", "thoughtSignature"})
        self.assertTrue(self.part["thoughtSignature"])
        self.contents[0]["parts"].insert(0, {"text": "Choosing a color."})
        self.contents.append({"role": "user", "parts": [
            {"text": "The following is a <SYSTEM_MESSAGE> ...</SYSTEM_MESSAGE>"}]})
        self.assertTrue(self.picker.addressed_by(self.contents))
        with self.assertRaises(ValueError):
            self.picker.consume("other", self.contents)
        self.assertEqual(self.picker.consume("front", self.contents), "A1: Blue")
        with self.assertRaises(ValueError):
            self.picker.consume("front", self.contents)

    def test_only_latest_tagged_question_can_claim_the_answer(self):
        other = Picker("front", self.args, gateway=True)
        stale = deepcopy(self.contents)
        stale[0]["parts"][0]["thoughtSignature"] = other.part["thoughtSignature"]
        self.assertTrue(other.addressed_by(stale))
        for history in (stale, self.contents + stale, self.contents[-1:]):
            self.assertFalse(self.picker.addressed_by(history))
            with self.assertRaises(ValueError):
                self.picker.consume("front", history)
        self.assertTrue(self.picker.addressed_by(stale + self.contents))
        self.assertEqual(self.picker.consume("front", stale + self.contents), "A1: Blue")

    def test_gateway_requires_tag_when_ids_are_missing(self):
        del self.part["thoughtSignature"]
        self.assertFalse(self.picker.addressed_by(self.contents))
        with self.assertRaises(ValueError):
            self.picker.consume("front", self.contents)

    def test_both_ids_must_be_present_and_match_or_both_be_absent(self):
        for call, answer in (({"id": self.key}, {}), ({}, {"id": self.key}),
                             ({"id": None}, {"id": None}), ({"id": ""}, {"id": ""}),
                             ({"id": "stale"}, {"id": self.key}), ({"id": self.key}, {"id": "stale"})):
            with self.subTest(call=call, answer=answer), self.assertRaises(ValueError):
                history = deepcopy(self.contents)
                history[0]["parts"][0]["functionCall"].update(call)
                history[1]["parts"][0]["functionResponse"].update(answer)
                self.picker.consume("front", history)
        self.part["functionCall"]["id"] = self.response["id"] = self.key
        self.assertTrue(self.picker.addressed_by(self.contents))
        self.assertEqual(self.picker.consume("front", self.contents), "A1: Blue")

    def test_matching_tag_cannot_replace_exact_question_and_answer_checks(self):
        changed = deepcopy(self.part)
        changed["functionCall"]["args"]["questions"][0]["options"].reverse()
        calls, answers = (item["parts"] for item in self.contents)
        for label, parts, replies in (
                ("changed options", [changed], answers),
                ("extra call", calls * 2, answers),
                ("extra response", calls, answers * 2),
                ("non-text prefix", [{"text": "hi", "unknown": True}, self.part], answers),
                ("extra part field", [dict(self.part, unknown=True)], answers),
                ("extra response field", calls, [{"functionResponse": dict(self.response, unknown=True)}]),
                ("wrong tool", calls, [{"functionResponse": dict(self.response, name="other")}])):
            with self.subTest(label=label):
                history = [{"role": "model", "parts": parts}, {"role": "user", "parts": replies}]
                self.assertFalse(self.picker.addressed_by(history))
                with self.assertRaises(ValueError):
                    self.picker.consume("front", history)

    def test_api_key_picker_requires_ids_even_for_a_tagged_copy(self):
        api = Picker("front", self.args, call_id=self.key)
        self.assertEqual(api.part, {"functionCall": api.call})
        self.assertFalse(api.addressed_by(self.contents))
        with self.assertRaises(ValueError):
            api.consume("front", self.contents)
