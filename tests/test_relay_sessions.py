from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import unittest
from uuid import uuid4

from agy_cli_manager.manager import build_paths
from agy_cli_manager.relay import server
from agy_cli_manager.relay.display import ChatStream
from agy_cli_manager.relay.sessions import Turn, TurnBlocked, acknowledge, list_sessions
from agy_cli_manager.relay.stream import response
from agy_cli_manager.relay.translator import encode_reply


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = build_paths(Path(tmp.name))
        self.database = self.paths.root / "sessions.sqlite"
        self.front, self.back, self.request = [str(uuid4()) for _ in range(3)]

    def test_unsupported_images_never_start_a_turn(self):
        acp = server.ACPWorker(self.paths.root)
        with closing(sqlite3.connect(self.database)) as db:
            turn = Turn(db, self.front, self.request)
            for worker, prompt, reason in [(None, "image", "--decisions"), (acp, "/compact", "--decisions"),
                                           (acp, "image", "Invalid image")]:
                with self.assertRaisesRegex(server.AccountError, reason):
                    server.backend("unused", prompt, None, root=self.paths.root, turn=turn,
                                   images=[{"uri": "file:///demo"}], persistent=worker)
                self.assertFalse(turn.started)
                self.assertIsNone(acp.proc)

    def test_legacy_session_upgrade_and_duplicate_rejection(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE sessions (front TEXT PRIMARY KEY, back TEXT)")
            db.execute("INSERT INTO sessions VALUES (?,?)", (self.front, self.back))
        self.assertIsNone(list_sessions(self.database)[0]["checkpoint_at"])
        with closing(sqlite3.connect(self.database)) as db:
            with self.assertRaises(TurnBlocked):
                Turn(db, self.front, self.request).begin("a")
            turn = Turn(db, self.front, self.request, resumed=True)
            turn.begin("a")
            turn.complete(self.back)
            with self.assertRaisesRegex(TurnBlocked, "already received"):
                Turn(db, self.front, self.request, resumed=True).begin("a")
            with self.assertRaisesRegex(TurnBlocked, "Switch back"):
                Turn(db, self.front, str(uuid4()), resumed=True).begin("b")
            second = Turn(db, self.front, str(uuid4()), resumed=True)
            second.begin("b", shared=True)
            second.complete(self.back)
        row, = list_sessions(self.database)
        self.assertEqual(row["completed_turns"], 2)
        self.assertEqual(row["account"], "b")
        self.assertIsNotNone(row["checkpoint_at"])

    def test_uncertain_turn_survives_restart_until_acknowledged(self):
        with closing(sqlite3.connect(self.database)) as db:
            turn = Turn(db, self.front, str(uuid4()))
            turn.begin("a")
            turn.complete(self.back)
            second = Turn(db, self.front, self.request, resumed=True)
            second.begin("a")
        row, = list_sessions(self.database)
        self.assertEqual(row["pending_request"], self.request)
        self.assertEqual(row["completed_turns"], 1)
        with closing(sqlite3.connect(self.database)) as db:
            with self.assertRaisesRegex(TurnBlocked, "acknowledge"):
                Turn(db, self.front, str(uuid4()), resumed=True).begin("a")
        acknowledge(self.paths, self.database, self.request)
        with self.assertRaises(ValueError):
            acknowledge(self.paths, self.database, self.request)
        with closing(sqlite3.connect(self.database)) as db:
            with self.assertRaisesRegex(TurnBlocked, "already received"):
                Turn(db, self.front, self.request, resumed=True).begin("a")
            next_turn = Turn(db, self.front, str(uuid4()), resumed=True)
            next_turn.begin("a")
            next_turn.complete(self.back)
        self.assertEqual(list_sessions(self.database)[0]["completed_turns"], 2)

    def test_failed_first_turn_keeps_id_without_creating_mapping(self):
        with closing(sqlite3.connect(self.database)) as db:
            turn = Turn(db, self.front, self.request)
            turn.begin("a")
            turn.initialized(self.back)
            with self.assertRaises(ValueError):
                turn.complete(str(uuid4()))
            self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
        self.assertEqual(list_sessions(self.database)[0]["conversation_id"], self.back)
        acknowledge(self.paths, self.database, self.request)
        self.assertEqual(list_sessions(self.database), [])

    def test_stale_mapping_refused(self):
        with closing(sqlite3.connect(self.database)) as db:
            turn = Turn(db, self.front, self.request)
            turn.begin("a")
            turn.complete(self.back)
            with db:
                db.execute("UPDATE sessions SET back=?", (str(uuid4()),))
            with self.assertRaisesRegex(TurnBlocked, "changed"):
                Turn(db, self.front, str(uuid4()), resumed=True).begin("a")


class StreamingTests(unittest.TestCase):
    def test_live_actions_pair_interleaved_results_and_never_print_arguments(self):
        sid = str(uuid4())
        frames = []
        chat = ChatStream(frames.append)

        def tool(key, state, **info):
            return dict(event="step_update", step_update=dict(
                conversation_id=sid, step_type="tool", step_index=key, state=state, tool_info=info))

        def records():
            yield tool(1, "ACTIVE", name="read_file", parameters={"Path": "/private/demo.py"})
            self.assertEqual(frames, ["· Reading demo.py"])
            yield tool(1, "DONE", output="11 lines, 540 bytes")
            yield tool(1, "DONE", output="11 lines, 540 bytes")
            yield tool(2, "ACTIVE", name="run_command", parameters={"CommandLine": "git diff -- private"})
            yield tool(3, "ACTIVE", name="search_web", parameters={"query": "private"})
            yield tool(2, "ERROR", error="private")
            yield tool(3, "DONE", output="private")
            yield tool(4, "DONE", name="run_command", parameters={"CommandLine": "python3 -m pytest private"})
            yield tool(5, "DONE", name="read_file", output="13 lines, 123 bytes\nprivate")
            yield dict(event="result", result=dict(status="SUCCESS", conversation_id=sid, response="Done."))

        _, reply = response(records(), sid, chat=chat, progress=chat)
        self.assertEqual("".join(frames) + chat.finish(reply),
                         "· Reading demo.py · 11 lines\n· Git diff\n· Searching the web\n"
                         "· Git diff · failed\n· Searching the web · done\n· Tests · done\n"
                         "· File read · done\n\nDone.")

    def test_chat_shows_a_single_file_read_and_the_reply(self):
        sid = str(uuid4())
        events = [dict(event="init", conversation_id=sid,
                       init=dict(tools=["read_file", "run_command"], cwd="/demo"))]

        def step(kind, index, state, **fields):
            update = dict(step_type=kind, step_index=index, state=state, conversation_id=sid, **fields)
            events.append(dict(event="step_update", step_update=update))

        step("user_input", 0, "DONE")
        step("agent_response", 1, "DONE", duration_seconds=5, usage=dict(input_tokens=150))
        params = dict(Path="/demo/project/AGENTS.md")
        step("tool", 2, "ACTIVE", tool_name="read_file", tool_info=dict(parameters=params))
        step("tool", 2, "DONE", tool_name="read_file", tool_info=dict(parameters=params, output="private"))
        step("agent_response", 3, "ACTIVE", text_delta="Summary.")
        step("agent_response", 3, "DONE", text_delta="Summary.", usage=dict(total_tokens=210))
        events.append(dict(event="result", result=dict(status="SUCCESS", conversation_id=sid,
                           response="Summary.", duration_seconds=10, num_turns=1)))
        frames = []
        chat = ChatStream(frames.append)
        _, reply = response(events, None, emit=chat.emit, chat=chat)
        self.assertEqual(frames, ["· Reading AGENTS.md\n", "\nSummary."])
        self.assertEqual(reply, "Summary.")
        self.assertEqual(chat.finish(reply), "")

    def test_backend_paragraph_break_does_not_add_blank_lines_after_a_tool(self):
        for chunks in (["\n", "\nDone."], ["\n\nDone."], []):
            with self.subTest(chunks=chunks):
                frames = []
                chat = ChatStream(frames.append)
                chat.activity("Reading demo.txt")
                for chunk in chunks:
                    chat.emit(chunk)
                self.assertEqual("".join(frames) + chat.finish("\n\nDone."), "· Reading demo.txt\n\nDone.")

    def test_chat_hides_untrusted_arguments_and_reports_failures_once(self):
        sid = str(uuid4())

        def tool(index, name, params, state="ACTIVE", owner=sid):
            return dict(event="step_update", step_update=dict(
                step_index=index, step_type="tool", state=state, conversation_id=owner,
                tool_name=name, tool_info=dict(parameters=params, output="private")))

        events = [tool(0, "read_file", dict(Path="unrelated"), owner=str(uuid4())),
                  tool(1, "write_to_file", dict(TargetFile=r"C:\demo\notes.txt")),
                  tool(1, "write_to_file", None, "ERROR"), tool(1, "write_to_file", None, "ERROR"),
                  tool(2, "run_command", dict(Path="private", CommandLine="private")),
                  tool(3, "private", dict(Path="private")),
                  tool(4, "ask_question", dict(Path="private")),
                  tool(5, "read_file", dict(path="/demo/title\n\x1b[2J")),
                  tool(6, "read_file", dict(path="x" * 100)),
                  tool(7, "read_file", ["private"]),
                  dict(event="result", result=dict(status="SUCCESS", conversation_id=sid, response="Done."))]
        frames = []
        chat = ChatStream(frames.append)
        _, reply = response(events, sid, chat=chat)
        self.assertEqual("".join(frames) + chat.finish(reply),
                         "· Writing notes.txt\n· Writing notes.txt failed\n· Shell command\n· Backend tool\n"
                         "· File read\n· File read\n· File read\n\nDone.")

    def test_full_stream_shows_unknown_updates_and_large_results_as_inert_text(self):
        sid = str(uuid4())
        payload = "demo-" * 2500
        events = [
            dict(event="init", conversation_id=sid),
            dict(event="extra", values=["one", "two"]),
            dict(event="step_update", step_update=dict(step_type="tool", step_index=1, state="ACTIVE",
                 conversation_id=str(uuid4()), tool_name="wrong-chat")),
            dict(event="step_update", step_update=dict(step_type="tool", step_index=2, state="DONE",
                 conversation_id=sid, tool_name="custom", tool_info=dict(output=payload))),
            dict(event="step_update", step_update=dict(step_type="future", conversation_id=sid,
                 text_delta="\x1b[2J\u202e", functionCall=dict(name="run_command"))),
            dict(event="result", result=dict(status="SUCCESS", usage=dict(input_tokens=31),
                                             conversation_id=sid, response="OK")),
        ]
        frames = []
        chat = ChatStream(frames.append)
        self.assertEqual(response(events, None, emit=chat.emit, on_update=chat.update), (sid, "OK"))
        self.assertTrue(all(len(frame) <= 4096 for frame in frames))
        text = "".join(frames)
        self.assertNotIn("wrong-chat", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\u202e", text)
        for part in ("one", "two", payload, "custom", "future", "run_command", "input_tokens"):
            self.assertIn(part, text)
        for frame in frames:
            parts = json.loads(encode_reply(frame, final=False)[6:])["candidates"][0]["content"]["parts"]
            self.assertEqual(parts, [{"text": frame}])
        self.assertEqual(chat.finish("OK").strip(), "OK")

    def test_only_public_activity_labels_for_the_current_turn(self):
        sid = str(uuid4())

        def tool(index, name, state, conversation=sid):
            step = dict(step_index=index, step_type="tool", state=state, conversation_id=conversation,
                        tool_name=name, tool_info={"parameters": {"path": "private"}, "output": "private"},
                        text_delta="private")
            return dict(event="step_update", step_update=step)

        events = [tool(1, "read_file", "ACTIVE", str(uuid4())), tool(2, "search_web", "ACTIVE"),
                  tool(2, "search_web", "ACTIVE"), tool(2, "search_web", "DONE"),
                  tool(3, "search_web", "ACTIVE"), tool(4, "ask_question", "ACTIVE"),
                  tool(5, "private", "ACTIVE"), tool(5, "private", "ERROR"), tool(5, "private", "ERROR"),
                  tool(6, "run_command", "DONE"),
                  dict(event="result", result=dict(status="SUCCESS", conversation_id=sid, response="done"))]
        labels, text = [], []
        self.assertEqual(response(events, sid, emit=text.append, on_activity=labels.append), (sid, "done"))
        self.assertEqual(labels, ["Web search", "Web search", "Backend tool", "Backend tool failed", "Shell command"])
        self.assertEqual(text, [])

    def test_filter_internal_events_and_finish_once(self):
        sid = str(uuid4())
        events = [{"event": "init", "conversation_id": sid}]
        for kind, state, text in [("thinking", "ACTIVE", "private"), ("agent_response", "ACTIVE", "one"),
                                  ("agent_response", "ACTIVE", "two"), ("agent_response", "DONE", "onetwo")]:
            events.append({"event": "step_update", "step_update": dict(
                step_type=kind, state=state, conversation_id=sid, text_delta=text)})
        events.append({"event": "result", "result": dict(status="SUCCESS", conversation_id=sid, response="onetwo")})
        chunks = []
        self.assertEqual(response(events, None, emit=chunks.append), (sid, "onetwo"))
        self.assertEqual(chunks, ["one", "two"])
        frames = [encode_reply(chunk, final=False) for chunk in chunks] + [encode_reply("")]
        self.assertEqual(sum("finishReason" in json.loads(frame[6:])["candidates"][0] for frame in frames), 1)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            response(events + events[-1:], None)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
    def test_disconnect_cancels_worker_before_delayed_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "done"
            sid = str(uuid4())
            step = dict(step_type="agent_response", state="ACTIVE", conversation_id=sid, text_delta="hello")
            program = f"""
import json,time
print(json.dumps(dict(event='step_update',step_update={step!r})),flush=True)
time.sleep(2)
open({str(marker)!r},'w').close()
"""
            reader, writer = socket.socketpair()
            with reader, writer, self.assertRaises(ConnectionAbortedError):
                server.execute_worker([sys.executable, "-c", program], "test", sid, {}, timeout=4,
                                      peer=reader, emit=lambda text: writer.close())
            self.assertFalse(marker.exists())


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class RuntimeTests(unittest.TestCase):
    def test_live_counts_and_stale_registration(self):
        from agy_cli_manager.relay import runtime
        with tempfile.TemporaryDirectory() as tmp:
            paths = build_paths(Path(tmp))
            workspace = server.workspace_dir(paths.root)
            reg = runtime.Registration(workspace, failover=True)
            tools = runtime.Registration(workspace, failover=True, continuation_mode="tools")
            off = runtime.Registration(workspace, failover=True, continuation_mode="off")
            with reg.active(), tools.active(), off.active(), runtime.Registration(workspace).active():
                with reg.worker(1234, "sample"):
                    status = runtime.status(paths, workspace)
                    self.assertEqual(status["frontends"], 4)
                    self.assertEqual(status["workers"], 1)
                    self.assertEqual(status["busy_workers"], 1)
                    self.assertEqual(status["idle_workers"], 0)
                    self.assertEqual(status["failover_frontends"], 3)
                    self.assertEqual(status["tool_continuation_frontends"], 1)
                    self.assertEqual(status["text_continuation_frontends"], 1)
                self.assertEqual(runtime.workers(workspace), [])
            reg.slot.touch()
            reg.publish()
            self.assertEqual(runtime.registrations(workspace), [])
