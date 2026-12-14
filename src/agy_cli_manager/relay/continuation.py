"""Evidence for a single, in-request continuation after automatic quota failover."""
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import sqlite3

from .history import CONVERSATIONS

# Step type IDs in the observed AGY 1.5.30 history format.
STEP_TYPES = {"user_input": 14, "system_message": 101, "error_message": 17, "agent_response": 15, "tool": 132}
STEP_STATUS = {"ACTIVE": 2, "DONE": 3, "ERROR": 7}
MAX_STEPS = 256


def effective_mode(failover, mode, *, decisions=False):
    """Resolve a launch preference without changing any other frontend's policy."""
    if mode is not None:
        if not failover:
            raise ValueError("--continuation requires --failover.")
        if mode not in ("off", "text", "tools"):
            raise ValueError("Unknown relay continuation mode.")
        if decisions and mode != "off":
            raise ValueError("Automatic resume cannot be used with --decisions. Use --continuation manual.")
    if not failover or decisions:
        return "off"
    return mode or "text"


def checkpoint(home, sid, *, mode="text"):
    """Capture the existing step boundary before AGY starts work. Fail closed."""
    if mode not in ("text", "tools"):
        return None
    try:
        source = (home / CONVERSATIONS).resolve() / f"{sid}.db"
        identity = source.stat()
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            last, = db.execute("SELECT max(idx) FROM steps").fetchone()
        if type(last) is int and last >= 0 and source.resolve() == source:
            return Checkpoint(source, sid, last, (identity.st_dev, identity.st_ino), mode=mode)
    except (OSError, sqlite3.Error):
        pass
    return None


@dataclass
class Checkpoint:
    source: Path
    sid: str
    last: int
    identity: tuple[int, int]
    mode: str = "text"
    steps: list[tuple[str, str]] = field(default_factory=list)
    active_tool: str | None = None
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
            self.unsafe = not self._record(event.get("step_update"))
        elif kind == "result":
            result = event.get("result")
            self.failed = (isinstance(result, dict) and result.get("conversation_id") == self.sid
                           and result.get("status") == "ERROR" and result.get("response") == "")
            self.unsafe = not self.failed
        else:
            self.unsafe = True

    def _record(self, step):
        """Match sequential AGY steps without retaining text, arguments or results."""
        if (not isinstance(step, dict) or step.get("conversation_id") != self.sid
                or step.get("text_delta") or type(step.get("step_index")) is not int):
            return False
        kind, state = step.get("step_type"), step.get("state")
        index = step["step_index"] - self.last
        last = self.steps[-1] if self.steps else None
        if kind == "tool" and self.mode == "tools":
            name = step.get("tool_name")
            info = step.get("tool_info")
            if (not isinstance(name, str) or not name or name in ("ask_question", "request_permission")
                    or not isinstance(info, dict) or info.get("name") != name):
                return False
            if self.active_tool:
                if index != len(self.steps) or name != self.active_tool or state not in ("DONE", "ERROR"):
                    return False
                self.steps[-1] = (kind, state)
                self.active_tool = None
                return True
            if state != "ACTIVE" or last not in (("agent_response", "DONE"), ("tool", "DONE")):
                return False
            self.active_tool = name
        elif self.active_tool or state != "DONE":
            return False
        elif kind == "user_input":
            if last is not None:
                return False
        elif kind == "system_message":
            if last != ("user_input", "DONE"):
                return False
        elif kind == "error_message":
            if last not in (("user_input", "DONE"), ("system_message", "DONE"), ("tool", "DONE")):
                return False
        elif self.mode == "tools" and kind == "agent_response":
            # A tool error is never a checkpoint. AGY must have moved on
            # to a later tool before an interrupted turn can be continued.
            if not last or last[0] not in ("user_input", "system_message", "tool"):
                return False
        else:
            return False
        if index != len(self.steps) + 1 or index > MAX_STEPS:
            return False
        self.steps.append((kind, state))
        return True

    def eligible(self, state, previous, request, *, interrupted=False):
        switch = state.get("switch_runtime") or {}
        active = state.get("active")
        cause = switch.get("reason"), switch.get("trigger")
        # Only an actual stop notice can link a peer to a threshold switch.
        if cause != ("quota", "relay") and not (interrupted and cause == ("threshold", "relay-threshold")):
            return False
        if (self.unsafe or not self.steps or not active or active == previous
                or state.get("pending_relay_switch") or not state.get("shared_conversations")
                or switch.get("status") != "ready" or switch.get("request_id") != request
                or switch.get("active") != active or switch.get("previous_active") != previous):
            return False
        # Known AGY 1.5.30 trajectories only. Do not infer safety from silence.
        if interrupted:
            return not self.failed and self.steps[-1] in (
                ("user_input", "DONE"), ("system_message", "DONE"), ("tool", "ACTIVE"), ("tool", "DONE"))
        return self.failed and self.steps[-1] == ("error_message", "DONE")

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
                                     FROM steps WHERE idx>? ORDER BY idx LIMIT ?""",
                                  (bytes(prefix) + text, self.last, len(self.steps) + 1)).fetchall()
            # A worker stopped by a peer can leave only its last tool active.
            # Never infer completion from a missing event or an extra saved step.
            expected = [(self.last + i, STEP_TYPES[kind], STEP_STATUS[state])
                        for i, (kind, state) in enumerate(self.steps, 1)]
            return bool(rows) and bool(rows[0][3]) and [row[:3] for row in rows] == expected
        except (OSError, sqlite3.Error):
            return False
