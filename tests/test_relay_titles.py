from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from agy_cli_manager.relay import titles


class TitleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.front, self.back, self.other = [str(uuid4()) for _ in range(3)]
        self.database = self.root / "sessions.sqlite"
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("CREATE TABLE sessions (front TEXT PRIMARY KEY, back TEXT)")
            self.db.executemany("INSERT INTO sessions VALUES (?, ?)",
                                [(self.front, self.back), (str(uuid4()), self.other)])
        self.aliases = {self.back: self.front}
        (self.root / "conversations").mkdir()
        (self.root / "conversations" / (self.back + ".db")).touch()

    def save(self, changes, **options):
        args = dict(initial={}, aliases=self.aliases, opened=set(), routes={})
        titles.save(self.database, changes, **dict(args, **options))

    def test_cli_opt_in(self):
        from agy_cli_manager import cli
        argv = ["agy-cli-manager", "--root", str(self.root), "relay", "run", "--titles", "--", "--continue"]
        with patch("sys.argv", argv), patch("agy_cli_manager.relay.server.main", return_value=0) as start:
            self.assertEqual(cli.main(), 0)
            start.assert_called_once_with(["--continue"], root=self.root, keep_titles=True)

    def test_new_chat_restores_title_and_native_change(self):
        self.save({self.front: "First"}, aliases={}, opened={self.front})
        initial = titles.prepare(self.root, self.database, self.aliases)
        self.assertEqual(initial, {self.back: "First"})
        with closing(sqlite3.connect(self.root / "conversation_summaries.db")) as db:
            with db:
                db.execute("UPDATE conversation_summaries SET title=''")
            self.assertEqual(db.execute("SELECT title, preview FROM conversation_summaries").fetchone(),
                             ("First", "First"))
            with db:
                db.execute("UPDATE conversation_summaries SET title='Revised'")
        self.assertEqual(titles.collect(self.root), {self.back: "First"})
        annotation = self.root / "annotations" / (self.back + ".pbtxt")
        annotation.write_text('title:  "Revised"\n')
        changes = titles.collect(self.root)
        self.assertEqual(changes, {self.back: "Revised"})
        self.save(changes, initial=initial)
        self.assertEqual(titles.labels(self.db), {(self.front, self.back): "Revised"})

    def test_restore_scoped_native_annotations(self):
        title = 'Tên "demo" \\ 🚀'
        self.save({self.back: title, self.other: "Hidden"}, opened={self.other})
        titles.prepare(self.root, self.database, self.aliases)
        folder = self.root / "annotations"
        annotation = folder / (self.back + ".pbtxt")
        self.assertEqual(list(folder.iterdir()), [annotation])
        self.assertEqual(annotation.read_text(encoding="utf-8"), 'title: "Tên \\"demo\\" \\\\ 🚀"\n')

        self.assertEqual(titles.collect(self.root), {self.back: title})

    def test_invalid_hidden_and_rerouted_titles_ignored(self):
        for value in ("", " ", "abc\x1b[32m", "a" * 201, None, 1):
            self.save({self.back: value})
        self.save({self.front: "Unopened", self.other: "Hidden"})
        self.save({self.back: "Wrong"}, routes={self.back: (self.front, True)})
        self.assertFalse(titles.labels(self.db))

    def test_stale_frontend_and_changed_mapping(self):
        self.save({self.back: "Latest"})
        self.save({self.back: "Stale"})
        self.assertEqual(titles.labels(self.db), {(self.front, self.back): "Latest"})
        with self.db:
            self.db.execute("UPDATE sessions SET back=? WHERE front=?", (str(uuid4()), self.front))
        self.save({self.back: "Wrong"}, initial={self.back: "Latest"})
        self.assertEqual(titles.labels(self.db), {(self.front, self.back): "Latest"})

    def test_summary_alone_never_exports_prompt_or_generated_title(self):
        titles.prepare(self.root, self.database, self.aliases)
        with closing(sqlite3.connect(self.root / "conversation_summaries.db")) as db:
            with db:
                db.execute("""INSERT INTO conversation_summaries
                    (conversation_id,preview,last_modified_time,last_user_input_time,workspace_uris)
                    VALUES (?, 'SEED_0', CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,'[]')""", (self.back,))
            for title, preview in [("Automatic", "prompt"), ("prompt", "prompt"), ("New", "New")]:
                with db:
                    db.execute("UPDATE conversation_summaries SET title=?,preview=?", (title, preview))
                self.assertEqual(titles.collect(self.root), {})

    def test_new_chat_annotation_survives_summary_rebuild(self):
        titles.prepare(self.root, self.database, {})
        folder = self.root / "annotations"
        folder.mkdir()
        path = folder / (self.front + ".pbtxt")
        path.write_text('title:  "Manual"\npinned: true\n')
        with closing(sqlite3.connect(self.root / "conversation_summaries.db")) as db, db:
            db.execute("DROP TABLE conversation_summaries")
        self.assertEqual(titles.collect(self.root), {self.front: "Manual"})

    def test_invalid_annotations_ignored(self):
        folder = self.root / "annotations"
        folder.mkdir()
        path = folder / (self.front + ".pbtxt")
        for data in (b'title: "one"\ntitle: "two"', b'title: "\\n"', b'title: "\xff"',
                     b'title: "unfinished', b'title: true', b'  title: "nested"',
                     b'title: "large"\n' + b' ' * 65536):
            path.write_bytes(data)
            self.assertEqual(titles.collect(self.root), {})
        path.unlink()
        other = folder / "bad-id.pbtxt"
        other.write_text('title: "ignored"\n')
        path.symlink_to(other)
        self.assertEqual(titles.collect(self.root), {})
