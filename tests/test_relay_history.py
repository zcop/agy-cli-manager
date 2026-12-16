import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from agy_cli_manager.relay.history import prepare_projects, snapshot_history


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.database = self.root / "sessions.sqlite"
        self.home = self.root / "backend"
        self.front, self.back = str(uuid4()), str(uuid4())
        self.relative = Path(".gemini/antigravity-cli/conversations") / f"{self.back}.db"
        self.source = self.home / self.relative
        self.source.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE sessions (front TEXT PRIMARY KEY, back TEXT)")
            db.execute("INSERT INTO sessions VALUES (?, ?)", (self.front, self.back))

    def test_snapshots_include_committed_wal_and_isolate_frontends(self):
        unrelated = self.source.with_name(f"{uuid4()}.db")
        unrelated.write_text("unrelated")
        (self.source.parent.parent / "antigravity-oauth-token").write_text("synthetic")
        with closing(sqlite3.connect(self.source)) as source:
            source.execute("PRAGMA journal_mode=WAL")
            source.execute("CREATE TABLE messages (body TEXT)")
            source.execute("INSERT INTO messages VALUES ('saved')")
            source.commit()
            for name in ("one", "two"):
                temp = self.root / name
                self.assertEqual(snapshot_history(self.database, self.home, temp), {self.back: self.front})
                self.assertEqual([p for p in temp.rglob("*") if p.is_file()], [temp / self.relative])
                with closing(sqlite3.connect(temp / self.relative)) as local, local:
                    self.assertEqual(local.execute("SELECT * FROM messages").fetchall(), [("saved",)])
                    local.execute("DELETE FROM messages")
            self.assertEqual(source.execute("SELECT * FROM messages").fetchall(), [("saved",)])

    def test_missing_database_has_no_history(self):
        self.assertEqual(snapshot_history(self.database, self.home, self.root / "temp"), {})

    def test_resume_registers_only_built_in_projects_without_host_resources(self):
        projects = Path(".gemini/config/projects")
        backend = self.home / projects
        backend.mkdir(parents=True)
        (backend / "aicode-consumers.json").write_text('{"projectResources":{"secret":"private"}}')
        (backend / "custom.json").write_text("{}")
        self.source.touch()
        frontend = self.root / "frontend"
        self.assertEqual(snapshot_history(self.database, self.home, frontend), {self.back: self.front})
        prepare_projects(frontend)
        entries = {p.stem: json.loads(p.read_text()) for p in (frontend / projects).iterdir()}
        self.assertEqual(set(entries), {"default-cli-project", "aicode-consumers"})
        for project_id, entry in entries.items():
            self.assertEqual(entry, {"id": project_id, "name": "CLI Project", "projectResources": {}})

    def test_linked_database_refused(self):
        target = self.root / "other"
        target.touch()
        self.source.symlink_to(target)
        with self.assertRaises(ValueError):
            snapshot_history(self.database, self.home, self.root / "temp")

    def test_large_history_skips_gigabyte_chat_and_explicit_resume_selects_one(self):
        from agy_cli_manager.relay.history import catalog
        from unittest.mock import patch

        with closing(sqlite3.connect(self.source)) as db:
            db.execute("CREATE TABLE messages (body TEXT)")
        second = str(uuid4())
        large = str(uuid4())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executemany("INSERT INTO sessions VALUES (?, ?)",
                           [(str(uuid4()), second), (str(uuid4()), large)])
        (self.source.parent / f"{second}.db").write_bytes(self.source.read_bytes())
        with (self.source.parent / f"{large}.db").open("wb") as stream:
            stream.truncate(10 * 1024**3)  # Sparse placeholder, never open as SQLite.
        self.assertEqual(len(catalog(self.database, self.home)), 3)
        recent = snapshot_history(self.database, self.home, self.root / "browse")
        self.assertEqual(set(recent), {self.back, second})
        selected = snapshot_history(self.database, self.home, self.root / "chosen", selection=self.back)
        self.assertEqual(selected, {self.back: self.front})
        with patch("agy_cli_manager.relay.history.MAX_BYTES", self.source.stat().st_size):
            self.assertEqual(len(snapshot_history(self.database, self.home, self.root / "size")), 1)
        with patch("agy_cli_manager.relay.history.MAX_RECENT", 1):
            self.assertLessEqual(len(snapshot_history(self.database, self.home, self.root / "count")), 1)

    def test_fresh_prompt_skips_index(self):
        from agy_cli_manager.relay.history import history_selection
        from unittest.mock import patch

        self.assertEqual(history_selection(["--resume", self.back, "-p", "hi"]), self.back)
        self.assertEqual(history_selection(["-p", "hi", "-r=" + self.back]), self.back)
        self.assertEqual(history_selection(["-c"]), "latest")
        with patch("agy_cli_manager.relay.history.catalog") as scan:
            self.assertEqual(snapshot_history(self.database, self.home, self.root / "empty",
                                              selection=history_selection(["-p", "hello"])), {})
            scan.assert_not_called()

    def test_ambiguous_prefix_cannot_load_wrong_chat(self):
        ids = [str(uuid4()) for _ in range(2)]
        with closing(sqlite3.connect(self.database)) as db, db:
            for value in ids:
                back = "abcd" + value[4:]
                db.execute("INSERT INTO sessions VALUES (?, ?)", (str(uuid4()), back))
                (self.source.parent / f"{back}.db").touch()
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            snapshot_history(self.database, self.home, self.root / "temp", selection="abcd")

    def test_continue_resolves_to_one_full_uuid_without_rewriting_prompt(self):
        from agy_cli_manager.relay.history import history_selection, resolve_resume_args
        aliases = {self.back: self.front}
        self.assertEqual(history_selection(["-p", "--continue"]), "fresh")
        for options in (["-c"], ["--resume", self.back[:8]], ["--conversation=" + self.back]):
            args = ["-p", "--continue", *options]
            self.assertEqual(resolve_resume_args(args, history_selection(args), aliases),
                             ["-p", "--continue", "--conversation", self.back])

    def test_resume_prefix_skips_unrelated_database_metadata(self):
        from unittest.mock import patch
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("CREATE TABLE messages (body TEXT)")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executemany("INSERT INTO sessions VALUES (?, ?)",
                           [(str(uuid4()), str(uuid4())) for _ in range(1000)])
        paths = []
        original = Path.is_file

        def record(path):
            if path.suffix == ".db":
                paths.append(path)
            return original(path)

        with patch.object(Path, "is_file", record):
            snapshot_history(self.database, self.home, self.root / "temp", selection=self.back[:20])
        self.assertEqual(paths, [self.source])
