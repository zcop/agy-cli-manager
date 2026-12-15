"""Read native AGY NDJSON. Keep optional display events separate from replies."""
from contextlib import contextmanager
import json
import os
import selectors
import subprocess
from time import monotonic
from uuid import UUID

from .coordination import SwitchInterrupted
from .quota import WorkerFailure, classify


QUIET_SECONDS = 300

# Compact labels omit raw names and arguments, which can contain private
# data. A tool request alone does not mean it was approved.
TOOL_LABELS = {
    "read_file": "File read",
    "view_file": "File read",
    "write_file": "File write",
    "write_to_file": "File write",
    "edit_file": "File edit",
    "replace_file_content": "File edit",
    "multi_replace_file_content": "File edit",
    "list_dir": "Directory listing",
    "find_by_name": "File search",
    "grep_search": "Text search",
    "run_command": "Shell command",
    "search_web": "Web search",
    "manage_task": "Task update",
    "update_steps": "Plan update",
    "invoke_subagent": "Subagent",
    "define_subagent": "Subagent setup",
    "manage_subagents": "Subagent update",
    "swarm": "Subagents",
    "run_workflow": "Workflow",
    "send_message": "Message",
    "schedule": "Scheduling",
    "call_mcp_tool": "MCP tool",
}


class ToolActivity:
    """Report each backend action once, even when it has several updates."""

    def __init__(self, notify, chat=None):
        self.notify = chat.activity if chat else notify
        self.chat = chat
        self.seen = {}

    def report(self, key, name, parameters=None, *, failed=False):
        if not self.notify:
            return
        # A failure can arrive without parameters. Retain only the display
        # label, never the arguments. None marks an already reported failure.
        if key in self.seen:
            label = self.seen[key]
            if not failed or label is None:
                return
        else:
            if not isinstance(name, str) or name in ("ask_question", "request_permission", "ask_permission",
                                                      "ask_custom_permission"):
                return
            label = TOOL_LABELS.get(name, "Backend tool")
            if self.chat:
                label = self.chat.tool_label(name, parameters, label)
        self.seen[key] = None if failed else label
        self.notify(label + (" failed" if failed else ""))


class TurnTimer:
    """One optional work limit per prompt, independent of silence and user input."""

    def __init__(self, timeout=None, *, on_quiet=None):
        self.timeout = timeout
        self.last_event = monotonic()
        self.deadline = self.last_event + timeout if timeout else None
        self.on_quiet = on_quiet

    @classmethod
    def for_worker(cls, timeout):
        return timeout if isinstance(timeout, cls) else cls(timeout)

    def check(self):
        if self.deadline is not None and monotonic() >= self.deadline:
            raise subprocess.TimeoutExpired("agy", self.timeout)

    @contextmanager
    def pause(self):
        self.check()
        start = monotonic()
        try:
            yield
        finally:
            self.last_event = monotonic()
            if self.deadline is not None:
                self.deadline += self.last_event - start

    def check_quiet(self):
        # Emit at most one informational notice, never a synthetic worker event.
        if self.on_quiet and monotonic() - self.last_event >= QUIET_SECONDS:
            self.on_quiet()
            self.on_quiet = None


def write_input(proc, data):
    """Distinguish a closed AGY input pipe from a disconnected frontend."""
    try:
        return os.write(proc.stdin.fileno(), data)
    except BrokenPipeError as exc:
        raise WorkerFailure("exited") from exc


def events(proc, timeout, peer=None, *, input_data=None, rpc_id=None, stop=None):
    timer = TurnTimer.for_worker(timeout)
    buf = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        if input_data is not None:
            os.set_blocking(proc.stdin.fileno(), False)
            remaining_input = memoryview(input_data)
            selector.register(proc.stdin, selectors.EVENT_WRITE)
        if peer is not None:
            selector.register(peer, selectors.EVENT_READ)
        if stop is not None:
            selector.register(stop, selectors.EVENT_READ)
        while True:
            timer.check()
            wait = .5 if timer.deadline is None else min(.5, timer.deadline - monotonic())
            ready = selector.select(max(0, wait))
            # Tools may inherit stdout, keeping the pipe open after AGY
            # exits. Give any buffered result or switch notification priority.
            if not ready and proc.poll() is not None:
                ready = selector.select(0)
                if not ready:
                    raise WorkerFailure("exited")
            # A disconnect always wins. Do not interrupt a tool or a partial
            # response and then infer from a truncated stream that it was safe.
            if any(key.fileobj is peer for key, _ in ready):
                raise ConnectionAbortedError("Frontend disconnected")
            if any(key.fileobj is stop for key, _ in ready):
                if buf or any(key.fileobj is proc.stdout for key, _ in ready):
                    raise ConnectionAbortedError("Ambiguous worker output during failover")
                # A tool may still hold stdout open after a crash. Only a live
                # worker can be interrupted by this switch and resume its turn.
                if proc.poll() is not None:
                    raise WorkerFailure("exited")
                raise SwitchInterrupted
            if not ready:
                timer.check()
                timer.check_quiet()
            for key, _ in ready:
                if key.fileobj is proc.stdin:
                    count = write_input(proc, remaining_input)
                    remaining_input = remaining_input[count:]
                    if not remaining_input:
                        selector.unregister(proc.stdin)
                    continue
                block = os.read(proc.stdout.fileno(), 65536)
                if not block:
                    if buf.strip():
                        try:
                            last = json.loads(buf)
                        except ValueError as exc:
                            raise WorkerFailure("exited") from exc
                        yield last
                    # A closed output pipe cannot deliver further progress.
                    # Do not block indefinitely if a broken worker stays alive.
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired as exc:
                        raise WorkerFailure("exited") from exc
                    return
                buf.extend(block)
                if len(buf) > 16 * 1024 * 1024:
                    raise ValueError("Oversize worker event")
                while (end := buf.find(b"\n")) >= 0:
                    line = buf[:end]
                    del buf[:end + 1]
                    if line.strip():
                        event = json.loads(line)
                        timer.last_event = monotonic()
                        terminal = (event.get("event") == "result" if rpc_id is None
                                    else "method" not in event and event.get("id") == rpc_id)
                        if input_data is not None and terminal:
                            if remaining_input or buf.strip():
                                raise ValueError("Unexpected AGY turn boundary")
                            yield event
                            return
                        yield event


def response(events, previous, turn=None, emit=None, *, on_activity=None, on_update=None, chat=None):
    sid = previous
    result = None
    failure = "unknown"
    activity = ToolActivity(on_activity, chat)
    active_text = []
    checkpoint = getattr(turn, "checkpoint", None)
    for event in events:
        if checkpoint is not None:
            checkpoint.observe(event)
        if event.get("event") == "error":
            failure = classify(event.get("error"))
            if on_update and event.get("conversation_id", sid) == sid:
                on_update("Error", {k: v for k, v in event.items() if k != "event"})
        elif "result" in event:
            if result is not None:
                raise ValueError("Duplicate result")
            result = event["result"]
            if on_update and (not sid or result.get("conversation_id", sid) == sid):
                # The final answer is delivered once by the request handler.
                details = {k: v for k, v in result.items() if k != "response" or result.get("status") != "SUCCESS"}
                on_update("Result", details)
        elif event.get("event") == "init":
            initialized = str(UUID(event["conversation_id"]))
            if sid and initialized != sid:
                raise ValueError("Unexpected backend session change")
            sid = initialized
            if turn:
                turn.initialized(sid)
            if on_update:
                on_update("Session", {k: v for k, v in event.items() if k != "event"})
        elif (emit or on_activity or on_update or chat) and event.get("event") == "step_update":
            step = event["step_update"]
            kind, state = step.get("step_type"), step.get("state")
            current = sid and step.get("conversation_id") == sid and result is None
            answer = kind == "agent_response" and state in ("ACTIVE", "DONE")
            if current and chat and kind == "thinking":
                chat.thinking(step.get("text_delta"))
            if current and on_update and not answer:
                if kind == "thinking" and isinstance(step.get("text_delta"), str):
                    on_update("thinking", step["text_delta"])
                else:
                    on_update(kind or "Step", {k: v for k, v in step.items()
                                               if k not in ("conversation_id", "step_type")})
            if kind == "tool":
                key = step.get("step_index")
                if current and type(key) is int and key >= 0 and state in ("ACTIVE", "DONE", "ERROR"):
                    if turn is not None:
                        turn.saw_tool = True
                        if state == "ERROR":
                            turn.tool_error = True
                    info = step.get("tool_info")
                    params = info.get("parameters") if isinstance(info, dict) else None
                    activity.report(key, step.get("tool_name"), params, failed=state == "ERROR")
                continue
            if not answer:
                continue
            if not current:
                raise ValueError("Unexpected streaming session")
            text = step.get("text_delta")
            if state == "DONE":
                # A fast step may arrive entirely on DONE. Slower ones can
                # send just a trailing newline or repeat the streamed text.
                if active_text and text == "".join(active_text):
                    text = None
                active_text.clear()
            elif isinstance(text, str) and text:
                active_text.append(text)
            if emit and isinstance(text, str) and text:
                emit(text)
            if on_update:
                # Preserve extra information without inserting a heading
                # between every pair of assistant text fragments.
                extra = {k: v for k, v in step.items()
                         if k not in ("conversation_id", "step_index", "step_type", "state", "text_delta")}
                if extra:
                    on_update("Response", extra)
        elif on_update and event.get("conversation_id", sid) == sid and result is None:
            on_update(event.get("event") or "Update", {k: v for k, v in event.items() if k != "event"})
    if result is None and failure == "unknown":
        raise WorkerFailure("exited")
    if not result or result.get("status") != "SUCCESS":
        kind = classify(result.get("error", result)) if result else "unknown"
        raise WorkerFailure(failure if kind == "unknown" else kind)
    if not isinstance(result.get("response"), str):
        raise ValueError("Invalid backend result")
    actual = str(UUID(result["conversation_id"]))
    if sid and actual != sid:
        raise ValueError("Unexpected backend session change")
    return actual, result["response"]
