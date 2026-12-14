"""Limit diagnostics in the relay's disposable Linux frontend only."""
from contextlib import contextmanager
import os
from pathlib import Path
import select
import tempfile
import threading

LIMIT = 512 * 1024


class DiagnosticBuffer:
    """Fixed-size ring retaining the most recent diagnostic bytes."""

    def __init__(self, limit=LIMIT):
        if limit <= 0:
            raise ValueError("Diagnostic buffer size must be positive")
        self._data = bytearray(limit)
        self._end = 0
        self._size = 0
        self._lock = threading.Lock()

    def append(self, line):
        capacity = len(self._data)
        line = line[-capacity:]
        with self._lock:
            first = min(len(line), capacity - self._end)
            self._data[self._end:self._end + first] = line[:first]
            self._data[:len(line) - first] = line[first:]
            self._end = (self._end + len(line)) % capacity
            self._size = min(capacity, self._size + len(line))

    def snapshot(self):
        with self._lock:
            return bytes(self._data[self._end:self._size] + self._data[:self._end])


def _lines(fd, stop, limit):
    pending = b""
    # On shutdown, drain queued bytes without waiting for inherited writers.
    remaining = 1024 * 1024
    while remaining > 0:
        if not stop.is_set() and not select.select([fd], [], [], 0.1)[0]:
            continue
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            break
        if stop.is_set():
            remaining -= len(chunk)
        pending += chunk
        start = 0
        while start < len(pending):
            end = pending.find(b"\n", start, start + limit)
            if end < 0 and len(pending) - start < limit:
                break
            cut = end + 1 if end >= 0 else start + limit
            yield pending[start:cut]
            start = cut
        pending = pending[start:]
    if pending:
        yield pending


def _drain(fd, stop, buffer):
    seen = set()
    for line in _lines(fd, stop, 64 * 1024):
        if b"TRAJ_STORAGE_V1_READONLY:" in line:
            kind = "trajectory"
        elif (b"/antigravity-cli/conversations/" in line and b"read-only file system" in line
              and (b"stager.go:" in line or b"errorreport.go:" in line)):
            kind = "conversation"
        else:
            kind = None
        if kind:
            if kind in seen:
                continue
            seen.add(kind)
            line = line.rstrip(b"\n") + b" [relay: suppressing repeated read-only errors]\n"
        buffer.append(line)


@contextmanager
def frontend_logs(args: list[str], *, limit=LIMIT):
    """Keep an explicit native log destination under the caller's control."""
    if any(arg.partition("=")[0] in ("--log-file", "-log-file") for arg in args):
        yield args, None
        return
    buffer = DiagnosticBuffer(limit)
    with tempfile.TemporaryDirectory() as tmp:
        pipe = Path(tmp) / "frontend.log"
        os.mkfifo(pipe, 0o600)
        # Keep a writer open until the frontend exits, including during startup.
        stop = threading.Event()
        fd = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
        try:
            thread = threading.Thread(target=_drain, args=(fd, stop, buffer), daemon=True)
            thread.start()
            try:
                yield ["--log-file", str(pipe), *args], buffer
            finally:
                stop.set()
                thread.join()
        finally:
            os.close(fd)
