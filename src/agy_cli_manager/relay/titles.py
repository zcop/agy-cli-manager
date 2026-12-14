"""Optional workspace labels for AGY's disposable summary index."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
import sqlite3
import stat
from uuid import UUID


def valid(title):
    return isinstance(title, str) and 0 < len(title) <= 200 and title.isprintable() and bool(title.strip())


def labels(db, pairs=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_titles'").fetchone():
        return {}
    if pairs is None:
        rows = db.execute("SELECT front, back, title FROM chat_titles")
    else:
        rows = (row for pair in pairs for row in db.execute(
            "SELECT front, back, title FROM chat_titles WHERE front=? AND back=?", pair))
    return {(front, back): title for front, back, title in rows if valid(title)}


def prepare(folder, database, aliases):
    """Only run before the frontend can access this new temporary directory."""
    initial = {}
    if aliases:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            known = labels(db, ((front, back) for back, front in aliases.items()))
            initial = {back: known[(front, back)] for back, front in aliases.items() if (front, back) in known}
    index = folder / "conversation_summaries.db"
    index.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(index)) as db, db:
        # Match AGY 1.5.30's exact DEFAULT "" spelling. With DEFAULT '' its
        # migration rebuilds the table and drops the observation triggers.
        # A profile's real index includes chats outside this workspace.
        db.executescript("""
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT "",
                preview TEXT NOT NULL DEFAULT "", step_count INTEGER NOT NULL DEFAULT 0,
                last_modified_time DATETIME NOT NULL, workspace_uris TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT "", source TEXT NOT NULL DEFAULT "",
                project_id TEXT NOT NULL DEFAULT "", agent_name TEXT NOT NULL DEFAULT "",
                parent_conversation_id TEXT NOT NULL DEFAULT "", nesting_depth INTEGER NOT NULL DEFAULT 0,
                battle_id TEXT NOT NULL DEFAULT "", winning_conversation_id TEXT NOT NULL DEFAULT "",
                not_fully_idle NUMERIC NOT NULL DEFAULT false, killed NUMERIC NOT NULL DEFAULT false,
                last_user_input_time DATETIME NOT NULL, last_user_input_step_index INTEGER NOT NULL DEFAULT -1,
                app_data_dir TEXT NOT NULL DEFAULT "", raw_summary BLOB, group_id TEXT NOT NULL DEFAULT ""
            );
            CREATE TABLE relay_labels (sid TEXT PRIMARY KEY, title TEXT NOT NULL);
        """)
        for op in ("INSERT", "UPDATE"):
            # AGY can replace a summary with a fresh, untitled row on resume.
            db.execute(f"""CREATE TRIGGER relay_restore_{op} AFTER {op} ON conversation_summaries
                WHEN NEW.title = '' AND EXISTS (SELECT 1 FROM relay_labels WHERE sid=NEW.conversation_id)
                BEGIN
                    UPDATE conversation_summaries SET (title, preview)=(
                        SELECT title, title FROM relay_labels WHERE sid=NEW.conversation_id)
                    WHERE conversation_id=NEW.conversation_id;
                END""")
        # AGY 1.5.30 rebuilds the session list from chat previews and
        # per-chat annotations, even when the summary index has a title.
        if initial:
            annotations = folder / "annotations"
            annotations.mkdir(mode=0o700)
        for back, title in initial.items():
            with (annotations / f"{UUID(back)}.pbtxt").open("x", encoding="utf-8") as stream:
                stream.write(f"title: {json.dumps(title, ensure_ascii=False)}\n")
            db.execute("INSERT INTO relay_labels VALUES (?,?)", (back, title))
            stamp = datetime.fromtimestamp((folder / "conversations" / f"{back}.db").stat().st_mtime, timezone.utc)
            db.execute("""INSERT INTO conversation_summaries
                        (conversation_id,title,preview,last_modified_time,last_user_input_time,workspace_uris)
                        VALUES (?,?,?,?,?,'[]')""", (back, title, title, str(stamp), str(stamp)))
    return initial


def annotation_title(path):
    """Accept AGY's single top-level quoted title field inside the sandbox."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            data = stream.read(65537)
        if len(data) > 65536:
            return None
        fields = [line.partition(":")[2].strip() for line in data.decode("utf-8").splitlines()
                  if line.startswith("title:")]
        if len(fields) != 1 or not fields[0].startswith('"'):
            return None
        title = json.loads(fields[0])
    except (OSError, ValueError):
        return None
    return title if valid(title) else None


def collect(folder):
    """Only annotation titles are eligible, never summary text or previews."""
    changes = {}
    for path in (folder / "annotations").glob("*.pbtxt"):
        try:
            sid = str(UUID(path.stem))
        except ValueError:
            continue
        if path.stem != sid:
            continue
        title = annotation_title(path)
        if title:
            changes[sid] = title
            if len(changes) == 256:
                break
    return changes


def save(database, changes, *, initial, aliases, opened, routes):
    """Only label an unambiguous mapping visible to this particular frontend."""
    if not isinstance(changes, dict) or len(changes) > 256:
        raise ValueError("Invalid labels")
    changes = {sid: title for sid, title in changes.items()
               if (sid in aliases or sid in opened) and sid not in routes
               and valid(title) and title != initial.get(sid)}
    if not changes:
        return
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS chat_titles (
            front TEXT, back TEXT, title TEXT NOT NULL, PRIMARY KEY (front, back))""")
        for sid, title in changes.items():
            front = aliases.get(sid, sid)
            row = db.execute("SELECT back FROM sessions WHERE front=?", (front,)).fetchone()
            if not row or (sid in aliases and sid != row[0]):
                continue
            back = str(UUID(row[0]))
            current = db.execute("SELECT title FROM chat_titles WHERE front=? AND back=?", (front, back)).fetchone()
            if (current[0] if current else None) != initial.get(sid):
                continue  # A newer edit from another frontend wins.
            db.execute("INSERT OR REPLACE INTO chat_titles VALUES (?,?,?)", (front, back, title))
