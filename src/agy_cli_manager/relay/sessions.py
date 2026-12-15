"""Durable turn boundaries for one workspace. Never persist message content."""
import sqlite3
from contextlib import closing
from uuid import UUID

from agy_cli_manager.manager import manager_lock, utc_now


class TurnBlocked(ValueError):
    """Local diagnostic safe to show in chat."""


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS sessions (front TEXT PRIMARY KEY, back TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS sessions_by_backend ON sessions(back)")
    db.execute("""CREATE TABLE IF NOT EXISTS turns (
        request TEXT PRIMARY KEY, front TEXT NOT NULL, back TEXT, account TEXT,
        started TEXT NOT NULL, completed TEXT, acknowledged TEXT)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS pending_turn ON turns(front)
                  WHERE completed IS NULL AND acknowledged IS NULL""")
    db.execute("CREATE INDEX IF NOT EXISTS turns_by_front ON turns(front, completed)")


class Turn:
    def __init__(self, db, front, request, *, resumed=False, expected=None):
        self.expected = expected
        self.db, self.front, self.request = db, front, request
        self.resumed = resumed
        self.previous = None
        self.started = False
        self.notice = None
        # Transient observations only. A tool event does not prove execution.
        self.saw_tool = False
        self.tool_error = False
        self.stop = None
        self.checkpoint = None
        initialize(db)

    def check_pending(self):
        if self.db.execute("SELECT 1 FROM turns WHERE request=?", (self.request,)).fetchone():
            raise TurnBlocked("This request was already received. Review history before sending a new prompt.")
        pending = self.db.execute("""SELECT request FROM turns WHERE front=? AND completed IS NULL
                                     AND acknowledged IS NULL""", (self.front,)).fetchone()
        if pending:
            raise TurnBlocked("A previous turn has an uncertain outcome. Review history and any tool effects, "
                              f"then run agy-cli-manager relay acknowledge {pending[0]}.")

    def begin(self, account, *, shared=False):
        # Commit before starting AGY. A crash must leave an uncertain turn visible.
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            self.check_pending()
            row = db.execute("SELECT back FROM sessions WHERE front=?", (self.front,)).fetchone()
            if row and not self.resumed:
                raise TurnBlocked("This conversation is already mapped. Resume it from relay history.")
            if not row and self.resumed:
                raise TurnBlocked("Conversation mapping is missing. Reload relay history.")
            self.previous = str(UUID(row[0])) if row else None
            if self.expected and self.previous != self.expected:
                raise TurnBlocked("Selected chat mapping changed. Reselect the conversation with /relay resume ID.")
            last = db.execute("""SELECT account, back FROM turns WHERE front=? AND completed IS NOT NULL
                                 ORDER BY rowid DESC LIMIT 1""", (self.front,)).fetchone()
            if last and last[1] != self.previous:
                raise TurnBlocked("Conversation mapping changed. Reload relay history.")
            if last and last[0] != account and not shared:
                raise TurnBlocked("Switch back to the original account or use shared history.")
            db.execute("INSERT INTO turns(request,front,back,account,started) VALUES (?,?,?,?,?)",
                       (self.request, self.front, self.previous, account, utc_now().isoformat()))
        self.started = True

    def initialized(self, back):
        if self.previous and back != self.previous:
            raise ValueError("Unexpected AGY session")
        with self.db as db:
            db.execute("UPDATE turns SET back=? WHERE request=?", (back, self.request))

    def transfer(self, previous_account, account):
        """Keep the same pending request through a single in-process continuation."""
        with self.db as db:
            changed = db.execute("""UPDATE turns SET account=? WHERE request=? AND front=? AND back=?
                                    AND account=? AND completed IS NULL AND acknowledged IS NULL
                                    AND EXISTS (SELECT 1 FROM sessions WHERE front=? AND back=?)""",
                                 (account, self.request, self.front, self.previous, previous_account,
                                  self.front, self.previous))
            if changed.rowcount != 1:
                raise TurnBlocked("Pending conversation changed during failover. Review history.")
        self.checkpoint = None

    def complete(self, back):
        back = str(UUID(back))
        with self.db as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT back FROM turns WHERE request=? AND completed IS NULL
                                AND acknowledged IS NULL""", (self.request,)).fetchone()
            if not row or (row[0] and row[0] != back):
                raise ValueError("Unexpected turn result")
            if not self.previous:
                if db.execute("SELECT 1 FROM sessions WHERE back=?", (back,)).fetchone():
                    raise ValueError("Backend conversation already mapped")
                db.execute("INSERT INTO sessions VALUES (?, ?)", (self.front, back))
            db.execute("UPDATE turns SET back=?, completed=? WHERE request=?",
                       (back, utc_now().isoformat(), self.request))


def list_sessions(database):
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "sessions" not in tables:
            return []
        if "turns" not in tables:
            return [dict(frontend_id=r[0], conversation_id=r[1], account=None, completed_turns=0,
                         checkpoint_at=None, pending_request=None) for r in db.execute("SELECT * FROM sessions")]
        return [dict(row) for row in db.execute("""
            WITH ids AS (SELECT front FROM sessions UNION SELECT front FROM turns WHERE
                         completed IS NULL AND acknowledged IS NULL)
            SELECT ids.front AS frontend_id, coalesce(s.back,p.back) AS conversation_id,
                   coalesce(p.account,c.account) AS account, c.completed AS checkpoint_at,
                   (SELECT count(completed) FROM turns WHERE front=ids.front) AS completed_turns,
                   p.request AS pending_request
            FROM ids LEFT JOIN sessions s USING(front)
            LEFT JOIN turns p ON p.front=ids.front AND p.completed IS NULL AND p.acknowledged IS NULL
            LEFT JOIN turns c ON c.rowid=(SELECT max(rowid) FROM turns WHERE front=ids.front AND completed IS NOT NULL)
            ORDER BY coalesce(p.started,c.completed) DESC
        """)]


def acknowledge(paths, database, request):
    # The manager lock serializes acknowledgment with the worker and account switching.
    request = str(UUID(request))
    if not database.is_file():
        raise ValueError("No relay sessions in this workspace.")
    with manager_lock(paths), closing(sqlite3.connect(database)) as db, db:
        initialize(db)
        changed = db.execute("""UPDATE turns SET acknowledged=? WHERE request=?
                                AND completed IS NULL AND acknowledged IS NULL""",
                             (utc_now().isoformat(), request))
        if changed.rowcount != 1:
            raise ValueError("No such pending request in this workspace.")
