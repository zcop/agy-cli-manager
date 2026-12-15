"""Exercise the sandbox HTTP handler over local sockets without launching AGY."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.client import HTTPResponse
import json
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import uuid4

from agy_cli_manager.relay.frontend import Frontend
from agy_cli_manager.relay.picker import Picker


class FrontendPickerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        left, right = socket.socketpair()
        with left, right:
            try:
                left.sendall(b"probe")
            except PermissionError:
                raise unittest.SkipTest("Sandbox blocks local socket writes")

    def setUp(self):
        self.sid = str(uuid4())
        self.picker = Picker(self.sid, {"questions": [{"question": "Preview?", "options": ["Deny", "Allow once"]}]})
        self.channel, self.manager = socket.socketpair()
        self.addCleanup(self.channel.close)
        self.addCleanup(self.manager.close)
        self.manager.settimeout(2)
        self.server = SimpleNamespace(key="synthetic", pending_picker=(self.channel, self.picker))
        self.answer = {"systemInstruction": {"parts": [{"text": f"Conversation ID: {self.sid}"}]},
                       "contents": [
                           {"role": "model", "parts": [{"functionCall": deepcopy(self.picker.call)}]},
                           {"role": "model", "parts": [{"functionResponse": {
                               "name": "ask_question", "id": self.picker.call["id"],
                               "response": {"output": "A1: Allow once"}}}]}]}

    def post(self, body):
        data = json.dumps(body).encode()
        client, handler = socket.socketpair()
        client.settimeout(2)
        with client, handler:
            client.sendall(b"POST /model:streamGenerateContent HTTP/1.0\r\nX-Goog-Api-Key: synthetic\r\n"
                           + f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            Frontend(handler, ("local", 0), self.server)
            handler.shutdown(socket.SHUT_WR)
            with HTTPResponse(client) as response:
                response.begin()
                return response.status, response.read().decode()

    def test_attachments_stay_local(self):
        self.server.pending_picker = None
        for field in ("inlineData", "fileData"):
            self.answer["contents"] = [{"role": "user", "parts": [
                {"text": "<USER_REQUEST>\nreview\n</USER_REQUEST>"}, {field: {"data": "secret"}}]}]
            status, result = self.post(self.answer)
            self.assertEqual(status, 400)
            self.assertIn("Only inline PNG and JPEG", result)
            self.assertNotIn("secret", result)

    def test_background_and_stale_requests_cannot_steal_allow_once(self):
        stale = deepcopy(self.answer)
        stale["contents"][-1]["parts"][0]["functionResponse"]["id"] = str(uuid4())
        unrelated = deepcopy(self.answer)
        unrelated["systemInstruction"]["parts"][0]["text"] = f"Conversation ID: {uuid4()}"
        for body in ({"contents": [{"role": "user", "parts": [{"text": "title"}]}]}, stale, unrelated):
            status, reply = self.post(body)
            self.assertEqual(status, 200)
            self.assertNotIn("<html", reply)
            self.assertEqual(self.server.pending_picker, (self.channel, self.picker))
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.post, self.answer)
            try:
                message = json.loads(self.manager.recv(4096))
                self.assertEqual(message, {"picker": self.picker.call["id"], "answer": "A1: Allow once"})
                self.manager.sendall(b'{"delta":"relay confirm example"}\n{"final":"done"}\n')
            finally:
                self.manager.shutdown(socket.SHUT_WR)
            status, result = pending.result()
            self.assertEqual(status, 200)
            self.assertIn("relay confirm example", result)
        self.assertIsNone(self.server.pending_picker)
        self.assertEqual(self.manager.recv(1), b"")
        status, result = self.post(self.answer)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(result)["error"]["status"], "INVALID_ARGUMENT")

    def test_cancel_only_exact_current_conversation_without_answer(self):
        def command(sid, text):
            return {"systemInstruction": {"parts": [{"text": f"Conversation ID: {sid}"}]},
                    "contents": [{"role": "user", "parts": [{"text": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"}]}]}

        for body in (command(uuid4(), "/relay cancel"), command(self.sid, "/relay cancel now"),
                     command(self.sid, "Cancel"), command(self.sid, "/relay stop")):
            status, reply = self.post(body)
            self.assertEqual(status, 200)
            self.assertIn("pending", reply)
            self.assertEqual(self.server.pending_picker, (self.channel, self.picker))
        status, reply = self.post(command(self.sid, "/relay cancel"))
        self.assertEqual(status, 200)
        self.assertIn("No answer sent", reply)
        self.assertIsNone(self.server.pending_picker)
        self.assertEqual(self.manager.recv(1), b"")
        self.assertEqual(self.post(self.answer)[0], 400)

    def test_expired_picker_does_not_intercept_more_turns(self):
        self.manager.close()
        status, result = self.post(self.answer)
        self.assertEqual(status, 200)
        self.assertIn("expired", result)
        self.assertIsNone(self.server.pending_picker)

    def test_lost_relay_while_forwarding_does_not_resend_a_decision(self):
        for error in (BrokenPipeError, ConnectionResetError):
            channel, manager = socket.socketpair()
            with self.subTest(error=error), channel, manager:
                broken = Mock(wraps=channel)
                broken.sendall.side_effect = error
                picker = Picker(self.sid, self.picker.call["args"], call_id=self.picker.call["id"])
                self.server.pending_picker = (broken, picker)
                status, result = self.post(self.answer)
                self.assertEqual(status, 400)
                self.assertIn("relay sessions", result)
                self.assertNotIn("Allow once", result)
                self.assertIsNone(self.server.pending_picker)
                broken.sendall.assert_called_once()
                self.assertEqual(manager.recv(1), b"")

    def test_relay_eof_after_streamed_text_ends_with_recovery_instructions(self):
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.post, self.answer)
            try:
                self.assertIn(b"Allow once", self.manager.recv(4096))
                self.manager.sendall(b'{"delta":"Partial reply"}\n')
            finally:
                self.manager.shutdown(socket.SHUT_WR)
            status, result = pending.result()
        self.assertEqual(status, 200)
        self.assertEqual(result.count("Partial reply"), 1)
        self.assertIn("relay sessions", result)
        self.assertIn("STOP", result)

    def test_altered_question_fails_closed_with_local_reason(self):
        self.answer["contents"][0]["parts"][0]["functionCall"]["args"] = {"private": "secret"}
        status, reply = self.post(self.answer)
        self.assertEqual(status, 200)
        self.assertIn("Question call mismatch", reply)
        self.assertNotIn("secret", reply)
        self.assertIsNone(self.server.pending_picker)
        self.assertEqual(self.manager.recv(1), b"")
