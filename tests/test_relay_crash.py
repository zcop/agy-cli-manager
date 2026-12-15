"""Exercise the real relay and Bubblewrap with an offline, disposable frontend."""
from contextlib import closing, redirect_stderr
import io
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from uuid import uuid4

from agy_cli_manager.relay import isolation, server, sessions

SRC = str(Path(isolation.__file__).resolve().parents[2])

LAUNCH = """
import os
from pathlib import Path
from agy_cli_manager.relay import server

bind = server.Registration.bind_frontend
def record_socket(self, path):
    bind(self, path)
    Path(f"socket-{os.getpid()}").write_text(str(path))

server.Registration.bind_frontend = record_socket
raise SystemExit(server.main([], root=Path.cwd() / "manager"))
"""

# Both processes inherit stdout. The second starts a new session so stopping
# just the relay's process group cannot make the pipe reach EOF.
FRONTEND = """#!/usr/bin/python3
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(30)"],
                 start_new_session=True)
time.sleep(30)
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

    def test_unexpected_request_loop_exit_closes_the_frontend(self):
        ready = threading.Event()

        class StoppedRelay:
            def serve_forever(self):
                ready.set()

        with redirect_stderr(io.StringIO()) as err:
            code = server._run_frontend(StoppedRelay(), [sys.executable, "-c", "import time; time.sleep(10)"])
        self.assertTrue(ready.is_set())
        self.assertEqual(code, 1)
        self.assertIn("relay sessions", err.getvalue())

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

    def launch(self, tmp, script):
        fake = Path(tmp) / "fake-agy"
        if not fake.exists():
            fake.write_text(script)
            fake.chmod(0o700)
        env = dict(HOME=tmp, PATH="/usr/bin:/bin", AGY_BINARY=str(fake), PYTHONPATH=SRC)
        relay = subprocess.Popen([sys.executable, "-B", "-c", LAUNCH], cwd=tmp, env=env,
                                 start_new_session=True, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(relay.__exit__, None, None, None)
        self.addCleanup(relay.kill)
        self.assertTrue(select.select([relay.stdout], [], [], 10)[0], "Frontend startup timed out")
        if relay.stdout.readline() != b"ready\n":
            self.fail(f"Frontend startup failed: {relay.communicate(timeout=5)[1]!r}")
        channel = Path((Path(tmp) / f"socket-{relay.pid}").read_text())
        self.assertTrue(channel.is_socket())
        self.assertTrue((channel.parent / "frontend").is_dir())
        return relay, channel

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

    def test_relay_death_removes_frontend_and_private_files(self):
        for sig in (signal.SIGKILL, signal.SIGTERM):
            with self.subTest(signal=sig), tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                relay, channel = self.launch(tmp, FRONTEND)
                relay.send_signal(sig)
                # EOF must come from both frontend processes and the cleanup helper.
                _, stderr = relay.communicate(timeout=8)
                self.assertFalse(channel.parent.exists())
                self.assertIn(b"relay sessions", stderr)
