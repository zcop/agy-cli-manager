from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_cli_manager import manager
from agy_cli_manager.relay import runtime, server, sessions
from agy_cli_manager.relay.persistent import PersistentWorker, retire_idle
from agy_cli_manager.relay.quota import WorkerFailure


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class PersistentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as listener:
            try:
                listener.bind(tmp + "/probe")
                listener.listen(1)
            except PermissionError:
                raise unittest.SkipTest("Local Unix socket listeners denied by sandbox")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / ("deep" * 30)
        self.paths = manager.build_paths(self.root)
        manager.ensure_layout(self.paths)
        self.binary = self.root / "worker"
        self.binary.write_text(f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
from uuid import uuid4
if sys.argv[1:] == ["models"]:
    print((Path.home() / "models.tsv").read_text(), end="")
    sys.exit(0)
if "STALL" in os.environ:
    time.sleep(15)
sid = sys.argv[sys.argv.index("--conversation")+1] if "--conversation" in sys.argv else str(uuid4())
print(json.dumps(dict(event="init", conversation_id=sid)), flush=True)
for line in sys.stdin:
    prompt = json.loads(line)["message"]["content"]
    if "COUNT_PATH" in os.environ:
        with open(os.environ["COUNT_PATH"], "ab") as counter:
            counter.write(b".")
    if prompt in ("exit", "exit-private-marker"):
        sys.exit(1)
    if prompt == "hang":
        time.sleep(15)
    if prompt in ("progress", "empty", "whitespace", "failed-tool", "silent-tool", "streamed", "thinking"):
        def step(kind, index, state, **kw):
            update = dict(step_type=kind, step_index=index, state=state, conversation_id=sid, **kw)
            print(json.dumps(dict(event="step_update", step_update=update)), flush=True)
        if prompt != "progress":
            if prompt == "thinking":
                step("thinking", 1, "ACTIVE", text_delta="Blue sample.")
                step("agent_response", 2, "DONE", text_delta="Ready.")
            if prompt == "streamed":
                step("agent_response", 1, "DONE", text_delta="Already delivered.")
            if prompt in ("silent-tool", "failed-tool"):
                step("tool", 2, "ACTIVE", tool_name="read_file")
                step("tool", 2, "ERROR" if prompt == "failed-tool" else "DONE", tool_name="read_file")
            if prompt == "whitespace":
                step("agent_response", 1, "DONE", text_delta=" \\n")
            print(json.dumps(dict(event="result", result=dict(status="SUCCESS", conversation_id=sid,
                  response=" \\n" if prompt == "whitespace" else ""))), flush=True)
            continue
        step("agent_response", 1, "DONE", text_delta="Checking.\\n")
        step("tool", 2, "ACTIVE", tool_name="read_file", tool_info=dict(parameters=dict(Path="/private/demo.txt")))
        while not (Path(__file__).parent / "proceed").exists():
            time.sleep(.01)
        step("tool", 2, "DONE", tool_name="read_file", tool_info=dict(output="private"))
        step("agent_response", 3, "ACTIVE", text_delta="Ready.")
        step("agent_response", 3, "DONE", text_delta="\\n")
        print(json.dumps(dict(event="result", result=dict(status="SUCCESS", conversation_id=sid,
            response="Checking.\\nReady.\\n"))), flush=True)
        continue
    if prompt == "fail":
        print(json.dumps(dict(event="result",result=dict(status="ERROR",error="weekly quota reached"))),flush=True)
        continue
    if prompt == "wrong":
        sid = str(uuid4())
    if prompt == "selected-model":
        prompt = sys.argv[sys.argv.index("--model") + 1]
    print(json.dumps(dict(event="result",result=dict(status="SUCCESS",conversation_id=sid,
        response=str(os.getpid())+" "+prompt))),flush=True)
""")
        self.binary.chmod(0o700)
        self.env = {"HOME": str(self.root)}
        self.worker = self.make_worker()

    def make_worker(self, idle=60):
        worker = PersistentWorker(self.root, idle_seconds=idle)
        self.addCleanup(worker.close)
        return worker

    def send(self, prompt, sid=None, *, worker=None, env=None, **kwargs):
        return server.worker_turn(self.binary, prompt, sid, env or self.env,
                                  persistent=worker or self.worker, **kwargs)

    def test_reuse_large_prompt_and_restart_boundaries(self):
        sid, reply = self.send("start")
        pid = self.worker.proc.pid
        self.assertEqual(reply, f"{pid} start")
        prompt = "漢\n" * 26000
        self.assertEqual(self.send(prompt, sid), (sid, f"{pid} " + prompt))
        previous = self.worker.proc
        self.send("model", sid, choices={"model": "gemini-test"})
        self.assertIsNotNone(previous.poll())
        previous = self.worker.proc
        self.send("proxy", sid, env=dict(self.env, HTTPS_PROXY="http://localhost:1234"))
        self.assertIsNotNone(previous.poll())
        new, _ = self.send("new")
        self.assertNotEqual(sid, new)
        self.assertEqual(self.send("return", sid)[0], sid)

    def test_credential_replacement_restarts_worker(self):
        sid, _ = self.send("start")
        proc = self.worker.proc
        token = self.root / ".gemini/antigravity-cli/antigravity-oauth-token"
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text("changed")
        self.assertEqual(self.send("next", sid)[0], sid)
        self.assertIsNotNone(proc.poll())

    def test_saved_permission_edits_restart_before_next_turn(self):
        settings = self.root / ".gemini/antigravity-cli/settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        sid, _ = self.send("start")
        for rule in ("allow", "deny", None):
            old = self.worker.proc
            if rule:
                settings.write_text(json.dumps({"permissions": {rule: ["mcp(review/review_only)"]}}))
            else:
                settings.unlink()
            self.assertEqual(self.send("next", sid)[0], sid)
            self.assertIsNotNone(old.poll())
            current = self.worker.proc
            config = json.loads(settings.read_text()) if rule else {}
            settings.write_text(json.dumps(dict(config, modelProvider="gemini"), indent=2))
            self.send("same settings", sid)
            self.assertIs(self.worker.proc, current)

    def test_unavailable_control_socket_preserves_reply(self):
        with patch.object(socket.socket, "bind", side_effect=PermissionError):
            sid, reply = self.send("once")
        self.assertTrue(reply.endswith(" once"))
        self.assertIsNone(self.worker.proc)
        self.assertEqual(self.send("next", sid)[0], sid)

    def test_launcher_defaults_and_opt_out(self):
        with patch.object(server, "resolve_agy_binary", return_value=str(self.binary)), \
                patch.object(server, "run") as launch:
            for args, options, expected in [([], {}, 300), (["-p", "hello"], {}, 0),
                                            (["-print=hello"], {}, 0),
                                            ([], {"worker_idle_seconds": 0}, 0),
                                            ([], {"worker_idle_seconds": 45}, 45)]:
                server.main(args, root=self.root, **options)
                self.assertEqual(launch.call_args.args[-1].idle_seconds, expected)
            with self.assertRaises(ValueError):
                server.main([], root=self.root, worker_idle_seconds=-1)

    def test_same_chat_moves_between_frontends(self):
        other = self.make_worker()
        sid, _ = self.send("start")
        proc = self.worker.proc
        self.send("second", sid, worker=other)
        self.assertIsNotNone(proc.poll())
        self.assertIsNone(self.worker.proc)
        self.assertTrue(other.proc)
        self.assertEqual(self.send("back", sid)[0], sid)
        self.assertIsNone(other.proc)

    def test_switch_reaps_all_before_profile_change(self):
        other = self.make_worker()
        self.send("one")
        self.send("two", worker=other)
        procs = [self.worker.proc, other.proc]
        state = {"accounts": {}, "active": "a", "credential_backend": "file", "live_dir": None}
        for name in ("a", "b"):
            state["accounts"][name] = {"enabled": True}
            folder = manager.account_dir(self.paths, name) / ".gemini/antigravity-cli"
            folder.mkdir(parents=True)
            (folder / "antigravity-oauth-token").write_text(json.dumps({"token": {"access_token": name}}))
        manager.save_state(self.paths, state)
        original = manager._copy_account_profile

        def verify(*args):
            self.assertTrue(all(proc.poll() is not None for proc in procs))
            return original(*args)

        with patch.object(manager, "_copy_account_profile", side_effect=verify) as copied:
            manager.switch_account(self.paths, "b")
            copied.assert_called_once()
        self.assertEqual(manager.load_state(self.paths)["active"], "b")
        self.assertEqual(list((self.root / "relay/idle").iterdir()), [])

    def test_idle_expiry_and_feature_disable(self):
        worker = self.make_worker(.1)
        sid, _ = self.send("idle", worker=worker)
        worker.thread.join(3)
        self.assertIsNone(worker.proc)
        self.assertFalse(worker.take_idle_exit())
        self.send("resume", sid, worker=worker)
        manager.update_features(self.paths, {"relay": False})
        self.assertIsNone(worker.proc)
        self.assertFalse(worker.take_idle_exit())

    def test_unexpected_idle_exit_restarts_on_next_prompt_and_reports_once(self):
        calls = self.root / "calls"
        env = dict(self.env, COUNT_PATH=str(calls))
        sid, _ = self.send("start", env=env)
        old = self.worker.proc
        old.kill()
        self.worker.thread.join(3)
        self.assertIsNone(self.worker.proc)
        self.assertEqual(calls.read_bytes(), b".")
        resumed, reply = self.send("next", sid, env=env)
        self.assertEqual((resumed, reply), (sid, f"{self.worker.proc.pid} next"))
        self.assertIsNot(self.worker.proc, old)
        self.assertTrue(self.worker.take_idle_exit())
        self.assertFalse(self.worker.take_idle_exit())
        self.assertEqual(calls.read_bytes(), b"..")
        retire_idle(self.root, sid)
        self.assertFalse(self.worker.take_idle_exit())

    def test_busy_exit_is_distinct_from_quota_and_never_replayed(self):
        calls = self.root / "calls"
        env = dict(self.env, COUNT_PATH=str(calls))
        sid, _ = self.send("start", env=env)
        with self.assertRaises(WorkerFailure) as failure:
            self.send("exit-private-marker", sid, env=env)
        self.assertEqual(str(failure.exception), "exited")
        self.assertIsNone(self.worker.proc)
        self.assertFalse(self.worker.take_idle_exit())
        self.assertEqual(calls.read_bytes(), b"..")
        with self.assertRaisesRegex(WorkerFailure, "^quota$"):
            self.send("fail", sid, env=env)
        self.assertFalse(self.worker.take_idle_exit())
        self.assertEqual(calls.read_bytes(), b"...")

    def relay_setup(self):
        profile = manager.account_dir(self.paths, "test") / ".gemini/antigravity-cli"
        profile.mkdir(parents=True, exist_ok=True)
        (profile / "antigravity-oauth-token").write_text('{"token":{"access_token":"synthetic"}}')
        manager.save_state(self.paths, dict(active="test", accounts={"test": {"enabled": True}}, live_dir=None))
        state = server.workspace_dir(self.root)
        path = str(self.root.parent / "relay.sock")
        worker = server.ManagedWorker(self.binary, self.root, idle_seconds=60)

        def ask(prompt, request=None, *, sid=None, selection=None):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(path)
                message = [sid or str(uuid4()), prompt, request or str(uuid4())]
                if selection is not None:
                    message.append(selection)
                client.sendall(json.dumps(message).encode() + b"\n")
                with client.makefile("rb") as stream:
                    return [json.loads(line) for line in stream]

        config = dict(path=path, aliases={}, choices={}, show_notices=True, initial_titles=None)
        return profile, state, worker, config, ask

    def test_relay_child_routes_only_live_permissions_to_the_host_terminal(self):
        from agy_cli_manager.relay import local_terminal, review_dialog

        _, _, worker, config, ask = self.relay_setup()
        worker.decisions = True
        self.binary.write_text(f"""#!{sys.executable}
import json, sys
from uuid import uuid4
sid = str(uuid4())
def send(**data):
    print(json.dumps(data), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req["method"] != "session/prompt":
        send(id=req["id"], result=dict(sessionId=sid))
        continue
    call = dict(toolCallId="call", name="demo", rawInput=dict(file="private.txt"))
    send(method="session/update", params=dict(sessionId=sid, update=dict(sessionUpdate="tool_call", **call)))
    options = [dict(kind=k, optionId=k) for k in ("reject_once", "allow_once")]
    send(method="session/request_permission", id=55,
         params=dict(sessionId=sid, toolCall=call, options=options))
    answer = json.loads(sys.stdin.readline())["result"]["outcome"]
    text = answer.get("optionId", answer["outcome"])
    send(method="session/update", params=dict(sessionId=sid, update=dict(
         sessionUpdate="agent_message_chunk", content=dict(type="text", text=text))))
    send(id=req["id"], result=dict(stopReason="end_turn"))
""")
        host, relay = socket.socketpair(type=socket.SOCK_SEQPACKET)
        config["review_fd"] = relay.fileno()
        # Exercise the real launcher/relay fd boundary without driving any terminal.
        terminal = local_terminal.Terminal.__new__(local_terminal.Terminal)
        terminal.receiver = host
        terminal.resize = Mock()
        frontend = Mock()
        frontend.poll.return_value = None
        with (host, relay, closing(server._relay_hosts(self.root, worker, **config)) as hosts,
              ThreadPoolExecutor(1) as pool, patch.object(local_terminal, "_foreground", return_value=True),
              patch.object(local_terminal.termios, "tcflush"), patch.object(local_terminal.tty, "setraw"),
              patch.object(review_dialog, "choose", side_effect=[True, False]) as choose):
            proc = next(hosts)
            for expected in ("allow_once", "cancelled"):
                terminal.pending = b"unrelated typeahead"
                future = pool.submit(ask, "demo")
                self.assertTrue(select.select([host], [], [], 3)[0])
                self.assertFalse(future.done())
                terminal._review(frontend)
                self.assertEqual(terminal.pending, b"")
                self.assertIn("private.txt", choose.call_args.args[0])
                frames = future.result(timeout=3)
                if expected == "cancelled":
                    self.assertIn("Relay restarted", frames.pop(0)["delta"])
                self.assertEqual(frames, [{"delta": expected}, {"final": ""}])
                if expected == "allow_once":
                    proc.kill()
                    proc.wait(timeout=3)
                    proc = next(hosts)
            self.assertEqual(choose.call_count, 2)
            self.assertFalse(list((self.root / "relay/confirm").glob("*")))

    def test_launcher_follow_up_joins_the_running_backend_turn(self):
        from agy_cli_manager.relay import follow_up_dialog, local_terminal

        _, state, worker, config, ask = self.relay_setup()
        worker.decisions = True
        worker.follow_up = "immediate"
        self.binary.write_text(f"""#!{sys.executable}
import json, sys
from uuid import uuid4
sid = str(uuid4())
def send(**data):
    print(json.dumps(data), flush=True)
for line in sys.stdin:
    first = json.loads(line)
    if first["method"] != "session/prompt":
        send(id=first["id"], result=dict(sessionId=sid))
        continue
    second = json.loads(sys.stdin.readline())
    assert second["method"] == "session/prompt"
    assert first["params"]["sessionId"] == second["params"]["sessionId"] == sid
    send(id=first["id"], result=dict(stopReason="end_turn"))
    text = " + ".join(req["params"]["prompt"][0]["text"] for req in (first, second))
    send(method="session/update", params=dict(sessionId=sid, update=dict(
        sessionUpdate="agent_message_chunk", content=dict(type="text", text=text))))
    send(id=second["id"], result=dict(stopReason="end_turn"))
""")
        host, relay = socket.socketpair(type=socket.SOCK_SEQPACKET)
        config["review_fd"] = relay.fileno()
        terminal = local_terminal.Terminal.__new__(local_terminal.Terminal)
        terminal.immediate, terminal.receiver = True, host
        terminal.resize = terminal._display = Mock()
        terminal._read_output = Mock(return_value=b"")
        self.addCleanup(terminal._close_input)
        frontend = Mock()
        frontend.poll.return_value = None

        def compose(first_char, active, deliver):
            self.assertTrue(active())
            self.assertEqual(deliver(first_char + "econd"), "sent")

        with (host, relay, closing(server._relay_hosts(self.root, worker, **config)) as hosts,
              ThreadPoolExecutor(1) as pool, patch.object(local_terminal, "_foreground", return_value=True),
              patch.object(local_terminal.tty, "setraw"), patch.object(follow_up_dialog, "compose", compose)):
            next(hosts)
            future = pool.submit(ask, "first")
            self.assertTrue(select.select([host], [], [], 3)[0])
            terminal._review(frontend)
            self.assertFalse(future.done())
            terminal._compose(frontend, "s")
            self.assertEqual(future.result(timeout=3), [{"delta": "first + second"}, {"final": ""}])
            row, = sessions.list_sessions(state / "sessions.sqlite")
            self.assertEqual(row["completed_turns"], 1)
            self.assertFalse(row["pending_request"])

    def test_open_frontend_can_select_a_replacement_accounts_model(self):
        _, state, worker, config, ask = self.relay_setup()
        worker.model_ids = ("original-high",)
        worker.catalog_account = "test"
        (manager.account_dir(self.paths, "test") / "models.tsv").write_text("original-high\tOriginal (High)\n")
        replacement = manager.account_dir(self.paths, "second")
        profile = replacement / ".gemini/antigravity-cli"
        profile.mkdir(parents=True)
        (profile / "antigravity-oauth-token").write_text('{"token":{"access_token":"synthetic"}}')
        catalog = replacement / "models.tsv"
        catalog.write_text("new-low\tNew (Low)\n")
        sid = str(uuid4())

        def send(prompt):
            return ask(prompt, sid=sid, selection={"model": "original-high"})[-1]["final"]

        with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
            next(hosts)
            self.assertIn("original-high", send("/relay models"))
            saved = manager.load_state(self.paths)
            saved["accounts"]["second"] = {"enabled": True}
            saved["active"] = "second"
            manager.save_state(self.paths, saved)
            self.assertIn("does not offer", send("blocked"))
            self.assertIn("new-low", send("/relay models"))
            self.assertIn("new-low", send("/relay model new-low"))
            catalog.write_text("new-high\tNew (High)\n")
            self.assertIn("new-low", send("/relay models"))
            self.assertIn("new-high", send("/relay models refresh"))
            self.assertIn("does not offer", send("also blocked"))
            self.assertEqual(sessions.list_sessions(state / "sessions.sqlite"), [])
            self.assertIn("new-high", send("/relay model new-high"))
            self.assertTrue(send("selected-model").endswith(" new-high"))
            row, = sessions.list_sessions(state / "sessions.sqlite")
            self.assertEqual(row["completed_turns"], 1)

    def test_only_interactive_gateway_chat_sends_native_thoughts(self):
        _, _, worker, config, ask = self.relay_setup()
        worker.model_ids = ("demo-high",)
        (manager.account_dir(self.paths, "test") / "models.tsv").write_text("demo-high\tDemo (High)\n")
        for view, interactive in (("chat", True), ("full", True), ("compact", True), ("chat", False)):
            with self.subTest(view=view, interactive=interactive):
                worker.stream = view
                config["show_notices"] = interactive
                with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
                    next(hosts)
                    frames = ask("thinking", selection={"model": "demo-high"})
                Path(config["path"]).unlink()
                thoughts = [event for event in frames if "thought" in event]
                text = "".join(e.get("delta", e.get("final", "")) for e in frames if not e.get("thought"))
                if view == "chat" and interactive:
                    self.assertEqual(thoughts, [{"delta": "Blue sample.", "thought": True}])
                else:
                    self.assertEqual(thoughts, [])
                if view == "full":
                    self.assertIn("Thinking\nBlue sample.", text)
                else:
                    self.assertEqual(text, "· Thinking\n\nReady." if interactive else "Ready.")

    def test_replacement_resumes_selected_chat_only_after_new_input(self):
        profile, state, worker, config, ask = self.relay_setup()
        sid = str(uuid4())
        database = state / "sessions.sqlite"
        with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
            first = next(hosts)
            ask("/relay new", sid=sid)
            self.assertTrue(ask("first", sid=sid)[0]["final"].endswith(" first"))
            row, = sessions.list_sessions(database)
            back = row["conversation_id"]
            self.assertNotEqual(row["frontend_id"], sid)
            # Simulate the conversation saved by the real worker.
            (profile / "conversations").mkdir(exist_ok=True)
            (profile / "conversations" / (back + ".db")).touch()
            first.kill()
            first.wait(timeout=3)
            second = next(hosts)
            self.assertNotEqual(first.pid, second.pid)
            self.assertEqual(runtime.workers(state), [])
            self.assertEqual(sessions.list_sessions(database), [row])
            notice, final = ask("second", sid=sid)
            self.assertIn("Relay restarted", notice["delta"])
            self.assertTrue(final["final"].endswith(" second"), final)
            resumed, = sessions.list_sessions(database)
            self.assertEqual(resumed["conversation_id"], back)
            self.assertEqual(resumed["completed_turns"], 2)

    def test_saved_task_limit_reaches_the_relay_child_and_leaves_a_pending_turn(self):
        _, state, worker, config, ask = self.relay_setup()
        worker.task_timeout_seconds = 1
        request = str(uuid4())
        with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
            next(hosts)
            final, = ask("hang", request)
            self.assertIn("timed out", final["final"])
            self.assertIn("acknowledge " + request, final["final"])
            self.assertFalse(runtime.workers(state))
        row, = sessions.list_sessions(state / "sessions.sqlite")
        self.assertEqual(row["pending_request"], request)
        self.assertEqual(row["completed_turns"], 0)

    def test_tool_activity_reaches_the_frontend_before_completion_without_repeating_text(self):
        _, state, worker, config, _ = self.relay_setup()
        with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
            next(hosts)
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(config["path"])
                client.sendall(json.dumps([str(uuid4()), "progress", str(uuid4())]).encode() + b"\n")
                with client.makefile("rb") as stream:
                    try:
                        self.assertEqual(json.loads(stream.readline()), {"delta": "Checking.\n"})
                        self.assertEqual(json.loads(stream.readline()), {"delta": "\n· File read"})
                    finally:
                        (self.root / "proceed").touch()
                    rest = [json.loads(line) for line in stream]
                    self.assertEqual(rest, [{"delta": " · done\n"}, {"delta": "\nReady."},
                                            {"delta": "\n"}, {"final": ""}])
        row, = sessions.list_sessions(state / "sessions.sqlite")
        self.assertEqual(row["completed_turns"], 1)

    def test_chat_shows_a_short_action_line_between_reply_chunks(self):
        _, _, worker, config, ask = self.relay_setup()
        worker.stream = "chat"
        (self.root / "proceed").touch()
        with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
            next(hosts)
            frames = ask("progress")
        self.assertEqual(frames, [{"delta": "Checking.\n"}, {"delta": "\n· Reading demo.txt"},
                                  {"delta": " · done\n"},
                                  {"delta": "\nReady."}, {"delta": "\n"}, {"final": ""}])

    def test_success_without_a_reply_gives_one_local_notice_and_never_replays(self):
        for view in ("compact", "chat", "full"):
            with self.subTest(stream=view):
                _, state, worker, config, ask = self.relay_setup()
                worker.stream = view
                with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
                    next(hosts)
                    for prompt in ("empty", "whitespace", "silent-tool", "failed-tool", "streamed"):
                        frames = ask(prompt)
                        notice = frames[-1]["final"]
                        if prompt == "streamed":
                            self.assertEqual(notice, "")
                            self.assertEqual("".join(f.get("delta", "") for f in frames).count("Already delivered."), 1)
                            continue
                        self.assertEqual(notice.count("AGY finished without a reply."), 1)
                        self.assertEqual("Check what changed" in notice, prompt.endswith("-tool"))
                        self.assertEqual("A tool reported an error" in notice, prompt == "failed-tool")
                        self.assertEqual("may have needed approval" in notice, prompt == "silent-tool")
                        self.assertNotIn("denied", notice)
                Path(config["path"]).unlink()
        turns = sessions.list_sessions(state / "sessions.sqlite")
        self.assertEqual(len(turns), 15)
        self.assertTrue(all(row["completed_turns"] == 1 and not row["pending_request"] for row in turns))

    def test_structured_client_receives_only_backend_text(self):
        (self.root / "proceed").touch()
        for view in ("chat", "full"):
            with self.subTest(stream=view):
                _, _, worker, config, ask = self.relay_setup()
                worker.stream = view
                config["show_notices"] = False
                with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
                    next(hosts)
                    frames = ask("progress")
                    self.assertEqual(ask("failed-tool"), [{"final": ""}])
                Path(config["path"]).unlink()
                self.assertEqual(frames, [{"delta": "Checking.\n"}, {"delta": "Ready."},
                                          {"delta": "\n"}, {"final": ""}])

    def test_full_stream_stays_enabled_after_relay_restart(self):
        _, _, worker, config, ask = self.relay_setup()
        worker.stream = "full"
        (self.root / "proceed").touch()
        with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
            first = next(hosts)
            first.kill()
            first.wait(timeout=3)
            next(hosts)
            frames = ask("progress")
        self.assertEqual(frames[-1], {"final": ""})
        output = "".join(frame["delta"] for frame in frames[:-1])
        self.assertIn("Relay restarted", output)
        self.assertIn("read_file · ACTIVE", output)
        self.assertIn("read_file · DONE", output)
        self.assertIn('"Path": "/private/demo.txt"', output)
        self.assertIn('"output": "private"', output)
        self.assertEqual(output.count("Ready."), 1)
        self.assertNotIn("· File read", output)

    def test_replacement_preserves_intentional_stop(self):
        _, state, worker, config, ask = self.relay_setup()
        with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
            first = next(hosts)
            ask("/relay stop")
            first.kill()
            first.wait(timeout=3)
            next(hosts)
            self.assertTrue(runtime.registrations(state)[0]["stopped"])
            self.assertIn("stayed local", ask("discarded")[-1]["final"])
            self.assertEqual(runtime.workers(state), [])
            ask("/relay restart")
            self.assertTrue(ask("fresh")[0]["final"].endswith(" fresh"))

    def test_relay_does_not_restart_from_invalid_routes_or_when_disabled(self):
        for disabled in (False, True):
            with self.subTest(disabled=disabled):
                _, state, worker, config, _ = self.relay_setup()
                with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
                    first = next(hosts)
                    first.kill()
                    first.wait(timeout=3)
                    if disabled:
                        manager.update_features(self.paths, {"relay": False})
                    else:
                        Path(config["path"]).with_name("routes.json").write_text("{}")
                    offline = next(hosts)
                    self.assertIsInstance(offline, socket.socket)
                    self.assertIs(next(hosts), offline)  # Manual attempts use the same checks.
                    self.assertEqual(runtime.registrations(state), [])
                    if disabled:
                        manager.update_features(self.paths, {"relay": True})
                        self.assertIsNone(next(hosts).poll())
                        self.assertEqual(runtime.workers(state), [])
                Path(config["path"]).unlink()

    def test_manual_restart_does_not_acknowledge_or_continue_a_crashed_task(self):
        profile, state, worker, config, ask = self.relay_setup()
        worker.failover = True
        database = state / "sessions.sqlite"
        sid, request = str(uuid4()), str(uuid4())
        with closing(server._relay_hosts(self.root, worker, **config)) as hosts:
            first = next(hosts)
            self.assertTrue(ask("first", sid=sid)[0]["final"].endswith(" first"))
            row, = sessions.list_sessions(database)
            back = row["conversation_id"]
            (profile / "conversations").mkdir(exist_ok=True)
            (profile / "conversations" / (back + ".db")).touch()
            self.assertTrue(ask("exit-private-marker", request, sid=sid)[0]["backend_exit"])
            first.kill()
            first.wait(timeout=3)
            second = next(hosts)
            second.kill()
            second.wait(timeout=3)
            offline = next(hosts)
            self.assertIsInstance(offline, socket.socket)
            with ThreadPoolExecutor(1) as pool:
                reply = pool.submit(ask, "/relay restart", sid=sid)
                restored = server._offline_request(offline, hosts)
                self.assertIn("Relay restarted", reply.result(timeout=5)[0]["final"])
            self.assertIsNone(restored.poll())
            self.assertEqual(runtime.workers(state), [])
            self.assertIn("acknowledge " + request, ask("another", sid=sid)[0]["final"])
            sessions.acknowledge(self.paths, database, request)
            self.assertEqual(runtime.workers(state), [])
            self.assertEqual(sessions.list_sessions(database)[0]["completed_turns"], 1)
            self.assertTrue(ask("continue", sid=sid)[0]["final"].endswith(" continue"))
            resumed, = sessions.list_sessions(database)
            self.assertEqual(resumed["conversation_id"], back)
            self.assertEqual(resumed["completed_turns"], 2)

    def test_relay_reports_idle_and_busy_exits_and_keeps_serving(self):
        _, state, worker, config, ask = self.relay_setup()
        with server._relay_process(self.root, worker, **config) as proc:
            self.assertTrue(ask("first")[0]["final"].endswith(" first"))
            idle, = runtime.workers(state)
            self.assertEqual(idle["state"], "idle")
            os.kill(idle["pid"], signal.SIGKILL)
            deadline = time.monotonic() + 4
            while runtime.workers(state):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            notice, help_reply = ask("/relay help")
            self.assertIn("unexpectedly while idle", notice["delta"])
            self.assertEqual(ask("/relay help"), [help_reply])

            request = str(uuid4())
            failure, = ask("exit-private-marker", request)
            self.assertTrue(failure["backend_exit"])
            self.assertIn("Backend AGY stopped unexpectedly", failure["final"])
            self.assertIn("relay acknowledge " + request, failure["final"])
            self.assertNotIn("private-marker", failure["final"])
            self.assertEqual(ask("/relay help"), [help_reply])
            self.assertIsNone(proc.poll())
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(runtime.registrations(state), [])
        rows = sessions.list_sessions(state / "sessions.sqlite")
        self.assertEqual([row["pending_request"] for row in rows if row["pending_request"]], [request])

    def test_cancel_busy_worker_by_request_only(self):
        request = str(uuid4())
        with runtime.Registration(self.root).active() as registration, ThreadPoolExecutor(1) as pool:
            self.worker.registration = registration
            reader, writer = socket.socketpair()
            with reader, writer, registration.cancellable(request, reader):
                turn = Mock(request=request, stop=None, checkpoint=None)
                turn.initialized.side_effect = lambda sid: runtime.cancel(self.root, request)
                with self.assertRaises(ValueError):
                    runtime.cancel(self.root, request)
                future = pool.submit(self.send, "hang", peer=reader, turn=turn)
                with self.assertRaises(ConnectionAbortedError):
                    future.result(timeout=2)
                reader.sendall(b"review")
                self.assertEqual(writer.recv(6), b"review")
            self.assertIsNone(self.worker.proc)
            self.assertFalse(runtime.workers(self.root))
            self.assertFalse(list(registration.directory.glob("*.cancel")))
            with self.assertRaises(ValueError):
                runtime.cancel(self.root, request)

    def test_timeout_disconnect_and_uncertain_errors_stop_worker(self):
        for prompt, error in (("hang", subprocess.TimeoutExpired), ("exit", WorkerFailure),
                              ("fail", WorkerFailure), ("wrong", ValueError)):
            with self.subTest(prompt=prompt):
                sid, _ = self.send("start")
                with self.assertRaises(error):
                    self.send(prompt, sid, timeout=.3)
                self.assertIsNone(self.worker.proc)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.send("x" * 110000, env=dict(self.env, STALL="1"), timeout=.3)
        reader, writer = socket.socketpair()
        writer.close()
        with reader, self.assertRaises(ConnectionAbortedError):
            self.send("hang", peer=reader, timeout=1)
        self.assertIsNone(self.worker.proc)

    def test_frontend_exception_requires_live_registration_and_private_namespaces(self):
        entry = self.root / "process"
        app = entry / "root/app"
        app.mkdir(parents=True)
        (app / "agy").touch()
        (entry / "exe").symlink_to(app / "agy")
        (entry / "ns").mkdir()
        for name in ("mnt", "pid", "net"):
            (entry / "ns" / name).touch()
        reg = runtime.Registration(self.root / "relay/other-workspace")
        path = app / "relay.sock"
        from agy_cli_manager.relay.persistent import _address
        with socket.socket(socket.AF_UNIX) as sock, _address(app, path.name) as address:
            sock.bind(address)
            with reg.active():
                self.assertFalse(runtime.isolated_frontend(entry, self.root))
                reg.bind_frontend(path)
                self.assertTrue(runtime.isolated_frontend(entry, self.root))
                self.assertFalse(runtime.isolated_frontend(entry, self.root / "another"))
                for name in ("mnt", "pid", "net"):
                    ns = entry / "ns" / name
                    ns.unlink()
                    self.assertFalse(runtime.isolated_frontend(entry, self.root))
                    ns.symlink_to(Path("/proc/self/ns") / name)
                    self.assertFalse(runtime.isolated_frontend(entry, self.root))
                    ns.unlink()
                    ns.touch()
                reg.publish({"pid": 1234, "state": "busy"})
                self.assertTrue(runtime.isolated_frontend(entry, self.root))
                (entry / "exe").unlink()
                (entry / "exe").touch()
                self.assertFalse(runtime.isolated_frontend(entry, self.root))
                (entry / "exe").unlink()
                (entry / "exe").symlink_to(app / "agy")
            reg.slot.touch()
            reg.publish()
            self.assertFalse(runtime.isolated_frontend(entry, self.root))

    def test_stale_socket_is_recovered(self):
        self.send("start")
        path = self.root / "relay/idle"
        self.worker.close()
        with socket.socket(socket.AF_UNIX) as listener:
            from agy_cli_manager.relay.persistent import _address
            with _address(path, str(uuid4())) as address:
                listener.bind(address)
        retire_idle(self.root)
        self.assertEqual(list(path.iterdir()), [])
