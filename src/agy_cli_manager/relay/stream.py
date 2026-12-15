"""Read native AGY NDJSON without exposing internal reasoning or tool payloads."""
import json
import os
import selectors
import subprocess
from time import monotonic
from uuid import UUID

from .coordination import SwitchInterrupted
from .quota import WorkerFailure, classify


def write_input(proc, data):
    """Distinguish a closed AGY input pipe from a disconnected frontend."""
    try:
        return os.write(proc.stdin.fileno(), data)
    except BrokenPipeError as exc:
        raise WorkerFailure("exited") from exc


def events(proc, timeout, peer=None, *, input_data=None, rpc_id=None, stop=None):
    deadline = monotonic() + timeout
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
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("agy", timeout)
            ready = selector.select(min(remaining, .5))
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
                    proc.wait(timeout=max(0, deadline - monotonic()))
                    return
                buf.extend(block)
                if len(buf) > 16 * 1024 * 1024:
                    raise ValueError("Oversize worker event")
                while (end := buf.find(b"\n")) >= 0:
                    line = buf[:end]
                    del buf[:end + 1]
                    if line.strip():
                        event = json.loads(line)
                        terminal = (event.get("event") == "result" if rpc_id is None
                                    else "method" not in event and event.get("id") == rpc_id)
                        if input_data is not None and terminal:
                            if remaining_input or buf.strip():
                                raise ValueError("Unexpected AGY turn boundary")
                            yield event
                            return
                        yield event


def response(events, previous, turn=None, emit=None):
    sid = previous
    result = None
    failure = "unknown"
    checkpoint = getattr(turn, "checkpoint", None)
    for event in events:
        if checkpoint is not None:
            checkpoint.observe(event)
        if event.get("event") == "error":
            failure = classify(event.get("error"))
        elif "result" in event:
            if result is not None:
                raise ValueError("Duplicate result")
            result = event["result"]
        elif event.get("event") == "init":
            initialized = str(UUID(event["conversation_id"]))
            if sid and initialized != sid:
                raise ValueError("Unexpected backend session change")
            sid = initialized
            if turn:
                turn.initialized(sid)
        elif emit and event.get("event") == "step_update":
            step = event["step_update"]
            if step.get("step_type") != "agent_response" or step.get("state") != "ACTIVE":
                continue
            if not sid or step.get("conversation_id") != sid or result is not None:
                raise ValueError("Unexpected streaming session")
            text = step.get("text_delta")
            if isinstance(text, str) and text:
                emit(text)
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
