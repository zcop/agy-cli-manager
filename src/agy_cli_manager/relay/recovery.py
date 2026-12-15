"""Private, per-launch routing state for a replacement relay process."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import UUID

from . import commands


def _identifier(value):
    return isinstance(value, str) and str(UUID(value)) == value


def _unique_mapping(pairs):
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise ValueError("Duplicate relay recovery key")
    return mapping


def _validate(state):
    """Reject the whole snapshot if routing or duplicate detection is uncertain."""
    if not isinstance(state, dict) or set(state) != {
        "routes", "redirected", "choices", "blocked", "selected", "observed", "stopped", "handled", "opened",
        "first_turn",
    }:
        raise ValueError("Invalid relay recovery fields")
    if not isinstance(state["stopped"], bool):
        raise ValueError("Invalid relay stop flag")
    first = state["first_turn"]
    if first is not None and (not isinstance(first, (list, tuple)) or len(first) != 2
                              or not all(map(_identifier, first))):
        raise ValueError("Invalid first turn")
    for key in ("redirected", "blocked", "handled", "opened"):
        ids = state[key]
        if not isinstance(ids, list) or not all(map(_identifier, ids)) or len(set(ids)) != len(ids):
            raise ValueError("Invalid relay recovery IDs")
    for key in ("routes", "selected", "observed"):
        if not isinstance(state[key], dict) or not all(map(_identifier, state[key])):
            raise ValueError("Invalid relay conversation map")
    routes = state["routes"]
    for route in routes.values():
        if (not isinstance(route, (list, tuple)) or len(route) != 2
                or not _identifier(route[0]) or not isinstance(route[1], bool)):
            raise ValueError("Invalid relay route")
    # Returning to the native picker removes an override, but that transcript
    # remains redirected for title handling. A resumed route pins a backend ID.
    selected = state["selected"]
    if (not set(routes).issubset(state["redirected"]) or not all(map(_identifier, selected.values()))
            or set(selected) != {sid for sid, (_, resumed) in routes.items() if resumed}):
        raise ValueError("Inconsistent relay routes")
    if any(effort not in ("low", "high") for effort in state["observed"].values()):
        raise ValueError("Invalid observed effort")
    choices = state["choices"]
    if not isinstance(choices, dict) or commands.launch_choices(
            [f"--{key}={value}" for key, value in choices.items()]) != choices:
        raise ValueError("Invalid relay model or effort")


def save(path: Path, router: commands.Commands, opened: set[str], *, first_turn=None) -> None:
    # Explicit allowlist. Never serialize the manager, callbacks or chat text.
    state = dict(routes=router.routes, redirected=sorted(router.redirected), choices=router.choices,
                 blocked=sorted(router.blocked), selected=router.selected, observed=router.observed,
                 stopped=router.stopped, handled=sorted(router.handled), opened=sorted(opened),
                 first_turn=first_turn)
    _validate(state)
    data = json.dumps(state, separators=(",", ":")).encode()
    # Most prompts reuse the same chat and settings. Avoid rewriting those.
    try:
        if path.read_bytes() == data:
            return
    except FileNotFoundError:
        pass
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def restore(path: Path, router: commands.Commands, opened: set[str], *, database=None) -> None:
    """Restore only a complete snapshot. Keep this process's own callbacks."""
    try:
        state = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_mapping)
        _validate(state)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid relay recovery state") from exc
    # The worker may have committed its first reply just before the relay
    # died. Only that exact completed turn can establish a new mapping.
    if first := state["first_turn"]:
        if database is None:
            raise ValueError("Missing relay journal")
        # A killed writer can leave a rollback journal. SQLite needs write
        # access to undo it before the SELECT. Never create a missing database.
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db:
            committed = db.execute("""SELECT 1 FROM turns t JOIN sessions s
                                      ON t.front=s.front AND t.back=s.back
                                      WHERE t.front=? AND t.request=? AND t.completed IS NOT NULL""",
                                   first).fetchone()
        if committed:
            state["opened"].append(first[0])
    router.routes = {sid: tuple(route) for sid, route in state["routes"].items()}
    router.redirected = set(state["redirected"])
    router.choices = state["choices"]
    router.blocked = set(state["blocked"])
    router.selected = state["selected"]
    router.observed = state["observed"]
    router.stopped = state["stopped"]
    router.handled = set(state["handled"])
    opened.update(state["opened"])
