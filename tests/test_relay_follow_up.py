"""Exercise the ACP worker over pipes and the private local terminal protocol."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import select
import socket
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_cli_manager.relay import coordination, decisions
from agy_cli_manager.relay.acp import ACPWorker
from agy_cli_manager.relay.follow_up import MAX_BYTES, valid_text
from agy_cli_manager.relay.quota import WorkerFailure


def reply(number, reason="end_turn"):
    return {"id": number, "result": {"stopReason": reason}}


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class FollowUpTests(unittest.TestCase):
    def setUp(self):
        self.sid = str(uuid4())
        self.worker = ACPWorker(Path("/unused"))
        self.worker.sid = self.sid
        self.worker.sequence = 0
        self.worker.follow_up = "immediate"
        self.launcher, self.host = self.pair(socket.SOCK_SEQPACKET)
        self.worker.local_review = self.launcher
        self.peer, self.front = self.pair()
        stop, self.trigger = self.pair()
        self.turn = Mock(stop=stop)
        self.read, stdin = self.pipe()
        stdout, self.write = self.pipe()
        self.worker.proc = SimpleNamespace(stdin=stdin, stdout=stdout, poll=lambda: None)
        self.text = []
        self.updates = []
        self.pool = ThreadPoolExecutor(1)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.front.close)

    def pair(self, kind=socket.SOCK_STREAM):
        a, b = socket.socketpair(type=kind)
        for channel in (a, b):
            channel.settimeout(2)
            self.addCleanup(channel.close)
        return a, b

    def pipe(self):
        read, write = os.pipe()
        source, target = os.fdopen(read, "rb", 0), os.fdopen(write, "wb", 0)
        self.addCleanup(source.close)
        self.addCleanup(target.close)
        return source, target

    def channel(self, kind=b"F"):
        tag, fds, flags, _ = socket.recv_fds(self.host, 1, 1)
        self.assertEqual(len(fds), 1)
        client = socket.socket(fileno=fds[0])
        client.set_inheritable(False)
        client.settimeout(2)
        self.addCleanup(client.close)
        self.assertEqual(tag, kind)
        self.assertFalse(flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC))
        return client

    def read_request(self):
        self.assertTrue(select.select([self.read], [], [], 2)[0])
        return json.loads(self.read.readline())

    def expect_prompt(self, number, text):
        self.assertEqual(self.read_request(), {
            "id": number, "jsonrpc": "2.0", "method": "session/prompt",
            "params": {"sessionId": self.sid, "prompt": [{"type": "text", "text": text}]}})

    def begin(self):
        pending = self.pool.submit(self.worker._exchange, "first", self.sid, 5, self.turn, self.text.append,
                                   self.peer, None, lambda *args: self.updates.append(args), None)
        self.expect_prompt(1, "first")
        return pending

    def emit(self, *events):
        self.write.write(b"".join(json.dumps(event).encode() + b"\n" for event in events))

    def update(self, kind, **fields):
        return dict(method="session/update", params=dict(sessionId=self.sid,
                    update=dict(sessionUpdate=kind, **fields)))

    def chunk(self, text):
        return self.update("agent_message_chunk", content={"type": "text", "text": text})

    def follow(self, client, number, text):
        client.sendall(text.encode())
        self.assertEqual(client.recv(2), b"1")
        self.assertEqual(client.recv(1), b"")
        self.expect_prompt(number, text)

    def test_follow_ups_share_the_turn_and_keep_all_streamed_output(self):
        pending = self.begin()
        self.follow(self.channel(), 2, " 追加 ✓ ")
        self.assertFalse(select.select([self.host, self.read], [], [], .04)[0])
        self.emit(self.chunk("Before "), reply(1), self.chunk("and "))
        second = self.channel()
        self.assertFalse(pending.done())
        self.follow(second, 3, "after")
        self.emit(reply(2), self.chunk("after."), reply(3))
        self.assertEqual(pending.result(timeout=2), (self.sid, "Before and after."))
        self.assertEqual(self.text, ["Before ", "and ", "after."])
        self.assertEqual([v for k, v in self.updates if k == "Result"], [{"stopReason": "end_turn"}])
        self.turn.initialized.assert_called_once_with(self.sid)
        self.assertEqual(self.worker.sequence, 3)
        self.assertFalse(select.select([self.read, self.host], [], [], 0)[0])

    def test_default_and_non_terminal_requests_leave_the_shortcut_closed(self):
        for mode, owner in (("queue", self.launcher), ("immediate", None)):
            with self.subTest(mode=mode):
                self.worker.follow_up = mode
                self.worker.local_review = owner
                self.worker.sequence = 0
                pending = self.begin()
                self.emit(reply(1))
                self.assertEqual(pending.result(timeout=2)[0], self.sid)
                self.assertFalse(select.select([self.host], [], [], 0)[0])

    def test_invalid_changed_or_oversize_input_never_goes_to_agy(self):
        pending = self.begin()
        self.assertFalse(valid_text(""))
        self.assertTrue(valid_text("ü" * (MAX_BYTES // 2)))
        for raw in (b" /relay switch", b"/custom task", b"  !demo", b"@file", b"/model", b"/compact",
                    b"\x00", b"\n", b"a\rb", b"  ", b"\xff", b"x" * (MAX_BYTES + 1),
                    b'"' * MAX_BYTES):
            with self.subTest(length=len(raw)):
                client = self.channel()
                client.sendall(raw)
                self.assertEqual(client.recv(1), b"0")
                self.assertEqual(client.recv(1), b"")
                self.assertFalse(select.select([self.read], [], [], 0)[0])
        current = self.channel()
        self.emit(reply(1))
        self.assertEqual(pending.result(timeout=2)[0], self.sid)
        self.assertEqual(current.recv(1), b"")

    def test_permission_revokes_shortcut_and_needs_independent_confirmation(self):
        pending = self.begin()
        stale = self.channel()
        call = dict(name="read_file", rawInput={"Path": "demo.txt"}, toolCallId="one")
        self.emit(self.update("tool_call", **call, status="in_progress"), self.chunk("Reading"))
        # A normal running tool keeps the original descriptor open.
        self.assertFalse(select.select([stale, self.host], [], [], .05)[0])
        options = [dict(kind=k, optionId=k) for k in ("allow_once", "reject_once")]
        self.emit(dict(method="session/request_permission", id=55,
                       params=dict(sessionId=self.sid, toolCall=call, options=options)))
        self.assertEqual(stale.recv(1), b"")
        review = self.channel(b"R")
        self.assertFalse(select.select([self.read, self.host], [], [], 0)[0])
        decisions.review_local(review, lambda operation: False)
        result = self.read_request()
        self.assertEqual(result["id"], 55)
        self.assertEqual(result["result"]["outcome"], {"outcome": "cancelled"})
        self.emit(self.update("tool_call_update", toolCallId="one", status="failed"))
        self.follow(self.channel(), 2, "second")
        self.emit(reply(1), reply(2))
        self.assertEqual(pending.result(timeout=2), (self.sid, "Reading"))

    def test_question_cannot_be_answered_by_a_follow_up(self):
        pending = self.begin()
        stale = self.channel()
        args = {"questions": [{"question": "Color?", "options": ["Blue", "Green"]}]}
        self.emit(self.update("tool_call", name="ask_question", rawInput=args, toolCallId="q"), reply(1))
        self.assertEqual(stale.recv(1), b"")
        question = json.loads(self.front.recv(4096))
        self.assertFalse(select.select([self.read, self.host], [], [], 0)[0])
        decisions._send(self.front, {"picker": question["id"], "answer": "A1: Green"})
        self.expect_prompt(2, "Green")
        self.emit(self.chunk("Done."), reply(2))
        self.assertEqual(pending.result(timeout=2), (self.sid, "Done."))
        self.assertFalse(select.select([self.host], [], [], 0)[0])

    def test_switch_closes_the_current_slot(self):
        pending = self.begin()
        slot = self.channel()
        self.trigger.sendall(b"stop")
        with self.assertRaises(coordination.SwitchInterrupted):
            pending.result(timeout=2)
        self.assertEqual(slot.recv(1), b"")
        self.assertFalse(select.select([self.read], [], [], 0)[0])

    def test_disconnect_after_delivery_does_not_replay(self):
        pending = self.begin()
        self.follow(self.channel(), 2, "second")
        self.front.close()
        with self.assertRaises(ConnectionAbortedError):
            pending.result(timeout=2)
        self.assertFalse(select.select([self.read, self.host], [], [], 0)[0])

    def test_out_of_order_result_stops_the_turn(self):
        pending = self.begin()
        self.follow(self.channel(), 2, "second")
        self.emit(reply(2))
        with self.assertRaisesRegex(ValueError, "Unexpected ACP reply"):
            pending.result(timeout=2)

    def test_cancelled_older_prompt_is_not_a_successful_handoff(self):
        pending = self.begin()
        self.follow(self.channel(), 2, "second")
        self.emit(reply(1, "cancelled"))
        with self.assertRaises(WorkerFailure):
            pending.result(timeout=2)
        self.assertFalse(select.select([self.read, self.host], [], [], 0)[0])

    def test_partial_write_is_uncertain_not_a_safe_refusal(self):
        pending = self.begin()
        slot = self.channel()
        with patch("agy_cli_manager.relay.follow_up.write_input", return_value=1) as write:
            slot.sendall(b"second")
            with self.assertRaisesRegex(ValueError, "Incomplete ACP follow-up"):
                pending.result(timeout=2)
            write.assert_called_once()
        self.assertEqual(slot.recv(1), b"")

    def test_backpressure_refuses_once_without_replaying(self):
        pending = self.begin()
        slot = self.channel()
        with patch("agy_cli_manager.relay.follow_up.write_input", side_effect=BlockingIOError) as write:
            slot.sendall(b"second")
            self.assertEqual(slot.recv(1), b"0")
            write.assert_called_once()
        self.follow(self.channel(), 2, "replacement")
        self.emit(reply(1), reply(2))
        self.assertEqual(pending.result(timeout=2)[0], self.sid)

    def test_editor_exiting_after_sending_does_not_leave_a_queued_message(self):
        pending = self.begin()
        slot = self.channel()

        def exit_editor(text):
            slot.close()
            return valid_text(text)

        with patch("agy_cli_manager.relay.follow_up.valid_text", side_effect=exit_editor):
            slot.sendall(b"abandoned")
            self.channel()  # The original packet was refused.
        self.assertFalse(select.select([self.read], [], [], 0)[0])
        self.emit(reply(1))
        self.assertEqual(pending.result(timeout=2)[0], self.sid)
