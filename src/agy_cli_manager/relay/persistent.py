"""Reuse a structured AGY worker between turns while its frontend stays open."""
from contextlib import contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import threading
from time import monotonic
from uuid import UUID

from .lifetime import start_worker
from .stream import events, response


@contextmanager
def _address(directory, name):
    # Linux Unix socket paths are short even when the manager root is deep.
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        yield f"/proc/self/fd/{fd}/{name}"
    finally:
        os.close(fd)


def retire_idle(root, conversation=None):
    """Called under the manager lock. Only the owner ever signals its own child."""
    directory = root / "relay" / "idle"
    if not directory.is_dir():
        return
    names = [str(UUID(conversation))] if conversation else os.listdir(directory)
    for name in names:
        if str(UUID(name)) != name:
            raise ValueError("Unexpected relay control path")
        with socket.socket(socket.AF_UNIX) as client, _address(directory, name) as address:
            client.settimeout(5)
            try:
                client.connect(address)
            except FileNotFoundError:
                continue
            except ConnectionRefusedError:
                # An abandoned socket after a relay crash has no owner.
                path = directory / name
                if path.is_socket():
                    path.unlink(missing_ok=True)
                continue
            if client.recv(1) != b"1":
                raise ValueError("Could not confirm relay worker shutdown")


def _token_version(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _permission_version(path):
    # Ignore unrelated preferences AGY updates during startup.
    try:
        with path.open("rb") as settings:
            config = json.load(settings)
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        return object()  # Let a fresh AGY handle invalid settings.
    if not isinstance(config, dict):
        return object()
    rules = config.get("permissions")
    if not rules:
        return None
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).digest()


def _identity(command, env):
    profile = Path(env["HOME"]) / ".gemini/antigravity-cli"
    # AGY owns permission evaluation. Reload its profile after permission edits
    # without copying grants into relay state or another account.
    return (tuple(command), env.copy(), Path.cwd(),
            _token_version(profile / "antigravity-oauth-token"),
            _permission_version(profile / "settings.json"))


class PersistentWorker:
    """Single owner. Calls are serialized by the foreground request handler."""

    def __init__(self, root, registration=None, *, idle_seconds=300):
        self.root = root
        self.registration = registration
        self.idle_seconds = idle_seconds
        self.proc = self.thread = self.wake = None
        self.sid = self.identity = None
        self._idle_exit = threading.Event()

    def take_idle_exit(self):
        """Consume an unexpected idle exit once, even after a fresh worker starts."""
        if not self._idle_exit.is_set():
            return False
        self._idle_exit.clear()
        return True

    def _stop(self, *, abort=False):
        proc = self.proc
        if proc is None:
            return
        try:
            with suppress(BrokenPipeError):
                proc.stdin.close()
            if not abort:
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=1)
            if abort or proc.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        finally:
            proc.stdout.close()
            self.proc = self.identity = self.sid = None
            if self.registration:
                self.registration.publish()

    def _idle(self, listener, wake, path):
        with listener, wake:
            client = None
            try:
                deadline = monotonic() + self.idle_seconds
                while True:
                    # A tool may keep stdout open after its worker exits.
                    wait = min(.5, max(0, deadline - monotonic()))
                    ready, _, _ = select.select([listener, wake, self.proc.stdout], [], [], wait)
                    if listener in ready:
                        client, _ = listener.accept()
                        break
                    if wake in ready and wake.recv(1) != b"1":
                        break  # Explicit close.
                    if self.proc.poll() is not None:
                        self._idle_exit.set()
                        break
                    if self.proc.stdout in ready:
                        # Retire unexpected output, but only report EOF as an exit.
                        if not self.proc.stdout.read(1):
                            self._idle_exit.set()
                        break
                    if wake in ready:
                        return
                    if monotonic() >= deadline:
                        break
                self._stop()
            finally:
                path.unlink(missing_ok=True)
                if client:
                    with client, suppress(OSError):
                        client.sendall(b"1" if self.proc is None else b"0")

    def _park(self):
        directory = self.root / "relay" / "idle"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / self.sid
        listener = socket.socket(socket.AF_UNIX)
        read = None
        bound = False
        try:
            read, self.wake = socket.socketpair()
            with _address(directory, self.sid) as address:
                listener.bind(address)
                bound = True
            listener.listen(1)
            if self.registration:
                self.registration.publish({"pid": self.proc.pid, "request": None, "state": "idle",
                                           "started_at": self.started_at})
            self.thread = threading.Thread(target=self._idle, args=(listener, read, path), daemon=True)
            self.thread.start()
        except BaseException:
            if bound:
                path.unlink(missing_ok=True)
            listener.close()
            if read is not None:
                read.close()
                self.wake.close()
            self.thread = None
            raise

    def _take(self, *, reuse=False):
        if self.thread:
            if reuse:
                with suppress(OSError):
                    self.wake.sendall(b"1")
            self.wake.close()
            self.thread.join()
            self.thread = None

    def close(self):
        self._take()
        self._stop()

    def _progress(self, phase, *, confirmation_id=None):
        if self.registration and self._busy.get("phase") != phase:
            self._busy["phase"] = phase
            if phase == "confirmation":
                from agy_cli_manager.manager import utc_now

                # Publish only the single-use reference. The operation stays
                # in memory and the next phase drops both fields.
                self.registration.publish(dict(self._busy, confirmation_id=confirmation_id,
                                               confirmation_at=utc_now().isoformat()))
            else:
                self.registration.publish(self._busy)

    def _arguments(self, command, previous):
        args = [*command, "--input-format", "stream-json", "--output-format", "stream-json"]
        if previous:
            args += ["--conversation", previous]
        return args

    def _exchange(self, prompt, previous, timeout, turn, emit, peer, on_activity, on_update, chat):
        payload = {"event": "user", "message": {"role": "user", "content": prompt}}
        data = json.dumps(payload, ensure_ascii=False).encode() + b"\n"
        records = events(self.proc, timeout, peer, input_data=data, stop=getattr(turn, "stop", None))
        return response(records, previous, turn, emit, on_activity=on_activity, on_update=on_update, chat=chat,
                        progress=getattr(timeout, "progress", None))

    def run(self, command, prompt, previous, env, *, timeout=None, turn=None, emit=None, peer=None,
            on_activity=None, on_update=None, chat=None):
        from agy_cli_manager.manager import utc_now

        identity = _identity(command, env)
        self._take(reuse=True)
        if self.proc and (not previous or self.sid != previous or self.identity != identity):
            self._stop()
        elif self.proc and self.proc.poll() is not None:
            # Exit between the idle thread's wake-up and reuse.
            self._idle_exit.set()
            self._stop()
        if self.proc is None:
            if previous:
                retire_idle(self.root, previous)
            args = self._arguments(command, previous)
            self.proc = start_worker(args, env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
            self.started_at = utc_now().isoformat()
        try:
            if self.registration:
                self._busy = {"pid": self.proc.pid, "request": turn.request, "state": "busy",
                              "started_at": self.started_at}
                self._progress("generating")
            self.sid, text = self._exchange(prompt, previous, timeout, turn, emit, peer, on_activity, on_update, chat)
            self.identity = identity
            result = self.sid, text
            if not self.idle_seconds:
                self._stop()
                return result
            try:
                self._park()
            except OSError:
                # The turn succeeded. If no control socket is available, expire now.
                self._stop()
            return result
        except BaseException:
            self._stop(abort=True)
            raise
