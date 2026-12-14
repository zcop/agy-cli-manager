from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from agy_cli_manager import manager, profile_history
from agy_cli_manager.relay import server, shared
from agy_cli_manager.relay.history import CONVERSATIONS


class SharedHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = manager.build_paths(root / "manager")
        manager.ensure_layout(self.paths)
        self.live = root / "live"
        self.target = self.live / CONVERSATIONS
        self.target.mkdir(parents=True)
        self.state = {"live_dir": str(self.live / ".gemini"), "active": "a",
                      "accounts": {name: {"enabled": True} for name in ("a", "b")}}
        manager.save_state(self.paths, self.state)
        self.a, self.b = [manager.account_dir(self.paths, name) for name in ("a", "b")]
        for home in (self.a, self.b):
            chats = home / CONVERSATIONS
            chats.mkdir(parents=True)
            (chats.parent / "antigravity-oauth-token").write_text('{"token":{"access_token":"synthetic"}}')
            (chats.parent / "conversation_summaries.db").write_text(home.name)
        self.sid = str(uuid4())
        self.source = self.a / CONVERSATIONS / (self.sid + ".db")
        self.source.write_bytes(b"saved")

    def interrupt(self, point):
        # Exit from the child without running context managers or rollback.
        program = """
import os
from pathlib import Path
import sys
from agy_cli_manager import manager, profile_history
from agy_cli_manager.relay import shared

paths = manager.build_paths(Path(sys.argv[1]))
point = sys.argv[2]
profile_history._check_idle = lambda homes: None

def after(operation):
    def stop(*args, **kwargs):
        operation(*args, **kwargs)
        os._exit(73)
    return stop

if point == 'copy':
    def partial(source, dest):
        dest.write(source.read(2))
        dest.flush()
        os._exit(73)
    profile_history.shutil.copyfileobj = partial
elif point == 'publish':
    os.link = after(os.link)
elif point == 'backup':
    Path.rename = after(Path.rename)
elif point == 'profile':
    Path.symlink_to = after(Path.symlink_to)
elif point == 'committed':
    profile_history._cleanup = lambda *args: os._exit(73)
elif point == 'cleanup':
    profile_history._cleanup = after(profile_history._cleanup)
elif point == 'detach':
    Path.unlink = after(Path.unlink)
shared.share_history(paths, apply=True, detach=point == 'detach')
"""
        child = subprocess.run([sys.executable, "-B", "-c", program, self.paths.root, point], timeout=10)
        self.assertEqual(child.returncode, 73, point)

    def test_repeated_hard_stops_resume_without_replacing_originals(self):
        other = self.b / CONVERSATIONS / (str(uuid4()) + ".db")
        other.write_bytes(b"other")
        backup = None
        for point, copies in (("copy", 2), ("publish", 1), ("backup", 0),
                              ("profile", 0), ("committed", 0), ("cleanup", 0)):
            with self.subTest(point=point):
                self.interrupt(point)
                before = self.paths.state_file.read_bytes()
                preview = shared.share_history(self.paths)
                self.assertTrue(preview["resuming"])
                self.assertFalse(preview["applied"])
                self.assertEqual(preview["chats_to_copy"], copies)
                backup = backup or preview["backup"]
                self.assertEqual(preview["backup"], backup)
                with self.assertRaisesRegex(ValueError, "resume"):
                    shared.history_home(self.paths, manager.load_state(self.paths), self.a, create=True)
                with self.assertRaisesRegex(ValueError, "resume"):
                    shared.share_history(self.paths, detach=True, apply=True)
                self.assertEqual(before, self.paths.state_file.read_bytes())

        result = shared.share_history(self.paths, apply=True)
        self.assertEqual(result["backup"], backup)
        self.assertTrue(result["resuming"])
        self.assertNotIn(shared.MIGRATION, manager.load_state(self.paths))
        self.assertEqual(sorted(self.target.iterdir()), sorted([self.target / self.source.name, self.target / other.name]))
        for name, original, content in (("a", self.source, b"saved"), ("b", other, b"other")):
            saved = Path(backup) / name / original.name
            self.assertEqual(saved.read_bytes(), content)
            self.assertEqual(original.read_bytes(), content)
            self.assertTrue(original.parent.is_symlink())
            self.assertFalse(saved.samefile(original))
            self.assertEqual(original.stat().st_mode & 0o077, 0)
        self.assertFalse(shared.share_history(self.paths, apply=True)["resuming"])

    def test_resume_refuses_unrelated_but_identical_destination(self):
        self.interrupt("publish")
        dest = self.target / self.source.name
        dest.unlink()
        dest.write_bytes(self.source.read_bytes())
        for apply in (False, True):
            with self.assertRaisesRegex(ValueError, "conflict"):
                shared.share_history(self.paths, apply=apply)
        self.assertEqual(dest.read_bytes(), b"saved")
        self.assertFalse(self.source.parent.is_symlink())

    def test_incomplete_migration_prevents_changes_to_profiles_and_live_path(self):
        self.interrupt("publish")
        before = self.paths.state_file.read_bytes()
        for operation in (
            lambda: manager.add_account(self.paths, "c", self.a),
            lambda: manager.save_account_profile(self.paths, "a", self.b, overwrite=True),
            lambda: manager.remove_account(self.paths, "b"),
            lambda: manager.set_live_dir(self.paths, self.paths.root / "other/.gemini"),
            lambda: server.active_profile(self.paths, for_turn=True),
        ):
            with self.assertRaisesRegex(ValueError, "share-history --apply"):
                operation()
        self.assertEqual(self.paths.state_file.read_bytes(), before)
        self.assertEqual(self.source.read_bytes(), b"saved")
        self.assertTrue(shared.share_history(self.paths, apply=True)["resuming"])

    def test_resume_refuses_modified_or_redirected_storage(self):
        self.interrupt("publish")
        dest = self.target / self.source.name
        dest.write_bytes(b"new live turn")
        with self.assertRaisesRegex(ValueError, "changed"):
            shared.share_history(self.paths, apply=True)
        self.assertEqual(self.source.read_bytes(), b"saved")
        stage, = self.target.glob(".agy-share-*")
        stage.rename(self.target / "old")
        stage.symlink_to(self.source.parent)
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            shared.share_history(self.paths, apply=True)
        self.assertEqual(self.source.read_bytes(), b"saved")
        self.assertEqual(dest.read_bytes(), b"new live turn")

    def test_interrupted_detach_can_finish_without_removing_chats(self):
        shared.share_history(self.paths, apply=True)
        self.interrupt("detach")
        self.assertEqual(shared.share_history(self.paths, detach=True)["links_needed"], 1)
        shared.share_history(self.paths, apply=True, detach=True)
        self.assertEqual((self.target / self.source.name).read_bytes(), b"saved")
        self.assertNotIn("shared_conversations", manager.load_state(self.paths))

    def test_commit_failure_rolls_back_live_links_and_preserves_originals(self):
        def fail_commit(paths, state):
            if state.get("shared_conversations"):
                raise OSError("disk")
            manager.save_state(paths, state)

        with patch.object(profile_history, "save_state", side_effect=fail_commit):
            with self.assertRaises(OSError):
                shared.share_history(self.paths, apply=True)
        self.assertFalse(self.source.parent.is_symlink())
        self.assertEqual(self.source.read_bytes(), b"saved")
        self.assertFalse(list(self.target.iterdir()))
        self.assertNotIn(shared.MIGRATION, manager.load_state(self.paths))

    def test_only_saved_home_blocks_migration(self):
        proc = self.paths.root / "proc"
        with self.assertRaisesRegex(ValueError, "Cannot verify AGY is idle"):
            profile_history._check_idle([self.a], proc)
        task = proc / "123"
        task.mkdir(parents=True)
        (task / "comm").write_text("agy")
        (task / "environ").write_bytes(f"HOME={self.live}\0".encode())
        profile_history._check_idle([self.a], proc)
        (task / "environ").write_bytes(f"HOME={self.a}\0".encode())
        with self.assertRaisesRegex(ValueError, "Close AGY"):
            profile_history._check_idle([self.a], proc)

    def test_manager_resumes_relay_migration_and_reimports_with_relay_disabled(self):
        self.interrupt("publish")
        manager.update_features(self.paths, {"relay": False})
        with self.assertRaisesRegex(ValueError, "relay is disabled"):
            shared.share_history(self.paths, apply=True)
        # Cover an interrupted relay migration after switching to manager-only mode.
        with (patch.dict(sys.modules, {"agy_cli_manager.relay": None, "agy_cli_manager.relay.shared": None}),
              patch.object(manager, "_best_effort_saved_profile_identity", return_value={})):
            with self.assertRaisesRegex(ValueError, "agy-cli-manager share-history --apply"):
                manager.save_account_profile(self.paths, "b", self.a, overwrite=True)
            result = profile_history.share_history(self.paths, apply=True)
            self.assertTrue(result["resuming"])
            self.assertNotIn(profile_history.MIGRATION, manager.load_state(self.paths))
            manager.save_account_profile(self.paths, "b", self.a, overwrite=True)
            manager.import_current(self.paths, "c", self.b)
            for account in ("a", "b", "c"):
                home = manager.account_dir(self.paths, account)
                self.assertTrue((home / CONVERSATIONS).samefile(self.target))
            self.assertEqual(profile_history.share_history(self.paths)["links_needed"], 0)
            profile_history.share_history(self.paths, apply=True, detach=True)
            self.assertFalse(self.source.parent.is_symlink())
            self.assertEqual((self.target / self.source.name).read_bytes(), b"saved")
            self.assertFalse(manager.get_features(self.paths)["relay"])

    def test_preview_apply_switch_and_new_profile(self):
        result = shared.share_history(self.paths)
        self.assertFalse(result["applied"])
        self.assertEqual(result["chats_to_copy"], 1)
        self.assertFalse((self.a / CONVERSATIONS).is_symlink())
        self.assertFalse(list(self.target.iterdir()))
        result = shared.share_history(self.paths, apply=True)
        self.assertEqual(shared.share_history(self.paths, apply=True)["links_needed"], 0)
        backup = Path(result["backup"]) / "a" / self.source.name
        self.assertFalse(backup.samefile(self.source))
        self.source.write_bytes(b"new turn")
        self.assertEqual(backup.read_bytes(), b"saved")
        for home in (self.a, self.b):
            self.assertTrue((home / CONVERSATIONS).samefile(self.target))
            self.assertEqual((home / CONVERSATIONS.parent / "conversation_summaries.db").read_text(), home.name)
        with patch.object(manager, "_best_effort_saved_profile_identity", return_value={}):
            manager.add_account(self.paths, "c", self.a)
        self.assertTrue((manager.account_dir(self.paths, "c") / CONVERSATIONS).samefile(self.target))
        with patch.object(manager, "_effective_credential_backend", return_value="file"), \
                patch.object(server, "worker_turn", return_value=(self.sid, "OK")) as worker:
            for home in (self.b, self.a):
                manager.switch_account(self.paths, home.name)
                self.assertEqual(server.backend("agy", "next", self.sid, root=self.paths.root), (self.sid, "OK"))
                self.assertEqual(worker.call_args.args[-1]["HOME"], str(home))
                self.assertEqual(server.active_profile(self.paths, for_history=True)[0], self.live)

    def test_detach_keeps_live_storage(self):
        shared.share_history(self.paths, apply=True)
        self.assertEqual(shared.share_history(self.paths, detach=True)["links_needed"], 2)
        self.assertTrue(self.source.parent.is_symlink())
        shared.share_history(self.paths, detach=True, apply=True)
        self.assertFalse(self.source.parent.is_symlink())
        self.assertEqual((self.target / self.source.name).read_bytes(), b"saved")
        self.assertNotIn("shared_conversations", manager.load_state(self.paths))

    def test_existing_dest_and_sidecars_abort_before_changes(self):
        existing = self.target / self.source.name
        existing.write_bytes(b"live")
        with self.assertRaisesRegex(ValueError, "conflict"):
            shared.share_history(self.paths, apply=True)
        self.assertEqual(existing.read_bytes(), b"live")
        existing.unlink()
        self.source.with_suffix(".db-wal").touch()
        with self.assertRaisesRegex(ValueError, "sidecar"):
            shared.share_history(self.paths, apply=True)
        self.assertFalse(self.source.parent.is_symlink())

    def test_running_process_and_rollback_on_save_failure(self):
        with patch.object(profile_history, "_check_idle", side_effect=ValueError("Close AGY")):
            with self.assertRaisesRegex(ValueError, "Close AGY"):
                shared.share_history(self.paths, apply=True)
        with patch.object(profile_history, "save_state", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                shared.share_history(self.paths, apply=True)
        self.assertEqual(self.source.read_bytes(), b"saved")
        self.assertFalse(self.source.parent.is_symlink())
        self.assertFalse((self.b / CONVERSATIONS).is_symlink())
        self.assertFalse(list(self.target.iterdir()))

    def test_reject_untrusted_links(self):
        shared.share_history(self.paths, apply=True)
        self.source.unlink()
        self.source.symlink_to(self.paths.state_file)
        with patch.object(server, "worker_turn") as worker:
            with self.assertRaises(server.AccountError):
                server.backend("agy", "next", self.sid, root=self.paths.root)
            self.source.parent.unlink()
            self.source.parent.symlink_to(self.paths.root)
            with self.assertRaises(server.AccountError):
                server.backend("agy", "next", None, root=self.paths.root)
            worker.assert_not_called()
