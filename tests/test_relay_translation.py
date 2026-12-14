import base64
import json
import unittest

from agy_cli_manager.relay.translator import encode_reply, extract_prompt, extract_turn, image_blocks


SID = "12345678-1111-2222-3333-444444444444"


def user(text):
    return {"role": "user", "parts": [{"text": text}]}


def request(*items):
    return {
        "systemInstruction": {"parts": [{"text": f"Conversation ID: {SID}\n"}]},
        "contents": list(items),
    }


class RelayTests(unittest.TestCase):
    def test_resume_skips_old_turn_and_restart_notice(self):
        old = user("<USER_REQUEST>\nold\n</USER_REQUEST>")
        current = user("<USER_REQUEST>\nnew\n  line\n</USER_REQUEST>\n<ADDITIONAL_METADATA>")
        notice = user("The following is a <SYSTEM_MESSAGE> ...\n<SYSTEM_MESSAGE>restart</SYSTEM_MESSAGE>")
        body = request(old, {"role": "model"}, current, notice)
        self.assertEqual(extract_turn(body), (SID, "new\n  line"))
        with self.assertRaises(ValueError):
            extract_turn(request(old, {"role": "model"}, notice))

    def test_reject_ambiguous_turns_and_attachments(self):
        msg = user("<USER_REQUEST>\nhi\n</USER_REQUEST>")
        for body in [request(msg, msg), request(user("plain")), request(msg, {"role": "tool"}),
                     request({"role": "user", "parts": msg["parts"] + [{"inlineData": {}}]}),
                     request({"role": "user", "parts": [dict(msg["parts"][0], inlineData={})]}),
                     {"contents": [msg]}, request(user("Conversation ID: " + SID))]:
            with self.subTest(body=body), self.assertRaises(ValueError):
                extract_turn(body)

    def test_only_current_envelope_owns_images(self):
        png = {"mimeType": "image/png", "data": "iVBORw0KGgoAAAAA"}
        jpeg = {"mimeType": "image/jpeg", "data": "/9j/4AAQ"}
        current = user("<USER_REQUEST>\nReview\n</USER_REQUEST>\n<ADDITIONAL_METADATA>local</ADDITIONAL_METADATA>")
        current["parts"].extend([{"inlineData": png}, {"inlineData": jpeg}])
        notice = user("The following is a <SYSTEM_MESSAGE> ...</SYSTEM_MESSAGE>")
        self.assertEqual(extract_prompt(request(current, notice)), (SID, "Review", [png, jpeg]))
        with self.assertRaises(ValueError):
            extract_turn(request(current))
        follow = user("<USER_REQUEST>\nNext\n</USER_REQUEST>")
        self.assertEqual(extract_prompt(request(current, {"role": "model"}, follow)), (SID, "Next", []))
        notice["parts"].append({"inlineData": png})
        with self.assertRaises(ValueError):
            extract_prompt(request(follow, notice))

    def test_reject_untrusted_image_fields_and_oversize(self):
        image = {"mimeType": "image/jpeg", "data": "/9j/4AAQ"}
        large = base64.b64encode(b"\xff\xd8\xff" + bytes(1024 * 1024)).decode()
        for images in ([], [image] * 5, [None], [dict(image, uri="file:///demo")],
                       [dict(image, mimeType="image/png")], [dict(image, mimeType="image/svg+xml")],
                       [dict(image, data="???")], [dict(image, data=large)] * 2):
            with self.assertRaises(ValueError):
                image_blocks(images)

    def test_reply_one_sse_event(self):
        text = "line 1\n\ndata: 👋"
        event = encode_reply(text).decode()
        self.assertEqual(event.count("\n\n"), 1)
        candidate = json.loads(event.removeprefix("data: "))["candidates"][0]
        self.assertEqual(candidate["content"]["parts"][0]["text"], text)
        self.assertEqual(candidate["finishReason"], "STOP")
