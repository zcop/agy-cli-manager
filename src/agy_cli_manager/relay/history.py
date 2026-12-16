"""Bounded, disposable frontend views of native backend conversations."""
import json
import shutil
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from agy_cli_manager.profile_history import CONVERSATIONS

MAX_RECENT = 10
MAX_BYTES = 32 * 1024**2


def prepare_projects(frontend: Path) -> None:
    """Resolve AGY's built-in project IDs without importing host resources."""
    directory = frontend / ".gemini/config/projects"
    directory.mkdir(mode=0o700, parents=True)
    for project_id in ("default-cli-project", "aicode-consumers"):
        with (directory / f"{project_id}.json").open("x", encoding="utf-8") as stream:
            json.dump({"id": project_id, "name": "CLI Project", "projectResources": {}}, stream)


def _reader(path):
    return sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)


@dataclass(frozen=True)
class Chat:
    front: str
    back: str
    source: Path
    size: int
    modified: float


def catalog(database: Path, home: Path, *, prefix=None) -> list[Chat]:
    """Read workspace mappings and filesystem metadata, without opening chat databases."""
    if not database.is_file():
        return []
    with closing(_reader(database)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone():
            return []
        # Filter in SQLite before touching the filesystem for any chat.
        if prefix is None:
            pairs = db.execute("SELECT front, back FROM sessions").fetchall()
        else:
            pairs = db.execute("SELECT front, back FROM sessions WHERE back GLOB ?",
                               (prefix + "*",)).fetchall()

    chats = {}
    folder = home.resolve() / CONVERSATIONS
    for front, back in pairs:
        front, back = str(UUID(front)), str(UUID(back))
        source = folder / f"{back}.db"
        if not source.is_file():
            continue
        if source.resolve() != source:
            raise ValueError("Refusing linked conversation files")
        if back in chats:
            raise ValueError("Ambiguous backend conversation mapping")
        info = source.stat()
        size, modified = info.st_size, info.st_mtime
        wal = source.with_suffix(".db-wal")
        if wal.is_file():
            extra = wal.stat()
            size += extra.st_size
            modified = max(modified, extra.st_mtime)
        chats[back] = Chat(front, back, source, size, modified)
    return sorted(chats.values(), key=lambda chat: (chat.modified, chat.back), reverse=True)


def history_selection(args):
    """Return a backend ID prefix, latest, fresh, or None for bounded browsing."""
    fresh = False
    skip = -1
    for index, arg in enumerate(args):
        if index == skip:
            continue
        if arg == "--":
            break
        flag, sep, value = arg.partition("=")
        if flag in ("--conversation", "--resume", "-r"):
            if not sep:
                value = args[index + 1] if index + 1 < len(args) else ""
            if not value or any(c not in "0123456789abcdef-" for c in value.lower()):
                raise ValueError("Specify a conversation UUID or unique prefix.")
            return value.lower()
        if flag in ("--continue", "-c"):
            return "latest"
        if flag in ("--print", "--prompt", "-p"):
            fresh = True
            if not sep:
                skip = index + 1
    return "fresh" if fresh else None


def resolve_resume_args(args, selection, aliases):
    """A disposable home has no native last_conversations cache. Pass the exact ID."""
    if selection in (None, "fresh"):
        return args
    if len(aliases) != 1:
        raise ValueError("No mapped conversation to resume.")
    skip_prompt = -1
    for index, arg in enumerate(args):
        if index == skip_prompt:
            continue
        flag, sep, _ = arg.partition("=")
        if flag in ("--print", "--prompt", "-p") and not sep:
            skip_prompt = index + 1
        if flag in ("--conversation", "--resume", "-r", "--continue", "-c"):
            skip = 1 if sep or flag in ("--continue", "-c") else 2
            return [*args[:index], "--conversation", next(iter(aliases)), *args[index + skip:]]
    raise ValueError("Missing resume argument.")


def snapshot_history(database: Path, home: Path, frontend: Path, *, selection=None) -> dict[str, str]:
    """Snapshot one requested chat or a size-limited set for the native picker."""
    if selection == "fresh":
        return {}
    chats = catalog(database, home, prefix=None if selection == "latest" else selection)
    if selection is not None:
        if selection == "latest":
            chats = chats[:1]
        if len(chats) != 1:
            raise ValueError("Missing or ambiguous conversation. Run agy-cli-manager relay history.")

    aliases = {}
    target = frontend / CONVERSATIONS
    budget = MAX_BYTES
    for chat in chats[:MAX_RECENT]:
        if selection is None and chat.size > budget:
            continue
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        available = max(0, shutil.disk_usage(target).free - 32 * 1024**2)
        if selection is None:
            available = min(available, budget)
        with closing(_reader(chat.source)) as src:
            page_size = src.execute("PRAGMA page_size").fetchone()[0]
            size = page_size * src.execute("PRAGMA page_count").fetchone()[0]
            if size > available:
                if selection is None:
                    continue
                raise ValueError("Insufficient temporary space for the selected conversation.")
            dest = target / chat.source.name
            dest.touch(mode=0o600, exist_ok=False)
            deadline = time.monotonic() + (60 if selection else 5)

            def check_timeout(status, remaining, total):
                if total * page_size > available:
                    raise ValueError("Conversation grew beyond the available snapshot space.")
                if remaining and time.monotonic() > deadline:
                    raise TimeoutError("Conversation snapshot timed out")

            with closing(sqlite3.connect(dest)) as dst:
                src.backup(dst, pages=256, progress=check_timeout)
        budget -= dest.stat().st_size
        aliases[chat.back] = chat.front
    return aliases
