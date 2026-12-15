"""Exercise the real relay and Bubblewrap with an offline, disposable frontend."""
from contextlib import closing
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4

from agy_cli_manager import manager
from agy_cli_manager.relay import isolation, runtime, sessions

SRC = str(Path(isolation.__file__).resolve().parents[2])

LAUNCH = """
import os
from pathlib import Path
from agy_cli_manager.relay import server

run = server._run_frontend
def record_socket(cmd, hosts):
    path = cmd[cmd.index("/app/relay.sock") - 1]
    Path(f"socket-{os.getpid()}").write_text(str(path))
    return run(cmd, hosts)

server._run_frontend = record_socket
raise SystemExit(server.main([], root=Path.cwd() / "manager"))
"""

# Both processes inherit stdout. The second starts a new session so stopping
# just the launcher's process group cannot make the pipe reach EOF.
FRONTEND = """#!/usr/bin/python3
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(30)"],
                 start_new_session=True)
time.sleep(30)
"""

CHAT = r"""#!/usr/bin/python3
from http.client import HTTPConnection
import json, os, sys
from urllib.parse import urlsplit
from uuid import uuid4

if "GOOGLE_GEMINI_BASE_URL" not in os.environ:
    # Disposable host worker. The parent test interrupts it mid-turn.
    import time
    prompt = sys.stdin.readline()
    print(json.dumps({"event": "init", "conversation_id": str(uuid4())}), flush=True)
    with open("received", "a") as marker:
        marker.write("once" if "hello" in prompt else "unexpected")
    time.sleep(15)
    sys.exit(1)

url = urlsplit(os.environ["GOOGLE_GEMINI_BASE_URL"])
assert url.hostname == "127.0.0.1"
conversation = str(uuid4())
history = []
print("ready", flush=True)
for line in sys.stdin:
    if line == "/quit\n":
        sys.exit(0)
    history.append({"role": "user", "parts": [{"text": f"<USER_REQUEST>\n{line}</USER_REQUEST>"}]})
    body = {"systemInstruction": {"parts": [{"text": f"Conversation ID: {conversation}"}]}, "contents": history}
    client = HTTPConnection(url.hostname, url.port, timeout=4)
    client.request("POST", "/model:streamGenerateContent", json.dumps(body),
                   {"X-Goog-Api-Key": os.environ["GEMINI_API_KEY"]})
    response = client.getresponse()
    assert response.status == 200 and response.getheader("Content-Type").startswith("text/event-stream")
    events = response.read().decode().strip().split("\n\n")
    frames = []
    for index, event in enumerate(events):
        assert event.startswith("data: ")
        reply = json.loads(event.removeprefix("data: "))["candidates"][0]
        assert reply.get("finishReason") == ("STOP" if index == len(events) - 1 else None)
        frames.append(reply["content"]["parts"][0]["text"])
    client.close()
    history.append({"role": "model", "parts": [{"text": "".join(frames)}]})
    print(json.dumps(frames), flush=True)
sys.exit(1)
"""


OWNER = """
import sqlite3, sys, time
from pathlib import Path
from agy_cli_manager import manager
from agy_cli_manager.relay import server, sessions
from agy_cli_manager.relay.acp import ACPWorker
from agy_cli_manager.relay.persistent import PersistentWorker

mode, front, request = sys.argv[1:]
root = Path.cwd()
paths = manager.build_paths(root)
manager.ensure_layout(paths)
profile = manager.account_dir(paths, 'test') / '.gemini/antigravity-cli'
profile.mkdir(parents=True)
(profile / 'antigravity-oauth-token').write_text('{"token":{"access_token":"synthetic"}}')
manager.save_state(paths, dict(active='test', accounts={'test': {'enabled': True}}, live_dir=None))
db = sqlite3.connect(root / 'sessions.sqlite')
turn = sessions.Turn(db, front, request)
worker = None
if mode != 'print':
    worker = (ACPWorker if mode == 'acp' else PersistentWorker)(root)
server.backend(root / 'worker', 'sample', None, root=root, turn=turn, persistent=worker)
print('idle', flush=True)
time.sleep(15)
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class WorkerLifetimeTests(unittest.TestCase):
    def test_worker_lifetime_without_pidfd_support(self):
        bootstrap = """
import os, sys
from agy_cli_manager.relay.lifetime import _exec_worker
if hasattr(os, "pidfd_open"):
    del os.pidfd_open
_exec_worker(os.getppid(), [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(15)"])
"""
        program = """
import subprocess, sys
subprocess.run([sys.executable, "-B", "-c", sys.argv[1]], start_new_session=True)
"""
        with subprocess.Popen([sys.executable, "-B", "-c", program, bootstrap],
                              env=dict(PYTHONPATH=SRC), stdout=subprocess.PIPE) as owner:
            try:
                self.assertTrue(select.select([owner.stdout], [], [], 5)[0])
                self.assertEqual(owner.stdout.readline(), b"ready\n")
            finally:
                owner.kill()
            owner.communicate(timeout=3)  # Worker and guard closed the inherited pipe.

    def test_dead_owner_stops_backend_group_and_preserves_the_journal(self):
        # This fake tool and worker ignore stdin closure. Only group shutdown
        # can close both writers before their independent timeouts.
        for mode in ("print", "stream", "acp", "idle"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                worker = root / "worker"
                worker.write_text(f"""#!{sys.executable}
import json, os, sys, time
from uuid import uuid4
pipe = os.open("alive", os.O_WRONLY)
if os.fork() == 0:
    os.write(pipe, b"1")
    time.sleep(15)
    os._exit(0)
if {mode!r} == 'idle':
    sys.stdin.readline()
    print(json.dumps(dict(event='result', result=dict(status='SUCCESS', conversation_id=str(uuid4()),
                                                      response='done'))), flush=True)
time.sleep(15)
""")
                worker.chmod(0o700)
                os.mkfifo(root / "alive")
                env = dict(HOME=tmp, PATH="/usr/bin:/bin", PYTHONPATH=SRC)
                front, request = str(uuid4()), str(uuid4())
                with (closing(os.fdopen(os.open(root / "alive", os.O_RDONLY | os.O_NONBLOCK), "rb", 0)) as alive,
                      subprocess.Popen([sys.executable, "-B", "-c", OWNER, mode, front, request],
                                       cwd=tmp, env=env, stdout=subprocess.PIPE) as owner):
                    try:
                        self.assertTrue(select.select([alive, owner.stdout], [], [], 5)[0])
                        self.assertEqual(alive.read(1), b"1")
                        if mode == "idle":
                            self.assertTrue(select.select([owner.stdout], [], [], 5)[0])
                            self.assertEqual(owner.stdout.readline(), b"idle\n")
                    finally:
                        owner.kill()
                        owner.wait(timeout=3)
                    self.assertTrue(select.select([alive], [], [], 3)[0], "Worker or tool outlived its relay")
                    self.assertEqual(alive.read(1), b"")
                rows = sessions.list_sessions(root / "sessions.sqlite")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["completed_turns"], int(mode == "idle"))
                self.assertEqual(rows[0]["pending_request"], None if mode == "idle" else request)


@unittest.skipUnless(sys.platform.startswith("linux") and Path("/usr/bin/bwrap").is_file(),
                     "Linux with Bubblewrap required")
class RelayCrashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Check namespace availability separately so a relay startup failure
        # cannot be mistaken for a restricted CI host.
        probe = isolation.sandbox_command("/usr/bin/true", ()) + ["--", "/app/agy"]
        result = subprocess.run(probe, capture_output=True, timeout=10, env={"PATH": "/usr/bin:/bin"})
        if result.returncode:
            reason = result.stderr.decode(errors="replace").strip()
            if any(msg in reason.lower() for msg in
                   ("permission", "not permitted", "new namespace", "user namespaces", "--disable-userns")):
                raise unittest.SkipTest(f"Bubblewrap namespaces unavailable: {reason}")
            raise RuntimeError(f"Bubblewrap probe failed: {reason}")

    def test_banner_uses_an_empty_project_directory_and_leaves_print_mode_alone(self):
        script = """
import sys
from pathlib import Path
from agy_cli_manager.relay import server
if not sys.argv[1:]:
    server._frontend_models = lambda *a: ("demo", {"test-model": "Test"}, "test-model")
raise SystemExit(server.main(sys.argv[1:], root=Path.home() / "manager"))
"""
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            fake = Path(tmp) / "fake-agy"
            fake.write_text("""#!/usr/bin/python3
import json, os
from pathlib import Path
assert not os.listdir(".")
Path("sandbox-only").write_text("test")
print(json.dumps([os.getcwd(), os.getenv("AGY_CLI_HIDE_ACCOUNT_INFO")]))
""")
            fake.chmod(0o700)
            env = dict(HOME=tmp, PATH="/usr/bin:/bin", AGY_BINARY=str(fake), PYTHONPATH=SRC)
            for name, flags in (("Test project", []), ("unsafe\nfolder", []), ("Print", ["-p", "test"])):
                project = Path(tmp) / name
                project.mkdir()
                (project / "host-only").write_text("private")
                result = subprocess.run([sys.executable, "-B", "-c", script, *flags], cwd=project, env=env,
                                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = str(project) if not flags and name.isprintable() else "/work"
                self.assertEqual(json.loads(result.stdout), [expected, None if flags else "1"])
                self.assertEqual("agy-cli-manager · Local relay" in result.stderr, not flags)
                self.assertEqual("/relay usage" in result.stderr, not flags)
                self.assertEqual(list(project.iterdir()), [project / "host-only"])
                if not name.isprintable():
                    self.assertIn(repr(str(project)), result.stderr)
                    self.assertNotIn(name, result.stderr)

    def launch(self, tmp, script):
        fake = Path(tmp) / "fake-agy"
        if not fake.exists():
            fake.write_text(script)
            fake.chmod(0o700)
        env = dict(HOME=tmp, PATH="/usr/bin:/bin", AGY_BINARY=str(fake), PYTHONPATH=SRC)
        launcher = subprocess.Popen([sys.executable, "-B", "-c", LAUNCH], cwd=tmp, env=env,
                                    start_new_session=True, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(launcher.__exit__, None, None, None)
        self.addCleanup(launcher.kill)
        self.assertTrue(select.select([launcher.stdout], [], [], 10)[0], "Frontend startup timed out")
        if launcher.stdout.readline() != b"ready\n":
            self.fail(f"Frontend startup failed: {launcher.communicate(timeout=5)[1]!r}")
        channel = Path((Path(tmp) / f"socket-{launcher.pid}").read_text())
        self.assertTrue(channel.is_socket())
        self.assertTrue((channel.parent / "frontend").is_dir())
        return launcher, channel

    def wait_for_relay(self, tmp, launcher, channel, previous=None):
        running, = (Path(tmp) / "manager/relay").glob("*/running")
        info = channel.stat()
        deadline = time.monotonic() + 5
        while True:
            for item in runtime.registrations(running.parent):
                pid = item["relay_pid"]
                if pid != previous and item["frontend_socket"] == [info.st_dev, info.st_ino]:
                    self.assertIn(f"PPid:\t{launcher.pid}", Path(f"/proc/{pid}/status").read_text().splitlines())
                    return pid
            self.assertLess(time.monotonic(), deadline, "No live relay on the frontend socket")
            time.sleep(.01)

    def reply(self, launcher, prompt=None):
        if prompt is not None:
            launcher.stdin.write((prompt + "\n").encode())
            launcher.stdin.flush()
        self.assertTrue(select.select([launcher.stdout], [], [], 5)[0], "No frontend reply")
        line = launcher.stdout.readline()
        self.assertTrue(line, "Frontend exited before replying")
        return json.loads(line)

    def test_idle_relay_restarts_on_same_socket_and_preserves_choices(self):
        for sig in (signal.SIGKILL, signal.SIGTERM):
            with self.subTest(signal=sig), tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                launcher, channel = self.launch(tmp, CHAT)
                pid = self.wait_for_relay(tmp, launcher, channel)
                self.assertIn("high", self.reply(launcher, "/relay effort high")[0])
                socket = channel.stat()
                os.kill(pid, sig)
                self.wait_for_relay(tmp, launcher, channel, previous=pid)
                self.assertTrue(os.path.samestat(socket, channel.stat()))

                notice, setup = self.reply(launcher, "hello")
                self.assertIn("Relay restarted", notice)
                self.assertIn("has no saved accounts", setup)
                choice, = self.reply(launcher, "/relay effort")
                self.assertIn("high", choice)
                self.assertIsNone(launcher.poll())
                self.assertTrue((channel.parent / "frontend").is_dir())
                _, stderr = launcher.communicate(input=b"/quit\n", timeout=5)
                self.assertEqual(launcher.returncode, 0, stderr)
                self.assertFalse(channel.parent.exists())

    def test_second_crash_within_30_seconds_leaves_frontend_offline(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            launcher, channel = self.launch(tmp, CHAT)
            socket = channel.stat()
            running, = (Path(tmp) / "manager/relay").glob("*/running")
            first = self.wait_for_relay(tmp, launcher, channel)
            os.kill(first, signal.SIGKILL)
            second = self.wait_for_relay(tmp, launcher, channel, previous=first)
            # Exercise the restart limit, not a failed replacement startup.
            notice, selected = self.reply(launcher, "/relay effort high")
            self.assertIn("Relay restarted", notice)
            self.assertIn("high", selected)
            os.kill(second, signal.SIGKILL)
            # Wait for the launcher to take over the inherited listener.
            deadline = time.monotonic() + 5
            while Path(f"/proc/{second}").exists():
                self.assertLess(time.monotonic(), deadline, "Failed replacement was not reaped")
                time.sleep(.01)
            for prompt in ("hello", "/relay restart extra", "continue"):
                offline, = self.reply(launcher, prompt)
                self.assertIn("Relay is not running", offline)
                self.assertIn("stayed local", offline)
                self.assertIn("/relay restart", offline)
                self.assertEqual(runtime.registrations(running.parent), [])

            restarted, = self.reply(launcher, "/relay restart")
            self.assertIn("Relay restarted", restarted)
            self.assertIn("new prompt", restarted)
            third = self.wait_for_relay(tmp, launcher, channel, previous=second)
            self.assertNotIn(third, (first, second))
            self.assertTrue(os.path.samestat(socket, channel.stat()))
            self.assertEqual(runtime.workers(running.parent), [])
            choice, = self.reply(launcher, "/relay effort")
            self.assertIn("high", choice)
            setup, = self.reply(launcher, "hello")
            self.assertIn("has no saved accounts", setup)
            self.assertFalse((Path(tmp) / "received").exists())
            self.assertIsNone(launcher.poll())
            _, stderr = launcher.communicate(input=b"/quit\n", timeout=5)
            self.assertEqual(launcher.returncode, 0, stderr)
            self.assertFalse(channel.parent.exists())

    def test_relay_death_during_generation_preserves_pending_request(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            paths = manager.build_paths(root / "manager")
            manager.ensure_layout(paths)
            profile = manager.account_dir(paths, "test") / ".gemini/antigravity-cli"
            profile.mkdir(parents=True)
            (profile / "antigravity-oauth-token").write_text('{"token":{"access_token":"synthetic"}}')
            manager.save_state(paths, dict(active="test", accounts={"test": {"enabled": True}}, live_dir=None))
            launcher, channel = self.launch(tmp, CHAT)
            launcher.stdin.write(b"hello\n")
            launcher.stdin.flush()
            deadline = time.monotonic() + 5
            marker = root / "received"
            while not marker.exists() or not marker.stat().st_size:
                self.assertLess(time.monotonic(), deadline, "Backend did not receive prompt")
                time.sleep(.01)
            running, = (paths.root / "relay").glob("*/running")
            registration, = runtime.registrations(running.parent)
            request = registration["worker"]["request"]
            os.kill(registration["relay_pid"], signal.SIGKILL)
            reply = "".join(self.reply(launcher))
            self.assertIn("Relay connection lost", reply)
            self.assertIn("may be incomplete", reply)
            self.assertNotIn("stayed local", reply)
            self.wait_for_relay(tmp, launcher, channel, previous=registration["relay_pid"])
            # Same text, new turn with the prior frontend history. The pending
            # request must block it even though the request ID has changed.
            notice, blocked = self.reply(launcher, "hello")
            self.assertIn("Relay restarted", notice)
            self.assertIn("previous turn has an uncertain outcome", blocked)
            self.assertIn(request, blocked)
            self.assertIsNone(launcher.poll())
            _, stderr = launcher.communicate(input=b"/quit\n", timeout=5)
            self.assertEqual(launcher.returncode, 0, stderr)
            self.assertEqual(marker.read_text(), "once")
            row, = sessions.list_sessions(running.parent / "sessions.sqlite")
            self.assertEqual(row["pending_request"], request)
            self.assertEqual(row["completed_turns"], 0)

    def test_another_frontend_in_the_same_workspace_can_still_quit_normally(self):
        script = """#!/usr/bin/python3
import sys
print("ready", flush=True)
sys.exit(0 if sys.stdin.buffer.read(1) == b"x" else 1)
"""
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            first, left = self.launch(tmp, script)
            second, right = self.launch(tmp, script)
            first.kill()
            first.communicate(timeout=5)
            self.assertFalse(left.parent.exists())
            self.assertTrue(right.is_socket())
            self.assertIsNone(second.poll())
            _, stderr = second.communicate(input=b"x", timeout=5)
            self.assertEqual(second.returncode, 0)
            self.assertNotIn(b"relay sessions", stderr)
            self.assertFalse(right.parent.exists())

    def test_launcher_death_removes_frontend_and_private_files(self):
        for sig in (signal.SIGKILL, signal.SIGTERM):
            with self.subTest(signal=sig), tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                launcher, channel = self.launch(tmp, FRONTEND)
                launcher.send_signal(sig)
                # EOF must come from both frontend processes and the cleanup helper.
                _, stderr = launcher.communicate(timeout=8)
                self.assertFalse(channel.parent.exists())
                self.assertIn(b"chat closed because the relay launcher stopped", stderr)
                self.assertIn(b"relay sessions", stderr)

    def test_frontend_failure_explains_the_exit_in_the_terminal(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            launcher, channel = self.launch(tmp, """#!/usr/bin/python3
import sys
print("ready", flush=True)
sys.stdin.readline()
sys.exit(2)
""")
            _, stderr = launcher.communicate(input=b"fail\n", timeout=5)
            self.assertEqual(launcher.returncode, 2)
            self.assertIn(b"chat window closed unexpectedly", stderr)
            self.assertIn(b"relay sessions", stderr)
            self.assertIn(b"relay run", stderr)
            self.assertFalse(channel.parent.exists())
