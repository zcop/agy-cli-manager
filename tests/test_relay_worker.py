import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_cli_manager.relay import server, stream
from agy_cli_manager.relay.display import ChatStream


class TurnTimerTests(unittest.TestCase):
    def test_local_dialog_preserves_tool_line_but_frontend_picker_ends_it(self):
        for picker in (True, False):
            with self.subTest(picker=picker):
                frames = []
                chat = ChatStream(frames.append)
                timer = stream.TurnTimer(progress=chat)
                position = chat.action("Reading demo.txt")
                with timer.pause(picker=picker):
                    pass
                chat.action("Reading demo.txt", "done", previous=position)
                self.assertEqual("".join(frames).count("Reading demo.txt"), 2 if picker else 1)
                self.assertTrue("".join(frames).endswith("Reading demo.txt · done\n"))

    def test_silent_worker_warns_once_and_can_finish_hours_later(self):
        proc = Mock()
        proc.poll.return_value = None
        ready = [(Mock(fileobj=proc.stdout), 1)]
        with (patch.object(stream, "monotonic", return_value=0) as clock,
              patch.object(stream.selectors, "DefaultSelector") as select,
              patch.object(stream.os, "read", side_effect=[b'{"event":"step_update"}\n',
                                                         b'{"event":"result"}\n', b""])):
            ticks = iter([(240, ready), (301, []), (540, []), (890, []), (7200, ready), (7201, ready)])
            warnings = []

            def advance(wait):
                self.assertLessEqual(wait, .5)
                clock.return_value, result = next(ticks)
                return result

            select.return_value.__enter__.return_value.select.side_effect = advance
            timer = stream.TurnTimer(on_quiet=lambda: warnings.append(clock()))
            records = list(stream.events(proc, timer))
        self.assertEqual(warnings, [540])
        self.assertEqual(records, [{"event": "step_update"}, {"event": "result"}])

    def test_reminders_follow_visible_output_and_stop_at_result_even_before_eof(self):
        proc = Mock()
        proc.poll.return_value = None
        ready = [(Mock(fileobj=proc.stdout), 1)]
        with (patch.object(stream, "monotonic", return_value=0) as clock,
              patch.object(stream.selectors, "DefaultSelector") as select,
              patch.object(stream.os, "read", side_effect=[b'{"event":"metadata"}\n'] * 2 + [
                                                         b'{"event":"result"}\n', b""])):
            ticks = iter([(59, ready), (60, ready), (120, []),
                          (300, []), (301, []), (600, []), (7200, ready), (7201, []), (7202, ready)])
            warnings = []

            def advance(wait):
                self.assertLessEqual(wait, .5)
                clock.return_value, result = next(ticks)
                return result

            select.return_value.__enter__.return_value.select.side_effect = advance
            chat = ChatStream(lambda line: warnings.append((clock(), line)))
            timer = stream.TurnTimer(progress=chat)
            records = list(stream.events(proc, timer))
        self.assertEqual(warnings, [(60, "· 1m elapsed · Waiting for AGY to reply · Ctrl+C to interrupt\n")])
        self.assertEqual([event["event"] for event in records], ["metadata", "metadata", "result"])
        self.assertEqual(chat.finish("Done."), "\nDone.")

    def test_tool_status_is_private_and_never_splits_an_answer(self):
        sid = str(uuid4())
        frames = []
        chat = ChatStream(frames.append)
        with patch.object(stream, "monotonic", return_value=0) as clock:
            timer = stream.TurnTimer(progress=chat)

            def records():
                for now, state in ((12, "ACTIVE"), (33, "DONE")):
                    clock.return_value = now
                    step = dict(conversation_id=sid, step_type="tool", step_index=0, state=state,
                                tool_name="run_command", tool_info={"parameters": {"command": "private"}})
                    yield {"event": "step_update", "step_update": step}
                    timer.check_quiet()
                    clock.return_value = now + (20 if state == "ACTIVE" else 60)
                    timer.check_quiet()
                for text in ("~~~\n", "sample\n~~~"):
                    yield dict(event="step_update", step_update=dict(
                        conversation_id=sid, step_type="agent_response", state="ACTIVE", text_delta=text))
                    timer.check_quiet()
                    clock.return_value += 400
                    timer.check_quiet()
                yield dict(event="result", result=dict(status="SUCCESS", conversation_id=sid,
                                                        response="~~~\nsample\n~~~"))

            _, reply = stream.response(records(), sid, emit=chat.emit, on_activity=chat.activity, progress=chat)
        self.assertEqual("".join(frames) + chat.finish(reply), "· Shell command · done\n"
                         "· 1m 33s elapsed · Last update — Shell command · done · Ctrl+C to interrupt\n"
                         "\n~~~\nsample\n~~~")

    def test_reminders_do_not_count_as_worker_output_or_assistant_text(self):
        frames, thoughts = [], []
        chat = ChatStream(frames.append, thought_delta=thoughts.append)
        with patch.object(stream, "monotonic", return_value=0) as clock:
            timer = stream.TurnTimer(progress=chat)
            chat.thinking_started()
            chat.thinking("private")
            timer.check_quiet()
            clock.return_value = 36
            timer.check_quiet()
            clock.return_value = 3600
            timer.check_quiet()
            timer.check_quiet()
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0], "· Thinking\n")
        self.assertIn("Last update — Thinking", frames[1])
        self.assertNotIn("private", "".join(frames))
        self.assertEqual(thoughts, ["private"])
        self.assertEqual(chat.streamed, [])
        self.assertIn("without a reply", chat.finish("", interactive_turn=Mock(saw_tool=False, tool_error=False)))

    def test_user_input_pauses_but_does_not_reset_the_task_limit(self):
        frames = []
        with patch.object(stream, "monotonic", return_value=0) as clock:
            timer = stream.TurnTimer(120, progress=ChatStream(frames.append))
            clock.return_value = 50
            with timer.pause():
                clock.return_value += 43200
            clock.return_value += 59
            timer.check()
            timer.check_quiet()
            self.assertEqual(frames, [])
            clock.return_value += 10
            timer.check_quiet()
            self.assertEqual(frames, ["· 1m 59s elapsed · Waiting for AGY to reply · Ctrl+C to interrupt\n"])
            clock.return_value += 1
            with self.assertRaises(subprocess.TimeoutExpired):
                timer.check()


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class RelayWorkerTests(unittest.TestCase):
    def test_backend_cwd_env_and_literal_prompt(self):
        sid = str(uuid4())
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "agy"
            binary.write_text(f"""#!{sys.executable}
import json, os, sys
print(json.dumps({{"result": {{"status": "SUCCESS", "conversation_id": {sid!r},
    "response": json.dumps([os.getcwd(), os.environ["HOME"], sys.argv[1:]])}}}}))
""")
            binary.chmod(0o700)
            env = server.worker_environment(tmp, {"enabled": True, "url": "http://localhost:9001"})
            self.assertEqual(env["HTTP_PROXY"], env["HTTPS_PROXY"])
            self.assertEqual(env["HTTPS_PROXY"], "http://localhost:9001")
            actual, reply = server.worker_turn(binary, "/clear", sid, env)
            self.assertEqual(actual, sid)
            cwd, home, args = json.loads(reply)
            self.assertEqual(cwd, os.getcwd())
            self.assertEqual(home, tmp)
            self.assertEqual(args, ["--disable-slash-commands", "--output-format", "stream-json",
                                    "--conversation", sid, "--print=/clear"])

    def test_timeout_stops_worker_and_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "pid"
            code = """
import os, sys, time
child = os.fork()
if child:
    with open(sys.argv[1], "w") as out:
        print(os.getpid(), child, file=out)
time.sleep(15)
"""
            with self.assertRaises(subprocess.TimeoutExpired):
                server.execute_worker([sys.executable, "-c", code, str(record)], "text", None, {}, timeout=1)
            parent, child = map(int, record.read_text().split())
            self.assertFalse(Path(f"/proc/{parent}").exists())
            # An orphaned child can wait briefly for reaping by the namespace init.
            for _ in range(100):
                try:
                    if Path(f"/proc/{child}/stat").read_text().split()[2] == "Z":
                        break
                except (FileNotFoundError, ProcessLookupError):
                    # Reaping before open gives ENOENT, during read gives ESRCH.
                    break
                time.sleep(0.01)
            else:
                self.fail("Worker child survived timeout")

    def test_timeout_reply_does_not_include_prompt(self):
        with patch.object(server, "manager_lock"), patch.object(server, "active_profile", return_value=("/tmp", {})), \
                patch.object(server, "worker_turn", side_effect=subprocess.TimeoutExpired(["private"], 1)):
            with self.assertRaisesRegex(server.AccountError, "timed out") as exc:
                server.backend("agy", "private", None)
            self.assertNotIn("private", str(exc.exception))

    def test_worker_rejects_wrong_session_and_failed_exit(self):
        wrong = json.dumps({"result": {"status": "SUCCESS", "conversation_id": str(uuid4()), "response": "ok"}})
        for code in (f"print({wrong!r})", "raise SystemExit(1)"):
            with self.assertRaises(ValueError):
                server.execute_worker([sys.executable, "-c", code], "text", str(uuid4()), {})
