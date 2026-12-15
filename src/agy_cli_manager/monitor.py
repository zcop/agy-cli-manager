"""One scheduled refresh and log watcher per manager root, independent of relay."""
from __future__ import annotations

import json
import os
import select
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import manager, watch

if os.name == "posix":
    import fcntl


def _open(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        os.close(fd)
        raise ValueError("Monitor files must be private regular files owned by this user.")
    if info.st_mode & 0o077:
        os.fchmod(fd, 0o600)
    return os.fdopen(fd, "r+", encoding="utf-8")


@contextmanager
def _control(paths):
    """Serialize lifecycle changes separately from the account and scheduler locks."""
    if os.name != "posix":
        raise ValueError("Detached monitoring requires a Unix terminal.")
    with _open(paths.root / "monitor.json") as control:
        fcntl.flock(control, fcntl.LOCK_EX)
        try:
            record = json.load(control)
        except ValueError:
            record = {}
        yield control, record if isinstance(record, dict) else {}


def _publish(control, **record):
    control.seek(0)
    json.dump(record, control)
    control.truncate()
    control.flush()


def _claim(paths):
    """A live scheduler holds this lock even during handoff to its child."""
    lease = _open(paths.root / "monitor.lock")
    try:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lease.close()
        return None
    return lease


def status(paths, *, stop=False):
    """Never signal a PID from disk. Ask the current owner to finish its check."""
    if not (paths.root / "monitor.json").exists():
        return {"status": "stopped", "pid": None}
    with _control(paths) as (control, record):
        lease = _claim(paths)
        if lease:
            lease.close()
            return {"status": "stopped", "pid": None}
        if stop and record.get("status") == "running":
            record["status"] = "stopping"
            _publish(control, **record)
        return {"status": record.get("status", "unknown"), "pid": record.get("pid")}


def stop(paths):
    result = status(paths, stop=True)
    deadline = time.monotonic() + 2
    while result["status"] == "stopping" and time.monotonic() < deadline:
        time.sleep(.05)
        result = status(paths)
    return result


def _launch(paths, lease):
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as ready:
        try:
            # Use the installed package or the same source checkout, irrespective
            # of the project directory where the user opened the dashboard.
            child = subprocess.Popen(
                [sys.executable, "-B", "-m", "agy_cli_manager.monitor",
                 str(paths.root.resolve()), str(lease.fileno()), str(write_fd)],
                cwd=Path(__file__).resolve().parents[1], start_new_session=True,
                pass_fds=(lease.fileno(), write_fd), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, umask=0o077,
            )
        finally:
            os.close(write_fd)
        if not select.select([ready], [], [], 5)[0] or ready.read(1) != b"1":
            child.kill()
            child.wait()
            raise ValueError("Monitor startup failed. The dashboard can keep monitoring.")
    # Library callers may outlive the detached worker.
    threading.Thread(target=child.wait, daemon=True).start()
    return child.pid


class Session:
    """Only the scheduling owner performs automatic work. Other UIs read manager state."""

    def __init__(self, paths):
        self.paths = paths
        self.lease = None
        self.view = {}
        self.background = False

    def close(self):
        if self.lease:
            self.lease.close()
            self.lease = None

    def connect(self):
        if self.lease:
            return
        with _control(self.paths) as (control, record):
            self.lease = _claim(self.paths)
            if self.lease:
                _publish(control, status="dashboard", pid=os.getpid())
                self.background = False
            else:
                self.background = record.get("status") == "running"
                self.view = record.get("view") if self.background else {}

    def detach(self, view=None):
        """Start only on explicit request. Keep foreground ownership on startup failure."""
        with _control(self.paths) as (control, record):
            if not self.lease:
                self.lease = _claim(self.paths)
            if self.lease:
                pid = _launch(self.paths, self.lease)
                record = dict(status="running", pid=pid)
            elif record.get("status") != "running":
                raise ValueError("Another dashboard is monitoring or the monitor is stopping.")
            if view is not None:
                record["view"] = view
            _publish(control, **record)
            # The child inherited this open file description. Closing our copy
            # leaves its lease intact, unlike an explicit LOCK_UN.
            self.close()
            self.background = True
            return {"status": "running", "pid": record["pid"]}


def start(paths):
    manager.ensure_layout(paths)
    session = Session(paths)
    try:
        return session.detach()
    finally:
        session.close()


def _tick(paths, backoff, still_running=None):
    """Read local flags each pass. Only a due, enabled account can cause a live check."""
    state = manager.load_state(paths)
    features = manager._feature_flags(state)
    if features["log-watch"]:
        try:
            watch.poll_quota_logs(paths, rotate=True)
        except (OSError, ValueError):
            # Log access can fail independently of scheduled usage checks.
            pass
    if features["auto-refresh"]:
        # The log watcher can change the active account and may have waited
        # for a profile lock while a stop or feature change was requested.
        if features["log-watch"]:
            state = manager.load_state(paths)
        state = manager.sync_state_from_disk(paths, state)
        target, _ = manager._pick_auto_refresh_target(state, manager.utc_now(), backoff)
        if target and (still_running is None or still_running()):
            try:
                manager._refresh_usage(paths, target, scheduled=True)
                backoff.pop(target, None)
            except (ValueError, OSError, subprocess.SubprocessError):
                backoff[target] = time.time() + 60


def _run(paths, lease_fd, ready_fd):
    def still_running():
        with _control(paths) as (_, record):
            return record.get("pid") == os.getpid() and record.get("status") == "running"

    os.set_inheritable(lease_fd, False)
    with os.fdopen(lease_fd, "r+"):
        os.write(ready_fd, b"1")
        os.close(ready_fd)
        backoff = {}
        while paths.state_file.is_file() and still_running():
            try:
                _tick(paths, backoff, still_running)
            except (OSError, ValueError):
                # An inaccessible profile or a feature toggled during a poll
                # must not expose credentials or terminate the other checks.
                pass
            time.sleep(1)


if __name__ == "__main__":
    _run(manager.build_paths(Path(sys.argv[1])), int(sys.argv[2]), int(sys.argv[3]))
