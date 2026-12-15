import os
from pathlib import Path
import unittest
from unittest.mock import patch

from agy_cli_manager.relay import isolation


class IsolationTests(unittest.TestCase):
    def test_mirrored_path_never_overlaps_sandbox_mounts_or_home(self):
        for project in ("/", "/app/agy", "/dev/shm", "/home", "/home/frontend/.gemini", "/tmp",
                        "/etc/antigravity", "/usr/bin", "/bin", "/lib", "/lib64", "/proc/self",
                        "/home/demo/../frontend", "/home/demo/\x1b[2J"):
            with self.subTest(project=project):
                args = isolation.workspace_args(Path(project))
                self.assertEqual(args[-4:], ["--dir", "/work", "--chdir", "/work"])
                self.assertTrue(args[2].isprintable())
        project = "/home/demo/Projects/日本語 example"
        self.assertEqual(isolation.workspace_args(Path(project)), ["--dir", project, "--chdir", project])

    def test_missing_namespace_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "namespace"):
                isolation.verify_offline()

    @patch.dict(os.environ, PARENT_NET="host")
    @patch.object(os, "readlink", return_value="host")
    def test_shared_namespace_rejected(self, readlink):
        with self.assertRaisesRegex(RuntimeError, "namespace"):
            isolation.verify_offline()

    @patch.dict(os.environ, PARENT_NET="host")
    @patch.object(os, "readlink", return_value="child")
    @patch("socket.if_nameindex", return_value=[(1, "lo"), (2, "eth0")])
    def test_extra_interface_rejected(self, interfaces, readlink):
        with self.assertRaisesRegex(RuntimeError, "interface"):
            isolation.verify_offline()

    @patch.dict(os.environ, PARENT_NET="host")
    @patch.object(os, "readlink", return_value="child")
    @patch("socket.if_nameindex", return_value=[(1, "lo")])
    @patch("socket.socket")
    def test_routable_destination_rejected(self, sock, interfaces, readlink):
        with self.assertRaisesRegex(RuntimeError, "route"):
            isolation.verify_offline()


class WorkerTests(unittest.TestCase):
    def test_worker_uses_manager_account_and_never_inherits_frontend(self):
        import tempfile
        from pathlib import Path
        from agy_cli_manager.relay import server as relay
        from agy_cli_manager.manager import build_paths, save_state, ensure_layout

        with tempfile.TemporaryDirectory() as tmp, patch.object(relay, "default_root", return_value=Path(tmp)):
            paths = build_paths(Path(tmp))
            ensure_layout(paths)
            home = relay.account_dir(paths, "demo")
            profile = home / ".gemini/antigravity-cli"
            profile.mkdir(parents=True)
            (profile / "antigravity-oauth-token").write_text('{"token":{"access_token":"synthetic"}}')
            with patch.object(relay, "worker_turn") as worker:
                with self.assertRaises(ValueError):
                    relay.backend("/bin/agy", "test", None)
                worker.assert_not_called()
                save_state(paths, {"active": "demo", "accounts": {"demo": {"enabled": True}}})
                worker.return_value = ("12345678-1111-2222-3333-444444444444", "ok")
                with patch.dict(os.environ, GOOGLE_GEMINI_BASE_URL="loop", GEMINI_API_KEY="dummy"):
                    relay.backend("/bin/agy", "test", None)
                env = worker.call_args.args[-1]
                self.assertEqual(env["HOME"], str(home))
                self.assertNotIn("GEMINI_API_KEY", env)
                self.assertNotIn("GOOGLE_GEMINI_BASE_URL", env)

    def test_unavailable_accounts_reply_locally_without_mapping(self):
        import json
        import sqlite3
        from contextlib import closing
        from types import SimpleNamespace
        from uuid import uuid4
        import io
        import tempfile
        from pathlib import Path
        from agy_cli_manager.relay import server as relay
        from agy_cli_manager.manager import build_paths, save_state, ensure_layout

        with tempfile.TemporaryDirectory() as tmp, patch.object(relay, "default_root", return_value=Path(tmp)):
            paths = build_paths(Path(tmp))
            ensure_layout(paths)
            profile = relay.account_dir(paths, "demo") / ".gemini/antigravity-cli"
            profile.mkdir(parents=True)
            token = profile / "antigravity-oauth-token"
            zero = {"enabled": True, "usage_status": "known", "usage_value": 0, "reset_at": "2099-01-03T00:00:00Z"}
            cases = [
                (None, {"demo": {}}, None, "switch NAME"),
                ("demo", {"demo": {"enabled": False}}, None, "disabled"),
                ("demo", {"demo": {"enabled": True, "cooldown_until": "2099-01-01T00:00:00Z"}}, None, "cooldown"),
                ("demo", {"demo": {"enabled": True}}, None, "credential"),
                ("demo", {"demo": {"enabled": True}}, "bad-secret", "credential"),
                ("demo", {"demo": {"enabled": True}},
                 '{"token":{"access_token":"bad-secret","expiry":"2001-01-01T00:00:00Z"}}', "credential"),
                ("demo", {"demo": zero}, "bad-secret", "credential"),
                ("demo", {"demo": dict(zero, family_cooldowns={"gemini": "2099-01-01T00:00:00Z"})},
                 '{"token":{"access_token":"synthetic"}}', "cooldown"),
            ]
            with patch.object(relay, "run") as launch, patch.object(relay, "worker_turn") as worker, \
                    patch.object(relay, "resolve_agy_binary", return_value="/bin/agy"):
                def send():
                    request = object.__new__(relay.Request)
                    request.server = SimpleNamespace(aliases={}, database=Path(tmp) / "test.sqlite",
                                                     worker=launch.call_args.args[3])
                    request.rfile = io.BytesIO(json.dumps([str(uuid4()), "private"]).encode() + b"\n")
                    request.wfile = io.BytesIO()
                    request.handle()
                    with closing(sqlite3.connect(request.server.database)) as db:
                        self.assertEqual(db.execute("SELECT * FROM sessions").fetchall(), [])
                    return json.loads(request.wfile.getvalue())

                for active, accounts, data, reason in cases:
                    save_state(paths, {"active": active, "accounts": accounts})
                    if data:
                        token.write_text(data)
                    with self.subTest(reason=reason):
                        launch.reset_mock()
                        relay.main([])
                        launch.assert_called_once()
                        reply = send()
                        self.assertIn(reason, reply)
                        self.assertNotIn("bad-secret", reply)
                        worker.assert_not_called()
                token.write_text('{"token":{"access_token":"old","refresh_token":"refresh","expiry":"2001-01-01T00:00:00Z"}}')
                worker.side_effect = OSError("bad-secret")
                for meta in ({"enabled": True}, zero, dict(zero, reset_at=None),
                             dict(zero, reset_at="2001-01-01T00:00:00Z"), dict(zero, usage_value=0.25)):
                    save_state(paths, {"active": "demo", "accounts": {"demo": meta}})
                    worker.reset_mock()
                    reply = send()
                    self.assertIn("relay doctor", reply)
                    self.assertNotIn("bad-secret", reply)
                    worker.assert_called_once()

    def test_empty_pool_replies_locally_then_accepts_new_account(self):
        import io
        import json
        import sqlite3
        import tempfile
        from contextlib import closing
        from pathlib import Path
        from types import SimpleNamespace
        from uuid import uuid4
        from agy_cli_manager.relay import server as relay
        from agy_cli_manager.manager import build_paths, save_state

        with tempfile.TemporaryDirectory() as tmp, patch.object(relay, "default_root", return_value=Path(tmp)):
            paths = build_paths(Path(tmp))
            with patch.object(relay, "run") as launch, patch.object(relay, "resolve_agy_binary", return_value="/bin/agy"):
                relay.main([])
            server = SimpleNamespace(aliases={}, database=Path(tmp) / "test.sqlite", worker=launch.call_args.args[3])
            sid = str(uuid4())

            def send(prompt):
                request = object.__new__(relay.Request)
                request.server = server
                request.rfile = io.BytesIO(json.dumps([sid, prompt]).encode() + b"\n")
                request.wfile = io.BytesIO()
                request.handle()
                return json.loads(request.wfile.getvalue())

            with patch.object(relay, "worker_turn") as worker:
                reply = send("private first prompt")
                self.assertIn("agy-cli-manager login", reply)
                self.assertIn("agy-cli-manager import-current", reply)
                self.assertNotIn("private first prompt", reply)
                worker.assert_not_called()
                with closing(sqlite3.connect(server.database)) as db:
                    self.assertEqual(db.execute("SELECT * FROM sessions").fetchall(), [])
                profile = relay.account_dir(paths, "work") / ".gemini/antigravity-cli"
                profile.mkdir(parents=True)
                (profile / "antigravity-oauth-token").write_text('{"token":{"access_token":"synthetic"}}')
                save_state(paths, {"active": "work", "accounts": {"work": {"enabled": True}}})
                worker.return_value = (str(uuid4()), "ready")
                self.assertEqual(send("new prompt"), "ready")
                worker.assert_called_once()
                self.assertEqual(worker.call_args.args[1:3], ("new prompt", None))
                backend_id = worker.return_value[0]
                server.aliases = {backend_id: sid}
                sid = backend_id
                self.assertIn("unavailable in the active account", send("missing history"))
                worker.assert_called_once()
                chats = profile / "conversations"
                chats.mkdir()
                (chats / (backend_id + ".db")).touch()
                self.assertEqual(send("resumed"), "ready")
                self.assertEqual(worker.call_args.args[1:3], ("resumed", backend_id))
                other = relay.account_dir(paths, "other") / ".gemini/antigravity-cli"
                other.mkdir(parents=True)
                (other / "antigravity-oauth-token").write_text('{"token":{"access_token":"synthetic"}}')
                accounts = {"work": {"enabled": True}, "other": {"enabled": True}}
                save_state(paths, {"active": "other", "accounts": accounts})
                self.assertIn("Switch back", send("after switch"))
                self.assertEqual(worker.call_count, 2)
                save_state(paths, {"active": "work", "accounts": accounts})
                self.assertEqual(send("after return"), "ready")
                self.assertEqual(worker.call_args.args[1:3], ("after return", backend_id))


class RelayCommandTests(unittest.TestCase):
    def test_explicit_run_forwards_root_and_options(self):
        from pathlib import Path
        from agy_cli_manager import cli

        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["agy-cli-manager", "--root", tmp, "relay", "run", "--", "-p", "hello"]
            with patch("sys.argv", argv), patch("agy_cli_manager.relay.server.main", return_value=0) as start:
                self.assertEqual(cli.main(), 0)
                start.assert_called_once_with(["-p", "hello"], root=Path(tmp))

    def test_account_commands_do_not_load_relay(self):
        import subprocess
        import sys
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, "-c", """
import sys
from agy_cli_manager.cli import main
assert main() == 0
assert "agy_cli_manager.relay" not in sys.modules
""", "--root", tmp, "init"], check=True, capture_output=True)


class RelayDoctorTests(unittest.TestCase):
    def test_inspection_creates_no_state_or_connections(self):
        import io
        import json
        import tempfile
        from pathlib import Path
        from agy_cli_manager import cli

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "new"
            argv = ["agy-cli-manager", "--root", str(root), "relay", "doctor", "--json"]
            with patch("sys.argv", argv), patch("sys.stdout", new_callable=io.StringIO) as out, \
                 patch("subprocess.Popen") as launch, patch("socket.socket") as connect, \
                 patch.object(cli, "load_state", side_effect=AssertionError), \
                 patch("agy_cli_manager.relay.doctor.resolve_agy_binary", return_value="/missing/agy"):
                self.assertEqual(cli.main(), 1)
                report = json.loads(out.getvalue())
                self.assertFalse(report["static_checks_passed"])
                self.assertFalse(report["isolation_verified"])
                self.assertIsNone(report["agy_binary"])
                self.assertFalse(root.exists())
                launch.assert_not_called()
                connect.assert_not_called()

    def test_disabled_relay_still_allows_inspection(self):
        import io
        import tempfile
        from pathlib import Path
        from agy_cli_manager import build_paths, cli, update_features

        with tempfile.TemporaryDirectory() as tmp:
            paths = build_paths(Path(tmp))
            update_features(paths, {"relay": False})
            original = paths.state_file.read_bytes()
            argv = ["agy-cli-manager", "--root", tmp, "relay", "doctor"]
            with patch("sys.argv", argv), patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertIn(cli.main(), (0, 1))
                self.assertIn("Static checks only", out.getvalue())
                self.assertIn("backend runs outside", out.getvalue())
                self.assertEqual(paths.state_file.read_bytes(), original)
