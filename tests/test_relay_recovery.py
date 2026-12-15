from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_cli_manager import manager
from agy_cli_manager.relay import commands, recovery
from agy_cli_manager.relay.history import Chat
from agy_cli_manager.relay.sessions import Turn, TurnBlocked


class RelayRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "routing.json"
        self.paths = manager.build_paths(Path(temp.name) / "private-manager")
        self.chat = Chat(str(uuid4()), str(uuid4()), Path("private-chat"), 0, 0)
        self.router = commands.Commands(self.paths, lambda prefix: [self.chat])
        self.sid = str(uuid4())

    def test_resume_new_blocked_and_stopped_survive_replacement(self):
        router = self.router
        router.handle(self.sid, "/relay resume " + self.chat.back, str(uuid4()))
        router.handle(self.sid, "/relay resume invalid", str(uuid4()))
        router.observe(self.sid, "high")
        router.handle(self.sid, "/relay model gemini-test", str(uuid4()))
        router.handle(self.sid, "/relay effort medium", str(uuid4()))
        other, command = str(uuid4()), str(uuid4())
        router.handle(other, "/relay new", command)
        fresh, resumed = router.route(other, {}, set())
        self.assertFalse(resumed)
        router.handle(other, "/relay stop", str(uuid4()))
        discarded = str(uuid4())
        router.handle(other, "private prompt", discarded)
        router.warned = ("private-account", "private-title", "private-token")
        recovery.save(self.path, router, {fresh})
        self.assertNotIn("private", self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

        stop = Mock()
        replacement = commands.Commands(self.paths, Mock(return_value=[self.chat]), set_stopped=stop)
        opened = set()
        recovery.restore(self.path, replacement, opened)
        stop.assert_not_called()
        self.assertIsNone(replacement.warned)
        self.assertTrue(replacement.stopped)
        self.assertIn("stayed local", replacement.handle(other, "hello", str(uuid4())))
        replacement.handle(other, "/relay restart", str(uuid4()))
        stop.assert_called_once_with(False)
        for request in (command, discarded):
            with self.assertRaisesRegex(TurnBlocked, "already received"):
                replacement.handle(other, "/relay new", request)
        self.assertEqual(replacement.route(other, {}, opened), (fresh, True))
        self.assertEqual(replacement.redirected, {other, self.sid})
        self.assertEqual(replacement.selected, {self.sid: self.chat.back})
        with self.assertRaisesRegex(TurnBlocked, "Routing paused"):
            replacement.route(self.sid, {}, opened)
        self.assertIn(self.chat.back, replacement.handle(self.sid, "/relay current", str(uuid4())))
        self.assertEqual(replacement.route(self.sid, {}, opened), (self.chat.front, True))
        self.assertEqual(replacement.effective_choices(self.sid), {"model": "gemini-test", "effort": "medium"})
        self.assertEqual(replacement.observed, {self.sid: "high"})

    def test_return_to_native_picker_preserves_title_guard_without_reinstating_override(self):
        original = str(uuid4())
        aliases = {self.sid: original, self.chat.back: self.chat.front}
        self.router.handle(self.sid, "/relay new", str(uuid4()), aliases=aliases)
        self.router.handle(self.chat.back, "next", str(uuid4()), aliases=aliases)
        recovery.save(self.path, self.router, set())
        replacement = commands.Commands(self.paths, Mock(), choices={"effort": "low"})
        recovery.restore(self.path, replacement, set())
        self.assertEqual(replacement.route(self.sid, aliases, set()), (original, True))
        self.assertIn(self.sid, replacement.redirected)
        self.assertFalse(replacement.choices)

    def test_first_reply_committed_just_before_crash_is_recovered_only_for_its_request(self):
        database = self.path.parent / "sessions.sqlite"
        request = str(uuid4())
        with closing(sqlite3.connect(database)) as db:
            turn = Turn(db, self.sid, request)
            recovery.save(self.path, self.router, set(), first_turn=(self.sid, request))
            turn.begin("test")
            turn.initialized(self.chat.back)
            opened = set()
            recovery.restore(self.path, self.router, opened, database=database)
            self.assertFalse(opened)
            turn.complete(self.chat.back)
            # Simulate a crash between the commit and updating the snapshot.
            recovery.restore(self.path, self.router, opened, database=database)
            self.assertEqual(opened, {self.sid})
            recovery.save(self.path, self.router, set(), first_turn=(self.sid, str(uuid4())))
            opened.clear()
            recovery.restore(self.path, self.router, opened, database=database)
            self.assertFalse(opened)

    def test_unchanged_chat_does_not_rewrite_the_snapshot(self):
        recovery.save(self.path, self.router, {self.sid})
        with patch.object(recovery.os, "replace", side_effect=AssertionError):
            recovery.save(self.path, self.router, {self.sid})

    def test_crashed_database_write_is_rolled_back_before_restoring_first_turn(self):
        database = self.path.parent / "sessions.sqlite"
        request = str(uuid4())
        recovery.save(self.path, self.router, set(), first_turn=(self.sid, request))
        opened = set()
        with self.assertRaises(sqlite3.OperationalError):
            recovery.restore(self.path, self.router, opened, database=database)
        self.assertFalse(database.exists())
        with closing(sqlite3.connect(database)) as db:
            Turn(db, self.sid, request).begin("test")

        # Force dirty pages to disk, then exit without committing or closing.
        writer = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=1")
db.execute("UPDATE turns SET completed='unfinished'")
db.execute("INSERT INTO sessions VALUES ('spill', zeroblob(262144))")
os._exit(0)
"""
        subprocess.run([sys.executable, "-B", "-c", writer, str(database)], check=True, timeout=5)
        self.assertTrue(database.with_suffix(".sqlite-journal").exists())
        recovery.restore(self.path, self.router, opened, database=database)
        self.assertFalse(opened)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT request, completed FROM turns").fetchall(), [(request, None)])
            self.assertEqual(db.execute("SELECT count(*) FROM sessions").fetchone(), (0,))

    def test_missing_or_invalid_snapshot_cannot_partially_restore(self):
        with self.assertRaises(FileNotFoundError):
            recovery.restore(self.path, self.router, set())
        self.router.handle(self.sid, "/relay resume " + self.chat.back, str(uuid4()))
        self.router.stopped = True
        recovery.save(self.path, self.router, {self.chat.front})
        state = json.loads(self.path.read_text())
        replacement = commands.Commands(self.paths, Mock())
        opened = set()
        invalid = [b"\xff", b"{", b"{}", b"null", self.path.read_bytes()[:-1] + b',"stopped":false}']
        for change in ({"stopped": 0}, {"routes": {self.sid: [self.chat.front, 1]}},
                       {"redirected": []}, {"selected": {}}, {"observed": {self.sid: "unknown"}},
                       {"choices": {"model": "--unsafe"}}, {"choices": {"permissions": "allow"}},
                       {"handled": ["bad-id"]}, {"opened": [None]}, {"prompt": "unexpected"}):
            invalid.append(json.dumps({**state, **change}).encode())
        for data in invalid:
            with self.subTest(data=data):
                self.path.write_bytes(data)
                with self.assertRaisesRegex(ValueError, "Invalid relay recovery state"):
                    recovery.restore(self.path, replacement, opened)
                self.assertEqual(replacement, commands.Commands(self.paths, replacement.catalog))
                self.assertEqual(opened, set())

    def test_failed_replace_keeps_old_snapshot_and_removes_scratch_file(self):
        self.router.stopped = True
        recovery.save(self.path, self.router, set())
        self.router.stopped = False
        with patch.object(recovery.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            recovery.save(self.path, self.router, set())
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        recovery.restore(self.path, self.router, set())
        self.assertTrue(self.router.stopped)
