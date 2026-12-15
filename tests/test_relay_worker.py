import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from agy_cli_manager.relay import server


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
