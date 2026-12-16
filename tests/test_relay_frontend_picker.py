"""Exercise the sandbox HTTP handler over local sockets without launching AGY."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from http.client import HTTPResponse
import json
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_cli_manager.relay.frontend import Frontend
from agy_cli_manager.relay.picker import Picker
from agy_cli_manager.relay.translator import encode_reply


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

    def post(self, body, *, header="X-Goog-Api-Key: synthetic", model="/model", disconnect=False):
        data = json.dumps(body).encode()
        client, handler = socket.socketpair()
        client.settimeout(2)
        with client, handler:
            client.sendall(f"POST {model}:streamGenerateContent HTTP/1.0\r\n{header}\r\n".encode()
                           + f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            if disconnect:
                client.close()
            Frontend(handler, ("local", 0), self.server)
            if disconnect:
                return
            handler.shutdown(socket.SHUT_WR)
            with HTTPResponse(client) as response:
                response.begin()
                return response.status, response.read().decode()

    def test_disconnected_queued_requests_cannot_answer_or_start_work(self):
        self.post(self.answer, disconnect=True)
        self.assertEqual(self.server.pending_picker, (self.channel, self.picker))
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.post, self.answer)
            try:
                self.assertEqual(json.loads(self.manager.recv(4096))["answer"], "A1: Allow once")
                self.manager.sendall(b'{"final":"done"}\n')
            finally:
                self.manager.shutdown(socket.SHUT_WR)
            self.assertEqual(pending.result(), (200, encode_reply("done").decode()))
        self.assertEqual(self.manager.recv(1), b"")
        self.answer["contents"] = [{"role": "user", "parts": [
            {"text": "<USER_REQUEST>\n/relay switch\n</USER_REQUEST>"}]}]
        with patch.object(socket.socket, "connect") as connect:
            self.post(self.answer, disconnect=True)
            connect.assert_not_called()

    def test_disconnect_while_returning_local_error_does_not_escape_handler(self):
        self.server.pending_picker = None
        data = json.dumps({"systemInstruction": {"parts": [{"text": "No chat here"}]}}).encode()
        client, handler = socket.socketpair()

        class LateDisconnect(Frontend):
            def request_error(self, message):
                client.close()
                super().request_error(message)

        with client, handler, patch.object(socket.socket, "connect") as connect:
            client.sendall(b"POST /model:streamGenerateContent HTTP/1.0\r\nX-Goog-Api-Key: synthetic\r\n"
                           + f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            LateDisconnect(handler, ("local", 0), self.server)
            self.assertEqual(client.fileno(), -1)
            connect.assert_not_called()

    def test_missing_invalid_or_duplicate_chat_id_returns_a_local_error(self):
        self.server.pending_picker = None
        self.answer["contents"] = [{"role": "user", "parts": [
            {"text": "<USER_REQUEST>\nprivate-marker\n</USER_REQUEST>"}]}]
        line = f"Conversation ID: {self.sid}\n"
        with patch.object(socket.socket, "connect") as connect:
            for text in ("No chat here", "Conversation ID: invalid", line * 2):
                self.answer["systemInstruction"]["parts"][0]["text"] = text
                status, result = self.post(self.answer)
                self.assertEqual(status, 400)
                message = json.loads(result)["error"]["message"]
                self.assertIn("identify the chat", message)
                self.assertIn("stayed local", message)
                self.assertNotIn(self.sid, message)
                self.assertNotIn("private-marker", message)
            connect.assert_not_called()

    def test_gateway_requires_its_local_key_and_stops_unknown_variants_before_ipc(self):
        self.server.model_ids = ("gemini-4-neon-high",)
        self.server.pending_picker = None
        self.answer["contents"] = [{"role": "user", "parts": [
            {"text": "<USER_REQUEST>\nprivate-marker\n</USER_REQUEST>"}]}]
        self.answer["generationConfig"] = {"thinkingConfig": {"thinkingLevel": "MEDIUM"}}
        path = "/v1beta/models/gemini-4-neon"
        with patch.object(socket.socket, "connect", side_effect=ConnectionRefusedError) as connect:
            self.assertEqual(self.post(self.answer, model=path)[0], 403)
            self.assertEqual(self.post(self.answer, model=path, header="Authorization: Bearer wrong")[0], 403)
            status, reply = self.post(self.answer, model=path, header="Authorization: Bearer synthetic")
            self.assertEqual(status, 200)
            self.assertIn("Unknown model", reply)
            self.assertNotIn("private-marker", reply)
            connect.assert_not_called()
            self.answer["generationConfig"]["thinkingConfig"]["thinkingLevel"] = "HIGH"
            self.post(self.answer, model=path, header="Authorization: Bearer synthetic")
            connect.assert_called_once()

    def test_attachments_stay_local(self):
        self.server.pending_picker = None
        for field in ("inlineData", "fileData"):
            self.answer["contents"] = [{"role": "user", "parts": [
                {"text": "<USER_REQUEST>\nreview\n</USER_REQUEST>"}, {field: {"data": "secret"}}]}]
            status, result = self.post(self.answer)
            self.assertEqual(status, 400)
            self.assertIn("Only inline PNG and JPEG", result)
            self.assertNotIn("secret", result)

    def test_resume_forwards_only_new_input_after_cancelled_tool_and_saved_prompt(self):
        self.server.pending_picker = None
        self.server.model_ids = ("gemini-4-neon-high",)
        self.answer["generationConfig"] = {"thinkingConfig": {"thinkingLevel": "HIGH"}}
        self.answer["contents"] = [
            {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"Path": "demo"}}}]},
            {"role": "user", "parts": [{"functionResponse": {
                "name": "read_file", "response": {"output": "Cancelled"}}}]},
            {"role": "user", "parts": [{"text": "<USER_REQUEST>\nunsaved\n</USER_REQUEST>"}]},
            {"role": "user", "parts": [{"text": "<USER_REQUEST>\nNext\n</USER_REQUEST>"}]},
        ]

        def post():
            return self.post(self.answer, model="/v1beta/models/gemini-4-neon",
                             header="Authorization: Bearer synthetic")

        with TemporaryDirectory() as folder, patch.object(socket.socket, "connect") as connect:
            self.server.history = Path(folder)
            with closing(sqlite3.connect(self.server.history / f"{self.sid}.db")) as db:
                db.execute("CREATE TABLE steps(idx INTEGER, step_type INTEGER, status INTEGER, step_payload BLOB)")
                db.execute("INSERT INTO steps VALUES(3, 14, 3, ?)", (b"\x9a\x01\x04\x12\x02.q",))
                db.commit()
            self.assertEqual(post()[0], 400)
            connect.assert_not_called()

            self.answer["contents"][-2]["parts"][0]["text"] = "<USER_REQUEST>\n.q\n</USER_REQUEST>"
            self.manager.sendall(b'{"final":"Done"}\n')
            with patch("agy_cli_manager.relay.frontend.socket", wraps=socket) as ipc:
                ipc.socket.return_value = self.channel
                self.assertEqual(post(), (200, encode_reply("Done").decode()))
            connect.assert_called_once()
            sid, prompt, _, selection = json.loads(self.manager.recv(4096))
            self.assertEqual((sid, prompt, selection), (self.sid, "Next", {"model": "gemini-4-neon-high"}))
            self.assertEqual(self.manager.recv(1), b"")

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
        self.assertIn("Relay is not running", result)
        self.assertIsNone(self.server.pending_picker)

    def test_disconnected_interactive_prompt_stays_local_but_print_fails(self):
        self.server.pending_picker = None
        self.answer["contents"] = [{"role": "user", "parts": [
            {"text": "<USER_REQUEST>\nprivate-marker\n</USER_REQUEST>"}]}]
        for interactive, expected in ((True, 200), (False, 400)):
            self.server.interactive = interactive
            with patch.object(socket.socket, "connect", side_effect=ConnectionRefusedError) as connect:
                status, result = self.post(self.answer)
            connect.assert_called_once()
            self.assertEqual(status, expected)
            self.assertIn("Relay is not running", result)
            self.assertIn("stayed local", result)
            self.assertNotIn("private-marker", result)

    def test_interactive_headers_arrive_before_any_backend_output(self):
        self.server.interactive = True
        self.server.pending_picker = None
        self.server.model_ids = ("gemini-4-neon-high",)
        self.answer["contents"] = [{"role": "user", "parts": [
            {"text": "<USER_REQUEST>\nDemo\n</USER_REQUEST>"}]}]
        self.answer["generationConfig"] = {"thinkingConfig": {"thinkingLevel": "HIGH"}}
        data = json.dumps(self.answer).encode()
        client, handler = socket.socketpair()
        client.settimeout(2)
        with (ThreadPoolExecutor(1) as pool, client, handler,
              patch.object(socket.socket, "connect"), patch("socket.socket", return_value=self.channel)):
            client.sendall(b"POST /v1beta/models/gemini-4-neon:streamGenerateContent HTTP/1.0\r\n"
                           b"Authorization: Bearer synthetic\r\n"
                           + f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            task = pool.submit(Frontend, handler, ("local", 0), self.server)
            try:
                self.assertEqual(json.loads(self.manager.recv(4096))[:2], [self.sid, "Demo"])
                with HTTPResponse(client) as response:
                    # The backend cannot respond until the client has received
                    # headers, so a regression fails without a minute-long sleep.
                    response.begin()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
                    self.manager.sendall(b'{"final":"done"}\n')
                    task.result(timeout=2)
                    handler.shutdown(socket.SHUT_WR)
                    self.assertEqual(response.read(), encode_reply("done"))
            finally:
                self.manager.close()

    def test_long_full_history_is_not_resent_to_the_worker(self):
        self.server.interactive = self.server.full_stream = True
        self.server.pending_picker = None
        self.answer["contents"] = [
            {"role": "model", "parts": [{"text": "tool" * 1_000_000}]},
            {"role": "user", "parts": [{"text": "<USER_REQUEST>\nNext\n</USER_REQUEST>"}]},
        ]
        data = json.dumps(self.answer).encode()
        client, handler = socket.socketpair()
        client.settimeout(3)
        with (ThreadPoolExecutor(1) as pool, client, handler,
              patch.object(socket.socket, "connect"), patch("socket.socket", return_value=self.channel)):
            task = pool.submit(Frontend, handler, ("local", 0), self.server)
            try:
                client.sendall(b"POST /model:streamGenerateContent HTTP/1.0\r\nX-Goog-Api-Key: synthetic\r\n"
                               + f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
                message = self.manager.recv(4096)
                self.assertEqual(json.loads(message)[:2], [self.sid, "Next"])
                self.assertNotIn(b"tool", message)
                self.manager.sendall(b'{"final":"Done"}\n')
                task.result(timeout=2)
                handler.shutdown(socket.SHUT_WR)
                with HTTPResponse(client) as response:
                    response.begin()
                    self.assertEqual(response.read(), encode_reply("Done"))
            finally:
                self.manager.close()

    def test_only_explicit_thought_deltas_are_tagged_before_the_answer(self):
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.post, self.answer)
            self.manager.recv(4096)
            self.manager.sendall(b'{"delta":"Blue sample.","thought":true}\n'
                                 b'{"delta":"Thinking of blue."}\n'
                                 b'{"final":"Done.","thought":true}\n')
            status, body = pending.result(timeout=2)
        self.assertEqual(status, 200)
        events = [json.loads(line[6:])["candidates"][0] for line in body.splitlines() if line]
        self.assertEqual([e["content"]["parts"] for e in events], [
            [{"text": "Blue sample.", "thought": True}], [{"text": "Thinking of blue."}], [{"text": "Done."}]])
        self.assertEqual([e.get("finishReason") for e in events], [None, None, "STOP"])

    def test_waiting_for_terminal_confirmation_keeps_only_the_http_stream_alive(self):
        self.server.interactive = True
        data = json.dumps(self.answer).encode()
        client, handler = socket.socketpair()
        client.settimeout(2)
        with (ThreadPoolExecutor(1) as pool, client, handler, patch.object(Frontend, "keepalive_seconds", .02)):
            client.sendall(b"POST /model:streamGenerateContent HTTP/1.0\r\nX-Goog-Api-Key: synthetic\r\n"
                           + f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            task = pool.submit(Frontend, handler, ("local", 0), self.server)
            try:
                message = json.loads(self.manager.recv(4096))
                self.assertEqual(message, {"picker": self.picker.call["id"], "answer": "A1: Allow once"})
                self.manager.sendall(b'{"delta":"Confirm in another terminal"}\n')
                with HTTPResponse(client) as response:
                    response.begin()
                    expected = encode_reply("Confirm in another terminal", final=False)
                    heartbeat = b": keepalive\n\n"
                    prefix = response.read(len(expected) + 2 * len(heartbeat))
                    self.assertGreaterEqual(prefix.count(heartbeat), 2)
                    self.manager.sendall(b'{"final":"done"}\n')
                    task.result(timeout=2)
                    handler.shutdown(socket.SHUT_WR)
                    self.assertEqual((prefix + response.read()).replace(heartbeat, b""), expected + encode_reply("done"))
                # No duplicate answer or synthetic input reached the worker.
                self.assertEqual(self.manager.recv(1), b"")
            finally:
                self.manager.close()

    def test_backend_exit_notice_waits_for_matching_picker_and_discards_decision(self):
        self.manager.sendall(b'{"backend_exit":true,"final":"Backend AGY stopped unexpectedly. Review first."}\n')
        self.manager.shutdown(socket.SHUT_WR)
        unrelated = deepcopy(self.answer)
        unrelated["systemInstruction"]["parts"][0]["text"] = f"Conversation ID: {uuid4()}"
        for body in ({"contents": []}, unrelated):
            self.assertNotIn("Review first", self.post(body)[1])
            self.assertIsNotNone(self.server.pending_picker)
        status, result = self.post(self.answer)
        self.assertEqual(status, 200)
        self.assertIn("No answer sent", result)
        self.assertIn("Backend AGY stopped unexpectedly. Review first.", result)
        self.assertNotIn("Relay is not running", result)
        self.assertIsNone(self.server.pending_picker)
        self.assertEqual(self.manager.recv(1), b"")

    def test_gateway_matches_the_latest_question_when_agy_strips_function_ids(self):
        self.server.interactive = True
        self.server.model_ids = ("gemini-4-neon-high",)
        key = str(uuid4())
        args = {"questions": [{"question": "Pick a color", "options": ["Blue", "Green"]}]}

        def post():
            return self.post(self.answer, header="Authorization: Bearer synthetic")

        with ThreadPoolExecutor(1) as pool:
            # A second question follows a previous answer on the same socket.
            first = pool.submit(post)
            self.assertEqual(json.loads(self.manager.recv(4096))["picker"], self.picker.call["id"])
            self.manager.sendall(json.dumps({"picker": args, "id": key}).encode() + b"\n")
            status, body = first.result(timeout=2)
            self.assertEqual(status, 200)
            part, = json.loads(body.removeprefix("data: "))["candidates"][0]["content"]["parts"]
            self.assertEqual(part["functionCall"].pop("id"), key)
            token = part["thoughtSignature"]
            part["thoughtSignature"] = "stale"
            self.answer["contents"] = [
                {"role": "model", "parts": [part]},
                {"role": "user", "parts": [{"functionResponse": {
                    "name": "ask_question", "response": {"output": "A1: Blue"}}}]},
            ]
            self.assertIn("pending", post()[1])
            self.assertIsNotNone(self.server.pending_picker)
            part["thoughtSignature"] = token
            follow = pool.submit(post)
            self.assertEqual(json.loads(self.manager.recv(4096)), {"picker": key, "answer": "A1: Blue"})
            self.manager.sendall(b'{"final":"done"}\n')
            self.assertEqual(follow.result(timeout=2), (200, encode_reply("done").decode()))
        self.assertIsNone(self.server.pending_picker)

    def test_picker_and_failure_in_one_read_do_not_offer_a_stale_choice(self):
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.post, self.answer)
            self.manager.recv(4096)
            self.manager.sendall(b'{"picker":{},"id":"expired"}\n'
                                 b'{"backend_exit":true,"final":"Backend AGY stopped unexpectedly."}\n')
            self.manager.shutdown(socket.SHUT_WR)
            status, result = pending.result()
        self.assertEqual(status, 200)
        self.assertIn("Backend AGY stopped unexpectedly", result)
        self.assertNotIn("functionCall", result)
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
        self.assertIn("Relay is not running", result)
        self.assertIn("may be incomplete", result)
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
