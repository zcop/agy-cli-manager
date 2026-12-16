import base64
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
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
    def test_cancelled_tool_is_history_only_before_a_new_prompt(self):
        call = {"name": "read_file", "args": {"Path": "demo"}}
        result = {"name": "read_file", "response": {"output": "Cancelled"}}
        model = {"role": "model", "parts": [{"text": "Checking"},
                                            {"functionCall": call, "thoughtSignature": "demo"}]}
        reply = {"role": "user", "parts": [{"functionResponse": result}]}
        current = user("<USER_REQUEST>\nNext\n</USER_REQUEST>")
        notice = user("The following is a <SYSTEM_MESSAGE> ...</SYSTEM_MESSAGE>")
        self.assertEqual(extract_turn(request(model, reply, current, notice)), (SID, "Next"))
        for body in (request(model, reply, notice), request(current, model, reply),
                     request(reply, current), request(current, reply, current),
                     request(model, dict(reply, parts=reply["parts"] * 2), current)):
            with self.subTest(body=body), self.assertRaises(ValueError):
                extract_prompt(body)
        call["id"] = "id"
        for change in ({}, {"id": "other"}, {"id": "id", "name": "other"}, {"id": "id", "response": None}):
            bad = {"role": "user", "parts": [{"functionResponse": dict(result, **change)}]}
            with self.subTest(change=change), self.assertRaises(ValueError):
                extract_prompt(request(model, bad, current))
        result["id"] = "id"
        self.assertEqual(extract_turn(request(model, reply, current)), (SID, "Next"))

    def test_only_verified_last_saved_input_can_precede_new_text_or_images(self):
        text = "é" * 64
        saved = user(f"<USER_REQUEST>\n{text}\n</USER_REQUEST>")
        current = user("<USER_REQUEST>\nNext\n</USER_REQUEST>")
        image = {"mimeType": "image/jpeg", "data": "/9j/4AAQ"}
        attached = dict(current, parts=current["parts"] + [{"inlineData": image}])
        # Field 19 contains field 2 with a 128-byte UTF-8 string.
        inner = b"\x12\x80\x01" + text.encode()
        payload = b"\x08\x01\x9a\x01\x83\x01" + inner
        with TemporaryDirectory() as folder:
            history = Path(folder)
            path = history / f"{SID}.db"
            with self.assertRaises(ValueError):
                extract_prompt(request(saved, current), history=history)
            self.assertFalse(path.exists())
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type, status, step_payload)")
                db.execute("INSERT INTO steps VALUES (1,14,3,?)", (payload,))
                db.commit()
                self.assertEqual(extract_prompt(request(saved, attached), history=history), (SID, "Next", [image]))
                old_image = dict(saved, parts=saved["parts"] + [{"inlineData": image}])
                for body in (request(old_image, current), request(saved, saved, current), request(current, current)):
                    with self.subTest(body=body), self.assertRaises(ValueError):
                        extract_prompt(body, history=history)
                for kind, status, data in [(15, 3, payload), (14, 1, payload), (14, 3, payload[:-1]),
                                           (14, 3, payload * 2), (14, 3, b"\x2a\x83\x01" + inner),
                                           (14, 3, b"\x80"), (14, 3, None)]:
                    db.execute("INSERT OR REPLACE INTO steps VALUES (2,?,?,?)", (kind, status, data))
                    db.commit()
                    with self.subTest(kind=kind, status=status, data=data), self.assertRaises(ValueError):
                        extract_prompt(request(saved, current), history=history)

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
