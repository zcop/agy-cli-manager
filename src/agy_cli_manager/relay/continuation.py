"""Evidence for a single, in-request continuation after automatic quota failover."""
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3

from .history import CONVERSATIONS

# Step type IDs in the observed AGY 1.5.30 history format.
STEP_TYPES = {"user_input": 14, "system_message": 101, "error_message": 17}


def checkpoint(home, sid):
    """Capture the existing step boundary before AGY starts work. Fail closed."""
    try:
        source = (home / CONVERSATIONS).resolve() / f"{sid}.db"
        identity = source.stat()
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            last, = db.execute("SELECT max(idx) FROM steps").fetchone()
        if type(last) is int and last >= 0 and source.resolve() == source:
            return Checkpoint(source, sid, last, (identity.st_dev, identity.st_ino))
    except (OSError, sqlite3.Error):
        pass
    return None


@dataclass
class Checkpoint:
    source: Path
    sid: str
    last: int
    identity: tuple[int, int]
    steps: list[str] = field(default_factory=list)
    failed: bool = False
    unsafe: bool = False

    def observe(self, event):
        if self.unsafe:
            return
        kind = event.get("event")
        if self.failed:
            self.unsafe = True
        elif kind == "init" and not self.steps and event.get("conversation_id") == self.sid:
            return
        elif kind == "step_update":
            step = event.get("step_update")
            if (not isinstance(step, dict) or len(self.steps) >= 3 or step.get("conversation_id") != self.sid
                    or step.get("step_index") != self.last + len(self.steps) + 1
                    or step.get("state") != "DONE" or step.get("text_delta")):
                self.unsafe = True
            else:
                self.steps.append(step.get("step_type"))
        elif kind == "result":
            result = event.get("result")
            self.failed = (isinstance(result, dict) and result.get("conversation_id") == self.sid
                           and result.get("status") == "ERROR" and result.get("response") == "")
            self.unsafe = not self.failed
        else:
            self.unsafe = True

    def eligible(self, state, previous, request, *, interrupted=False):
        switch = state.get("switch_runtime") or {}
        active = state.get("active")
        if (self.unsafe or not active or active == previous
                or state.get("pending_relay_switch") or not state.get("shared_conversations")
                or switch.get("status") != "ready" or switch.get("reason") != "quota"
                or switch.get("trigger") != "relay" or switch.get("request_id") != request
                or switch.get("active") != active or switch.get("previous_active") != previous):
            return False
        # Known AGY 1.5.30 trajectories only. Do not infer safety from silence.
        if interrupted:
            return not self.failed and self.steps in (["user_input"], ["user_input", "system_message"])
        return self.failed and self.steps in (["user_input", "error_message"],
                                              ["user_input", "system_message", "error_message"])

    def saved(self, home, prompt):
        # AGY stores the text as a length-delimited protobuf field. Include
        # the field key and byte count so a substring alone cannot match.
        text = prompt.encode()
        size = len(text)
        prefix = bytearray([0x12])
        while size >= 128:
            prefix.append((size & 127) | 128)
            size >>= 7
        prefix.append(size)
        try:
            source = (home / CONVERSATIONS).resolve() / f"{self.sid}.db"
            identity = source.stat()
            if (source != self.source or source.resolve() != source
                    or (identity.st_dev, identity.st_ino) != self.identity):
                return False
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
                rows = db.execute("""SELECT idx, step_type, status,
                                     CASE WHEN step_type=14 THEN instr(step_payload, ?) ELSE 0 END
                                     FROM steps WHERE idx>? ORDER BY idx LIMIT 4""",
                                  (bytes(prefix) + text, self.last)).fetchall()
            kinds = [STEP_TYPES.get(kind) for kind in self.steps]
            return (None not in kinds and bool(rows) and bool(rows[0][3]) and
                    [row[:3] for row in rows] == [(self.last + i, kind, 3) for i, kind in enumerate(kinds, 1)])
        except (OSError, sqlite3.Error):
            return False
