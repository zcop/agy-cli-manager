"""Local decision protocol checks. No live accounts or real operations."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import select
import socket
import sys
import tempfile
from time import monotonic
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_cli_manager.relay import coordination, decisions, runtime, stream
from agy_cli_manager.relay.acp import ACPWorker
from agy_cli_manager.relay.display import ChatStream
from agy_cli_manager.relay.quota import WorkerFailure

CALL = {"name": "demo", "rawInput": {"operation": "preview"}}
ARGS = {"questions": [{"question": "Color?", "options": ["Blue", "Green"]}]}


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class DecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pool = ThreadPoolExecutor(1)
        self.addCleanup(self.pool.shutdown)
        self.peer, self.front = socket.socketpair()
        self.front.settimeout(2)
        self.addCleanup(self.peer.close)
        self.addCleanup(self.front.close)
        self.reader = self.front.makefile("rb")
        self.addCleanup(self.reader.close)

    def send(self, value, *, wrong=False):
        message = json.loads(self.reader.readline())
        key = str(uuid4()) if wrong else message["id"]
        decisions._send(self.front, {"picker": key, "answer": value})
        return message["picker"]["questions"][0]

    def permission(self, timeout=3):
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(self.root / "probe"))
            except PermissionError:
                self.skipTest("Unix sockets unavailable")
        return self.pool.submit(decisions.permission, self.peer, self.root, CALL, monotonic() + timeout)

    def test_exact_single_choice_only(self):
        for value, expected in [("Green", "Green"), ("User Skipped", None), ("Blue\nA2: Green", None),
                                ("Allow once", None), ("", None)]:
            result = self.pool.submit(decisions.ask, self.peer, ARGS, monotonic() + 3)
            self.send("A1: " + value)
            self.assertEqual(result.result(), expected)

    def test_stale_reply_and_disconnect(self):
        result = self.pool.submit(decisions.ask, self.peer, ARGS, monotonic() + 3)
        self.send("A1: Green", wrong=True)
        with self.assertRaises(ValueError):
            result.result()
        result = self.pool.submit(decisions.ask, self.peer, ARGS, monotonic() + 3)
        self.reader.readline()
        self.front.shutdown(socket.SHUT_RDWR)
        with self.assertRaises(ConnectionAbortedError):
            result.result()

    def test_unsupported_questions(self):
        for options in ([], ["A"], ["A", "A"], ["A", "B\nC"], ["User Skipped", "Allow once"]):
            with self.assertRaises(ValueError):
                decisions.ask(self.peer, {"questions": [{"question": "Pick", "options": options}]}, monotonic())

    def test_cancel_pending_permission_and_confirmation(self):
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(self.root / "probe"))
            except PermissionError:
                self.skipTest("Unix sockets unavailable")
        for confirm in (False, True):
            request = str(uuid4())
            peer, front = socket.socketpair()
            with runtime.Registration(self.root).active() as reg, peer, front:
                with reg.cancellable(request, peer), reg.worker(123, request):
                    future = self.pool.submit(decisions.permission, peer, self.root, CALL, None)
                    question = decisions._line(front, monotonic() + 2)
                    if confirm:
                        decisions._send(front, {"picker": question["id"], "answer": "A1: Review in manager"})
                        self.assertIn("relay confirm", decisions._line(front, monotonic() + 2)["delta"])
                    with self.assertRaises(ValueError):
                        runtime.cancel(self.root, str(uuid4()))
                    runtime.cancel(self.root, request)
                    if confirm:
                        self.assertEqual(future.result(timeout=1), "cancelled")
                    else:
                        with self.assertRaises(ConnectionAbortedError):
                            future.result(timeout=1)
                    self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_deny_requires_no_confirmation(self):
        future = self.permission()
        question = self.send("A1: Deny")
        self.assertIn("preview", question["question"])
        self.assertEqual(future.result(), "reject_once")
        self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def local_channel(self, host):
        host.settimeout(2)
        marker, descriptors, flags, _ = socket.recv_fds(host, 1, 1)
        self.assertEqual((marker, len(descriptors)), (b"R", 1))
        self.assertFalse(flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC))
        client = socket.socket(fileno=descriptors[0])
        client.set_inheritable(False)
        client.settimeout(2)
        return client

    def test_local_review_bypasses_frontend_and_dashboard_and_requires_explicit_true(self):
        relay, host = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with relay, host:
            for choice in (True, False, 1, "ALLOW"):
                with self.subTest(choice=choice):
                    progress = Mock()
                    pending = self.pool.submit(decisions.permission, self.peer, self.root, CALL,
                                               monotonic() + 3, progress, local_review=relay)
                    with self.local_channel(host) as client:
                        progress.assert_called_once_with("review")
                        self.assertFalse((self.root / "relay/confirm").exists())
                        self.assertFalse(select.select([self.front], [], [], 0)[0])
                        choose = Mock(return_value=choice)
                        self.assertIs(decisions.review_local(client, choose), choice is True)
                        choose.assert_called_once()
                        self.assertEqual(json.loads(choose.call_args.args[0]),
                                         {"tool": CALL["name"], "arguments": CALL["rawInput"]})
                        expected = "allow_once" if choice is True else "cancelled"
                        self.assertEqual(pending.result(timeout=2), expected)
                        self.assertEqual(client.recv(1), b"")
        self.assertFalse(select.select([self.front], [], [], 0)[0])

    def test_local_acp_review_keeps_questions_in_chat_and_pauses_the_task_limit(self):
        relay, host = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with (relay, host, runtime.Registration(self.root).active() as reg,
              patch.object(stream, "monotonic", return_value=10) as clock):
            worker = ACPWorker(self.root, reg, idle_seconds=0)
            self.addCleanup(worker.close)
            worker.local_review = relay
            turn = Mock(request=str(uuid4()), stop=None)
            pending = self.pool.submit(worker.run, [self.fake_acp()], "demo", None,
                                       {"HOME": str(self.root), "PHASE": "review"}, timeout=30,
                                       peer=self.peer, turn=turn)
            self.assertEqual(self.send("A1: Green")["options"], ["Blue", "Green"])
            with self.local_channel(host) as client:
                active, = runtime.workers(self.root)
                self.assertEqual(active["phase"], "review")
                self.assertNotIn("confirmation_id", active)
                self.assertNotIn("preview", reg.info.read_text())
                self.assertFalse(select.select([self.front], [], [], 0)[0])
                clock.return_value += 43200
                self.assertTrue(decisions.review_local(client, lambda _: True))
            self.assertEqual(pending.result(timeout=2)[1], "Turn complete.")
            self.assertEqual(runtime.workers(self.root), [])

    def test_local_review_rejects_ambiguous_or_unrelated_approval_and_lost_reviewer(self):
        relay, host = socket.socketpair()
        with relay, host:
            previous = None
            for issue in ("disconnect", "stale", "extra", "duplicate"):
                with self.subTest(issue=issue):
                    pending = self.pool.submit(decisions.permission, self.peer, self.root, CALL,
                                               monotonic() + 3, local_review=relay)
                    with self.local_channel(host) as client:
                        key = decisions._line(client, monotonic() + 2)["id"]
                        self.assertNotEqual(previous, key)
                        if issue == "stale":
                            decisions._send(client, {"allow": previous})
                        elif issue == "extra":
                            decisions._send(client, {"allow": key, "extra": True})
                        elif issue == "duplicate":
                            client.sendall(b'{"allow":null,"allow":"' + key.encode() + b'"}\n')
                        previous = key
                    self.assertEqual(pending.result(timeout=2), "cancelled")
            self.assertEqual(decisions.permission(self.peer, self.root, CALL, 0, local_review=relay), "cancelled")
            self.assertFalse(select.select([self.front, host], [], [], 0)[0])
            self.assertFalse((self.root / "relay/confirm").exists())

    def test_local_review_ignores_frontend_grant_and_invalidates_late_host_reply(self):
        for issue, error in (("frontend", ConnectionAbortedError), ("switch", coordination.SwitchInterrupted),
                             ("exit", WorkerFailure)):
            relay, host = socket.socketpair()
            stop, trigger = socket.socketpair()
            peer, front = socket.socketpair()
            worker = Mock()
            worker.poll.return_value = None
            with self.subTest(issue=issue), relay, host, stop, trigger, peer, front:
                pending = self.pool.submit(decisions.permission, peer, self.root, CALL, None,
                                           local_review=relay, stop=stop, proc=worker)
                with self.local_channel(host) as client:
                    key = decisions._line(client, monotonic() + 2)["id"]
                    if issue == "frontend":
                        # Even a correct UUID on the chat socket cannot approve.
                        decisions._send(front, {"allow": key})
                    elif issue == "switch":
                        trigger.sendall(b"switch")
                    else:
                        worker.poll.return_value = 1
                    with self.assertRaises(error):
                        pending.result(timeout=2)
                    self.assertEqual(client.recv(1), b"")

    def test_local_reviewer_rejects_malformed_requests_before_display(self):
        choose = Mock(return_value=True)
        key = str(uuid4())
        for request in ({"id": "unknown", "operation": "preview"},
                        {"id": key, "operation": "preview\x1b[2J"},
                        {"id": key, "operation": "preview", "extra": True}):
            relay, host = socket.socketpair()
            with relay, host:
                decisions._send(relay, request)
                with self.assertRaises(ValueError):
                    decisions.review_local(host, choose)
                self.assertFalse(select.select([relay], [], [], 0)[0])
        choose.assert_not_called()

    def test_permission_padding_only_reaches_the_independent_review(self):
        for answer in ("A1:  Review\u00a0in manager", " A1:\tReview in manager  "):
            with self.subTest(answer=answer):
                pending = self.pool.submit(decisions.permission, self.peer, self.root, CALL, monotonic() + 3)
                self.send(answer)
                key = json.loads(self.reader.readline())["delta"].split()[-1]
                self.assertFalse(pending.done())
                self.assertFalse(decisions.review(self.root, key, lambda _: False))
                self.assertEqual(pending.result(timeout=2), "cancelled")

    def test_recovery_requires_a_fresh_choice_and_exact_host_confirmation(self):
        pending = self.pool.submit(decisions.permission, self.peer, self.root, CALL, monotonic() + 4,
                                   retry_unrecognized=True)
        first = json.loads(self.reader.readline())
        decisions._send(self.front, {"picker": first["id"], "answer": "A1: other input"})
        second = json.loads(self.reader.readline())
        self.assertNotEqual(first["id"], second["id"])
        question, = second["picker"]["questions"]
        self.assertEqual(question["options"], ["Deny", "Review"])
        self.assertNotIn("other input", question["question"])
        self.assertFalse(list((self.root / "relay/confirm").iterdir()))
        decisions._send(self.front, {"picker": second["id"], "answer": "A1: Review"})
        key = json.loads(self.reader.readline())["delta"].split()[-1]
        self.assertFalse(pending.done())
        self.assertTrue(decisions.review(self.root, key, lambda op: json.loads(op)["arguments"] == CALL["rawInput"]))
        self.assertEqual(pending.result(timeout=2), "allow_once")

    def test_recovery_rejects_answers_from_the_previous_picker(self):
        pending = self.pool.submit(decisions.permission, self.peer, self.root, CALL, monotonic() + 4,
                                   retry_unrecognized=True)
        first = json.loads(self.reader.readline())
        decisions._send(self.front, {"picker": first["id"], "answer": "A1: Review"})
        second = json.loads(self.reader.readline())
        self.assertNotEqual(first["id"], second["id"])
        decisions._send(self.front, {"picker": first["id"], "answer": "A1: Review in manager"})
        with self.assertRaisesRegex(ValueError, "Unrelated picker"):
            pending.result(timeout=2)
        self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_switch_aborts_pending_picker_and_confirmation(self):
        for phase in ("picker", "confirmation", "connected"):
            stop, trigger = socket.socketpair()
            with stop, trigger, socket.socket(socket.AF_UNIX) as host:
                future = self.pool.submit(decisions.permission, self.peer, self.root, CALL, None, stop=stop)
                question = json.loads(self.reader.readline())
                if phase != "picker":
                    decisions._send(self.front, {"picker": question["id"], "answer": "A1: Review in manager"})
                    key = json.loads(self.reader.readline())["delta"].split()[-1]
                    if phase == "connected":
                        host.connect(str(self.root / "relay/confirm" / key))
                        self.assertEqual(decisions._line(host, monotonic() + 2)["id"], key)
                trigger.sendall(b"switch")
                with self.assertRaises(coordination.SwitchInterrupted):
                    future.result(timeout=1)
            self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_worker_exit_wins_over_switch_while_picker_is_open(self):
        stop, trigger = socket.socketpair()
        with stop, trigger:
            worker = Mock()
            worker.poll.side_effect = [None, -9]  # Alive at dispatch, gone at the switch.
            trigger.sendall(b"switch")
            with self.assertRaisesRegex(WorkerFailure, "^exited$"):
                decisions.ask(self.peer, ARGS, monotonic() + 1, stop=stop, proc=worker)
            self.assertIn("picker", json.loads(self.reader.readline()))

    def fake_acp(self):
        binary = self.root / "fake-acp"
        binary.write_text(f"""#!{sys.executable}
import json, os, sys
from uuid import uuid4
sid = str(uuid4())
phase = os.environ["PHASE"]
def send(**message):
    print(json.dumps(message), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if phase == "eof":
        sys.exit(1)
    if phase == "activity" and request["method"] == "session/new":
        for owner, name in [(str(uuid4()), "wrong-chat"), (sid, "demo-command")]:
            send(method="session/update", params=dict(sessionId=owner,
                 update=dict(sessionUpdate="available_commands_update", availableCommands=[dict(name=name)])))
        send(method="session/update", params=dict(sessionId=sid,
             update=dict(sessionUpdate="agent_thought_chunk", content=dict(type="text", text="earlier thought"))))
    if request["method"] != "session/prompt":
        send(id=request["id"], result=dict(sessionId=sid))
        continue
    if phase == "activity":
        def update(kind, **kwargs):
            send(method="session/update", params=dict(sessionId=sid, update=dict(sessionUpdate=kind, **kwargs)))
        update("usage_update", used=31, size=100)
        update("agent_thought_chunk", messageId="step-1", content=dict(type="text", text="Test "))
        update("agent_thought_chunk", messageId="step-1", content=dict(type="text", text="marker"))
        update("tool_call", toolCallId="test", name="read_file", title="private", rawInput=dict(path="/private/demo.txt"),
               status="in_progress")
        update("tool_call_update", toolCallId="test", status="in_progress")
        update("tool_call_update", toolCallId="test", status="completed", rawOutput="private")
        update("session_info_update", title="Demo title")
        update("future_update", value="new information")
        update("agent_message_chunk", messageId="step-3", content=dict(type="text", text="Rea"))
        update("agent_message_chunk", messageId="step-3", content=dict(type="text", text="dy."))
        send(id=request["id"], result=dict(stopReason="end_turn"))
        continue
    ask = phase == "question" or (phase == "review" and request["params"]["prompt"][0]["text"] != "Green")
    call = dict(toolCallId="color", name="ask_question", rawInput={ARGS!r}) if ask else dict(toolCallId="test", **{CALL!r})
    send(method="session/update", params=dict(sessionId=sid, update=dict(sessionUpdate="tool_call", **call)))
    if ask:
        send(id=request["id"], result=dict(stopReason="end_turn"))
        if phase == "review":
            continue
    else:
        options = [dict(kind=k, optionId=k) for k in ("reject_once", "allow_once")]
        send(id=99, method="session/request_permission", params=dict(sessionId=sid, toolCall=call, options=options))
    answer = json.loads(sys.stdin.readline())
    if phase in ("cancelled", "denied"):
        expected = (dict(outcome="selected", optionId="reject_once") if phase == "denied"
                    else dict(outcome="cancelled"))
        assert answer["result"]["outcome"] == expected
        send(id=request["id"], result=dict(stopReason="end_turn"))
        continue
    if phase == "review" and answer["result"]["outcome"] == dict(outcome="selected", optionId="allow_once"):
        send(id=request["id"], result=dict(stopReason="end_turn"))
        continue
    sys.exit(1)
""")
        binary.chmod(0o700)
        return binary

    def test_permission_failures_explain_which_decision_stopped_the_tool(self):
        binary = self.fake_acp()
        for answer, phase, reason in (
                ("A1: Deny", "denied", "denied in chat"),
                ("A1: User Skipped", "cancelled", "skipped choice"),
                ("A1: ", "cancelled", "blank choice"),
                ("A1: private-write-in", "cancelled", "could not read"),
                ("A1: Review in manager\nA2: Deny", "cancelled", "could not read"),
                ("A1: Review in manager", "cancelled", "cancelled during manager review")):
            with self.subTest(answer=answer):
                worker = ACPWorker(self.root, idle_seconds=0)
                self.addCleanup(worker.close)
                pending = self.pool.submit(worker.run, [binary], "demo", None,
                                           {"HOME": str(self.root), "PHASE": phase}, peer=self.peer,
                                           timeout=3, chat=ChatStream(lambda text: None))
                self.send(answer)
                if reason == "could not read":
                    retry = self.send("A1: Review in manager")
                    self.assertEqual(retry["options"], ["Deny", "Review"])
                if answer == "A1: Review in manager":
                    key = json.loads(self.reader.readline())["delta"].split()[-1]
                    self.assertFalse(decisions.review(self.root, key, lambda operation: False))
                _, reply = pending.result(timeout=4)
                self.assertIn(reason, reply)
                self.assertNotIn("private-write-in", reply)
                self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_tool_activity_is_separate_from_acp_text_and_permissions(self):
        worker = ACPWorker(self.root, idle_seconds=0)
        self.addCleanup(worker.close)
        frames = []
        _, result = worker.run([self.fake_acp()], "demo", None, {"HOME": str(self.root), "PHASE": "activity"},
                               timeout=3, emit=frames.append, on_activity=frames.append)
        self.assertEqual(frames, ["File read", "Rea", "dy."])
        self.assertEqual(result, "Ready.")

    def test_chat_only_shows_live_thinking_file_name_and_reply(self):
        worker = ACPWorker(self.root, idle_seconds=0)
        self.addCleanup(worker.close)
        frames = []
        chat = ChatStream(frames.append)
        _, reply = worker.run([self.fake_acp()], "demo", None, {"HOME": str(self.root), "PHASE": "activity"},
                              timeout=3, emit=chat.emit, chat=chat)
        self.assertEqual(reply, "Ready.")
        self.assertEqual(chat.finish(reply), "")
        self.assertEqual("".join(frames), "Thinking\nTest marker\n\n· Reading demo.txt\n\nReady.")

    def test_native_thought_stream_excludes_replay_and_preserves_answer_format(self):
        worker = ACPWorker(self.root, idle_seconds=0)
        self.addCleanup(worker.close)
        frames, thoughts = [], []
        chat = ChatStream(frames.append, thought_delta=thoughts.append)
        _, reply = worker.run([self.fake_acp()], "demo", None, {"HOME": str(self.root), "PHASE": "activity"},
                              timeout=3, emit=chat.emit, chat=chat)
        self.assertEqual(thoughts, ["Test ", "marker"])
        self.assertEqual(reply, "Ready.")
        self.assertEqual("".join(frames) + chat.finish(reply), "· Reading demo.txt\n\nReady.")

    def test_native_thought_is_bounded_and_never_counts_as_an_answer(self):
        frames, thoughts = [], []
        chat = ChatStream(frames.append, thought_delta=thoughts.append)
        chat.thinking("x" * 8200 + "\x1b[2J")
        self.assertTrue(all(len(part) <= 4096 for part in thoughts))
        self.assertEqual("".join(thoughts), "x" * 8200 + r"\x1b[2J")
        self.assertEqual(frames, [])
        turn = Mock(saw_tool=False, tool_error=False)
        self.assertEqual(chat.finish("", interactive_turn=turn), "AGY finished without a reply.")

    def test_full_stream_includes_all_acp_updates_only_for_the_selected_session(self):
        worker = ACPWorker(self.root, idle_seconds=0)
        self.addCleanup(worker.close)
        frames = []
        chat = ChatStream(frames.append)
        _, reply = worker.run([self.fake_acp()], "demo", None, {"HOME": str(self.root), "PHASE": "activity"},
                              timeout=3, emit=chat.emit, on_update=chat.update)
        self.assertEqual(reply, "Ready.")
        self.assertEqual(chat.finish(reply), "")
        text = "".join(frames)
        self.assertNotIn("wrong-chat", text)
        self.assertEqual(text.count("Ready."), 1)
        self.assertEqual(text.count("step-1"), 1)
        self.assertEqual(text.count("step-3"), 1)
        self.assertEqual(text.count("in_progress"), 2)
        for value in ("demo-command", "usage_update", "31", "Thinking\nTest marker", "read_file", "rawInput",
                      "completed", "rawOutput", "private", "Demo title", "future_update", "new information",
                      "end_turn"):
            self.assertIn(value, text)
        self.assertLess(text.index("Test marker"), text.index("read_file"))

    def test_overnight_decisions_do_not_consume_the_active_task_limit(self):
        binary = self.fake_acp()
        worker = ACPWorker(self.root, idle_seconds=0)
        self.addCleanup(worker.close)
        notices = []
        with (patch.object(stream, "monotonic", return_value=10) as clock,
              patch.object(decisions, "monotonic", clock), socket.socket(socket.AF_UNIX) as host):
            timer = stream.TurnTimer(30, progress=ChatStream(notices.append))
            future = self.pool.submit(worker.run, [binary], "demo", None,
                                      {"HOME": str(self.root), "PHASE": "review"}, timeout=timer, peer=self.peer)
            for answer in ("Green", "Review in manager"):
                picker = json.loads(self.reader.readline())
                clock.return_value += 43200
                decisions._send(self.front, {"picker": picker["id"], "answer": "A1: " + answer})
            key = json.loads(self.reader.readline())["delta"].split()[-1]
            clock.return_value += 43200
            host.connect(str(self.root / "relay/confirm" / key))
            self.assertEqual(decisions._line(host, clock() + 2)["id"], key)
            clock.return_value += 43200
            decisions._send(host, {"allow": key})
            self.assertEqual(future.result(timeout=2)[1], "Turn complete.")
        self.assertEqual(notices, [])
        self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_switch_after_confirmation_prevents_delivery_to_the_old_worker(self):
        worker = ACPWorker(self.root)
        self.addCleanup(worker.close)
        stop, trigger = socket.socketpair()

        def confirmed(*args, **kwargs):
            trigger.sendall(b"switch")
            return "allow_once"

        with (stop, trigger, patch.object(decisions, "permission", side_effect=confirmed),
              patch.object(worker, "_respond") as respond):
            with self.assertRaises(coordination.SwitchInterrupted):
                worker.run([self.fake_acp()], "demo", None, {"HOME": str(self.root), "PHASE": "permission"},
                           timeout=3, peer=self.peer, turn=Mock(stop=stop))
            respond.assert_not_called()
            self.assertIsNone(worker.proc)

    def test_worker_exit_while_waiting_for_a_decision(self):
        binary = self.fake_acp()
        for phase in ("eof", "question", "permission", "confirmation", "connected"):
            with self.subTest(phase=phase), socket.socket(socket.AF_UNIX) as host:
                worker = ACPWorker(self.root)
                self.addCleanup(worker.close)
                future = self.pool.submit(worker.run, [binary], "private prompt", None,
                                          {"HOME": str(self.root), "PHASE": phase}, peer=self.peer)
                if phase != "eof":
                    picker = json.loads(self.reader.readline())
                    self.assertIn("picker", picker)
                    if phase in ("confirmation", "connected"):
                        decisions._send(self.front, {"picker": picker["id"], "answer": "A1: Review in manager"})
                        key = json.loads(self.reader.readline())["delta"].split()[-1]
                        if phase == "connected":
                            host.connect(str(self.root / "relay/confirm" / key))
                            self.assertEqual(decisions._line(host, monotonic() + 2)["id"], key)
                    worker.proc.kill()
                with self.assertRaisesRegex(WorkerFailure, "^exited$"):
                    future.result(timeout=2)
                self.assertIsNone(worker.proc)
                self.assertFalse(worker.take_idle_exit())
                self.assertFalse(list((self.root / "relay/confirm").glob("*")))

    def test_picker_alone_does_not_authorize(self):
        future = self.permission(timeout=.3)
        self.send("A1: Review in manager")
        self.assertIn("relay confirm", json.loads(self.reader.readline())["delta"])
        self.assertEqual(future.result(), "cancelled")
        self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_review_claims_one_live_registration_without_publishing_tool_details(self):
        with runtime.Registration(self.root).active() as reg:
            worker = ACPWorker(self.root, reg, idle_seconds=0)
            self.addCleanup(worker.close)
            turn = Mock(request=str(uuid4()), stop=None)
            pending = self.pool.submit(worker.run, [self.fake_acp()], "Green", None,
                                       {"HOME": str(self.root), "PHASE": "review"}, peer=self.peer, turn=turn)
            picker = json.loads(self.reader.readline())
            before, = runtime.workers(self.root)
            self.assertEqual(before["phase"], "permission")
            self.assertNotIn("confirmation_id", before)
            self.assertFalse(list((self.root / "relay/confirm").glob("*")))
            decisions._send(self.front, {"picker": picker["id"], "answer": "A1: Review in manager"})
            notice = json.loads(self.reader.readline())["delta"]
            self.assertEqual(picker["picker"]["questions"][0]["options"], ["Deny", "Review in manager"])
            self.assertIn("Paused", notice)
            self.assertIn("Press **7**", notice)
            self.assertIn("Relay > Approvals", notice)
            waiting, = runtime.workers(self.root)
            key = waiting["confirmation_id"]
            self.assertEqual(waiting["phase"], "confirmation")
            self.assertEqual(key, notice.split()[-1])
            self.assertNotIn(key, (picker["id"], turn.request))
            self.assertEqual(datetime.fromisoformat(waiting["confirmation_at"]).tzinfo, timezone.utc)
            for private in ("demo", "preview", "Green"):
                self.assertNotIn(private, reg.info.read_text())

            def choose(operation):
                self.assertEqual(json.loads(operation), {"tool": CALL["name"], "arguments": CALL["rawInput"]})
                claimed, = runtime.workers(self.root)
                self.assertEqual(claimed["phase"], "review")
                self.assertNotIn("confirmation_id", claimed)
                self.assertNotIn("confirmation_at", claimed)
                with self.assertRaisesRegex(ValueError, "No matching"):
                    decisions.review(self.root, key, lambda _: self.fail("Second reviewer claimed the request"))
                return True

            self.assertTrue(decisions.review(self.root, key, choose))
            self.assertEqual(pending.result(timeout=3)[1], "Turn complete.")
            self.assertEqual(runtime.workers(self.root), [])
            with self.assertRaisesRegex(ValueError, "No matching"):
                decisions.review(self.root, key, choose)

    def test_only_explicit_true_allows_an_operation(self):
        for value in (False, None, 1, "ALLOW"):
            with self.subTest(value=value):
                pending = self.pool.submit(decisions.permission, self.peer, self.root, CALL, monotonic() + 3)
                self.send("A1: Review in manager")
                key = json.loads(self.reader.readline())["delta"].split()[-1]
                self.assertFalse(decisions.review(self.root, key, lambda _: value))
                self.assertEqual(pending.result(timeout=2), "cancelled")

    def test_review_rejects_mismatched_or_unprintable_requests_before_display(self):
        # Exercise the client with a synthetic listener, no backend worker.
        key = str(uuid4())
        directory = self.root / "relay/confirm"
        directory.mkdir(parents=True)

        def serve(listener, message):
            client, _ = listener.accept()
            with client:
                client.settimeout(2)
                decisions._send(client, message)
                return client.recv(100)

        choose = Mock(return_value=True)
        with socket.socket(socket.AF_UNIX) as listener:
            with decisions._address(directory, key) as address:
                listener.bind(address)
            listener.settimeout(2)
            listener.listen(1)
            for request in ({"id": str(uuid4()), "operation": "wrong request"},
                            {"id": key, "operation": "preview\x1b[2J"},
                            {"id": key, "operation": "a" * 3501},
                            {"id": key, "operation": ""}):
                pending = self.pool.submit(serve, listener, request)
                with self.assertRaisesRegex(ValueError, "Unexpected permission"):
                    decisions.review(self.root, key, choose)
                self.assertEqual(pending.result(timeout=3), b"")
        choose.assert_not_called()

    def test_noninteractive_cli_cannot_claim_a_pending_review(self):
        with patch.object(sys.stdin, "isatty", return_value=False), patch.object(decisions, "review") as review:
            with self.assertRaisesRegex(ValueError, "human terminal"):
                decisions.confirm(self.root, str(uuid4()))
            review.assert_not_called()

    def test_switch_during_review_invalidates_even_an_explicit_allow(self):
        stop, trigger = socket.socketpair()
        with stop, trigger:
            pending = self.pool.submit(decisions.permission, self.peer, self.root, CALL, None, stop=stop)
            self.send("A1: Review in manager")
            key = json.loads(self.reader.readline())["delta"].split()[-1]

            def choose(operation):
                trigger.sendall(b"switch")
                with self.assertRaises(coordination.SwitchInterrupted):
                    pending.result(timeout=2)
                return True

            with self.assertRaisesRegex(ValueError, "No matching"):
                decisions.review(self.root, key, choose)

    def test_host_confirmation_is_single_use(self):
        future = self.permission()
        self.send("A1: Review in manager")
        key = json.loads(self.reader.readline())["delta"].split()[-1]
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True), \
                patch("builtins.input", return_value="ALLOW"), patch("builtins.print"):
            self.assertTrue(decisions.confirm(self.root, key))
            self.assertEqual(future.result(), "allow_once")
            with self.assertRaises(ValueError):
                decisions.confirm(self.root, key)

    def test_cli_opt_in(self):
        from agy_cli_manager import cli
        argv = ["agy-cli-manager", "--root", str(self.root), "relay", "run", "--decisions", "--failover"]
        with patch("sys.argv", argv), patch("agy_cli_manager.relay.server.main", return_value=0) as start:
            self.assertEqual(cli.main(), 0)
            start.assert_called_once_with([], root=self.root, decisions=True, failover=True)
