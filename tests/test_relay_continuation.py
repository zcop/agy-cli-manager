"""Fail closed unless the triggering turn and saved AGY trajectory agree."""
from contextlib import closing
from pathlib import Path
import shutil
import socket
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from uuid import uuid4

from agy_cli_manager.relay import continuation, coordination, quota, stream
from agy_cli_manager.relay.history import CONVERSATIONS
from agy_cli_manager.relay.sessions import Turn, TurnBlocked


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.sid = str(uuid4())
        self.request = str(uuid4())
        self.path = self.home / CONVERSATIONS / (self.sid + ".db")
        self.path.parent.mkdir(parents=True)
        self.state = dict(active="b", shared_conversations=str(self.path.parent), switch_runtime=dict(
            trigger="relay", status="ready", reason="quota", active="b", previous_active="a", request_id=self.request))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type, status, step_payload)")
            db.execute("INSERT INTO steps VALUES (0,15,3,NULL)")
        self.cp = continuation.checkpoint(self.home, self.sid)
        self.turn = Turn(sqlite3.connect(":memory:"), str(uuid4()), self.request, resumed=True)
        self.addCleanup(self.turn.db.close)
        with self.turn.db as db:
            db.execute("INSERT INTO sessions VALUES (?,?)", (self.turn.front, self.sid))
        self.turn.begin("a", shared=True)
        self.turn.checkpoint = self.cp

    def observe(self, *kinds, response=""):
        records = [dict(event="step_update", step_update=dict(conversation_id=self.sid,
                        step_index=i, state="DONE", step_type=kind)) for i, kind in enumerate(kinds, 1)]
        records.append(dict(event="result", result=dict(status="ERROR", conversation_id=self.sid,
                            response=response, error="Individual quota reached")))
        with self.assertRaisesRegex(quota.WorkerFailure, "quota"):
            stream.response(records, self.sid, self.turn)
        return self.turn.checkpoint.eligible(self.state, "a", self.request)

    def test_only_this_automatic_switch(self):
        self.assertTrue(self.observe("user_input", "error_message"))
        for key, value in [("trigger", "manual"), ("reason", "operator"), ("status", "switching"),
                           ("active", "c"), ("previous_active", "c"), ("request_id", str(uuid4()))]:
            state = dict(self.state, switch_runtime=dict(self.state["switch_runtime"], **{key: value}))
            self.assertFalse(self.cp.eligible(state, "a", self.request))
        for change in (dict(pending_relay_switch={"target": "b"}), dict(shared_conversations=None), dict(active="a")):
            self.assertFalse(self.cp.eligible(dict(self.state, **change), "a", self.request))

    def test_threshold_requires_interruption_by_that_immediate_switch(self):
        switch = dict(self.state["switch_runtime"], reason="threshold", trigger="relay-threshold")
        state = dict(self.state, switch_runtime=switch)
        self.step(self.cp, 1, "user_input")
        self.assertTrue(self.cp.eligible(state, "a", self.request, interrupted=True))
        for change in (dict(trigger="relay-graceful"), dict(reason="manual"), dict(status="switching"),
                       dict(previous_active="c"), dict(request_id=str(uuid4()))):
            other = dict(state, switch_runtime={**switch, **change})
            self.assertFalse(self.cp.eligible(other, "a", self.request, interrupted=True))
        self.turn.checkpoint = continuation.checkpoint(self.home, self.sid)
        self.assertTrue(self.observe("user_input", "error_message"))
        self.assertFalse(self.turn.checkpoint.eligible(state, "a", self.request))

    def test_unsupported_or_incomplete_turns(self):
        for extra in ["tool_call", "agent_response", "ask_question", "unknown", "user_input"]:
            self.turn.checkpoint = continuation.checkpoint(self.home, self.sid)
            self.assertFalse(self.observe("user_input", extra, "error_message"))
        self.turn.checkpoint = continuation.checkpoint(self.home, self.sid)
        self.assertFalse(self.observe("user_input", "error_message", response="partial"))
        self.turn.checkpoint = continuation.checkpoint(self.home, self.sid)
        self.assertFalse(self.observe("error_message"))

    def test_unexpected_event_or_partial_output_prevents_continuation(self):
        for change in (dict(text_delta="partial"), dict(step_index=4), dict(state="ACTIVE"),
                       dict(conversation_id=str(uuid4()))):
            cp = continuation.checkpoint(self.home, self.sid)
            step = dict(step_index=1, conversation_id=self.sid, state="DONE", step_type="user_input")
            cp.observe(dict(event="step_update", step_update={**step, **change}))
            self.assertTrue(cp.unsafe)
        self.cp.observe(dict(event="unknown"))
        self.assertFalse(self.observe("user_input", "error_message"))

    def test_exact_saved_steps_and_prompt(self):
        self.assertTrue(self.observe("user_input", "system_message", "error_message"))
        self.assertFalse(self.cp.saved(self.home, "test"))
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.executemany("INSERT INTO steps VALUES (?,?,3,?)",
                               [(1, 14, b"\x12\x04test"), (2, 101, None), (3, 17, None)])
            self.assertTrue(self.cp.saved(self.home, "test"))
            self.assertFalse(self.cp.saved(self.home, "tes"))
            self.assertFalse(self.cp.saved(self.home / "other", "test"))
            with db:
                db.execute("INSERT INTO steps VALUES (4,15,3,NULL)")
            self.assertFalse(self.cp.saved(self.home, "test"))

    def test_transfer_keeps_original_request_pending_and_cannot_repeat(self):
        self.turn.transfer("a", "b")
        self.assertIsNone(self.turn.checkpoint)
        with self.assertRaises(TurnBlocked):
            self.turn.transfer("a", "b")
        with self.assertRaises(TurnBlocked):
            self.turn.check_pending()
        self.assertEqual(self.turn.db.execute("SELECT account,request,completed FROM turns").fetchall(),
                         [("b", self.request, None)])

    def test_interruption_requires_saved_input_and_same_database(self):
        self.assertFalse(self.cp.eligible(self.state, "a", self.request, interrupted=True))
        self.cp.observe(dict(event="step_update", step_update=dict(
            conversation_id=self.sid, step_index=1, step_type="user_input", state="DONE")))
        self.assertTrue(self.cp.eligible(self.state, "a", self.request, interrupted=True))
        self.assertFalse(self.cp.eligible(self.state, "a", self.request))
        self.assertFalse(self.cp.eligible(self.state, "a", str(uuid4()), interrupted=True))
        self.assertFalse(self.cp.saved(self.home, "task"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO steps VALUES (1,14,3,?)", (b"\x12\x04task",))
        self.assertTrue(self.cp.saved(self.home, "task"))
        replacement = self.path.with_suffix(".new")
        shutil.copyfile(self.path, replacement)
        replacement.replace(self.path)
        self.assertFalse(self.cp.saved(self.home, "task"))

    def step(self, cp, index, kind, state="DONE", **fields):
        step = dict(conversation_id=self.sid, step_index=index, step_type=kind, state=state)
        if kind == "tool":
            name = fields.get("tool_name", "call_mcp_tool")
            step.update(tool_name=name, tool_info={"name": name})
        cp.observe(dict(event="step_update", step_update={**step, **fields}))

    def tool_chat(self, mode="tools"):
        cp = continuation.checkpoint(self.home, self.sid, mode=mode)
        self.step(cp, 1, "user_input")
        self.step(cp, 2, "system_message")
        self.step(cp, 3, "agent_response")
        return cp

    def test_tool_interruption_requires_matching_active_or_completed_step(self):
        cp = self.tool_chat()
        self.assertFalse(cp.eligible(self.state, "a", self.request, interrupted=True))
        self.step(cp, 4, "tool", "ACTIVE")
        self.assertTrue(cp.eligible(self.state, "a", self.request, interrupted=True))
        self.assertFalse(cp.eligible(self.state, "a", self.request))
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.executemany("INSERT INTO steps VALUES (?,?,?,?)", [
                    (1, 14, 3, b"\x12\x04task"), (2, 101, 3, None), (3, 15, 3, None), (4, 132, 2, None)])
            self.assertTrue(cp.saved(self.home, "task"))
            self.assertFalse(cp.saved(self.home, "another"))
            with db:
                db.execute("UPDATE steps SET status=3 WHERE idx=4")
            self.assertFalse(cp.saved(self.home, "task"))
            self.step(cp, 4, "tool")
            self.assertTrue(cp.eligible(self.state, "a", self.request, interrupted=True))
            self.assertTrue(cp.saved(self.home, "task"))
            with db:
                db.execute("INSERT INTO steps VALUES (5,15,3,NULL)")
            self.assertFalse(cp.saved(self.home, "task"))

    def test_earlier_tool_error_must_be_followed_by_new_work(self):
        cp = self.tool_chat()
        self.step(cp, 4, "tool", "ACTIVE")
        self.step(cp, 4, "tool", "ERROR")
        self.assertFalse(cp.eligible(self.state, "a", self.request, interrupted=True))
        self.step(cp, 5, "agent_response")
        self.assertFalse(cp.eligible(self.state, "a", self.request, interrupted=True))
        self.step(cp, 6, "tool", "ACTIVE")
        self.assertTrue(cp.eligible(self.state, "a", self.request, interrupted=True))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany("INSERT INTO steps VALUES (?,?,?,?)", [
                (1, 14, 3, b"\x12\x04task"), (2, 101, 3, None), (3, 15, 3, None),
                (4, 132, 7, None), (5, 15, 3, None), (6, 132, 2, None)])
        self.assertTrue(cp.saved(self.home, "task"))

    def test_tools_mode_still_blocks_ambiguous_or_interactive_output(self):
        for fields in ({"tool_name": "ask_question"}, {"tool_name": "request_permission"},
                       {"tool_name": None}, {"tool_info": {"name": "another"}},
                       {"state": "WAITING"}, {"text_delta": "partial"}):
            with self.subTest(fields=fields):
                cp = self.tool_chat()
                self.step(cp, 4, "tool", **{"state": "ACTIVE", **fields})
                self.assertTrue(cp.unsafe)
        for args, fields in [((4, "tool"), {"tool_name": "different"}), ((5, "tool"), {}),
                             ((4, "tool", "ACTIVE"), {}), ((5, "error_message"), {}),
                             ((5, "agent_response"), {"text_delta": "partial"})]:
            with self.subTest(args=args, fields=fields):
                cp = self.tool_chat()
                self.step(cp, 4, "tool", "ACTIVE")
                self.step(cp, *args, **fields)
                self.assertFalse(cp.eligible(self.state, "a", self.request, interrupted=True))
                self.assertTrue(cp.unsafe)

    def test_tool_mode_requires_explicit_opt_in_and_confirmed_switch(self):
        self.assertIsNone(continuation.checkpoint(self.home, self.sid, mode="off"))
        self.assertTrue(self.tool_chat("text").unsafe)
        cp = self.tool_chat()
        self.step(cp, 4, "tool", "ACTIVE")
        self.step(cp, 4, "tool")
        self.step(cp, 5, "error_message")
        self.assertFalse(cp.eligible(self.state, "a", self.request))
        cp.observe(dict(event="result", result=dict(status="ERROR", conversation_id=self.sid, response="")))
        self.assertTrue(cp.eligible(self.state, "a", self.request))
        self.assertFalse(cp.eligible(self.state, "a", str(uuid4())))
        self.assertFalse(cp.eligible(self.state, "a", self.request, interrupted=True))
        manual = dict(self.state, switch_runtime=dict(self.state["switch_runtime"], reason="manual"))
        self.assertFalse(cp.eligible(manual, "a", self.request))

    def test_switch_cannot_resume_a_dead_worker_when_a_tool_holds_stdout_open(self):
        stop, trigger = socket.socketpair()
        stdout, tool = socket.socketpair()
        with stop, trigger, stdout, tool:
            trigger.sendall(b"switch")
            dead = SimpleNamespace(stdout=stdout, poll=lambda: -9)
            with self.assertRaisesRegex(quota.WorkerFailure, "^exited$"):
                next(stream.events(dead, 1, stop=stop))
            live = SimpleNamespace(stdout=stdout, poll=lambda: None)
            with self.assertRaises(coordination.SwitchInterrupted):
                next(stream.events(live, 1, stop=stop))

    def test_disconnect_or_pending_output_wins_over_switch(self):
        peer, frontend = socket.socketpair()
        stop, trigger = socket.socketpair()
        stdout, worker = socket.socketpair()
        with peer, frontend, stop, trigger, stdout, worker:
            trigger.sendall(b"switch")
            worker.sendall(b"partial")
            with self.assertRaisesRegex(ConnectionAbortedError, "Ambiguous"):
                next(stream.events(SimpleNamespace(stdout=stdout), 1, peer, stop=stop))
            frontend.shutdown(socket.SHUT_WR)
            with self.assertRaisesRegex(ConnectionAbortedError, "disconnected"):
                next(stream.events(SimpleNamespace(stdout=stdout), 1, peer, stop=stop))
