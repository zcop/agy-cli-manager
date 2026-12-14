"""Local foreground relay registration. An open lock proves the owner is alive."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import socket
import stat
import threading
from uuid import UUID, uuid4

from agy_cli_manager.manager import load_state, parse_timestamp, utc_now, get_switch_mode
from agy_cli_manager.quota_policy import normalize_policy
from agy_cli_manager.watch import get_log_watch_snapshot


class Registration:
    def __init__(self, state, *, failover=False, continuation_mode="text"):
        self.failover = failover
        self.continuation_mode = continuation_mode if failover else "off"
        self.stopped = False
        self.frontend_socket = None
        self.directory = state / "running"
        self.id = str(uuid4())
        self.slot = self.directory / self.id
        self.info = self.slot.with_suffix(".json")
        self.started = utc_now().isoformat()

    def bind_frontend(self, path):
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISSOCK(info.st_mode):
            raise ValueError("Expected the private frontend socket")
        self.frontend_socket = [info.st_dev, info.st_ino]
        self.publish()

    def publish(self, worker=None):
        scratch = self.slot.with_suffix(".tmp")
        scratch.write_text(json.dumps({"id": self.id, "relay_pid": os.getpid(), "stopped": self.stopped,
                                       "frontend_socket": self.frontend_socket,
                                       "started_at": self.started, "worker": worker, "failover": self.failover,
                                       "continuation_mode": self.continuation_mode}))
        scratch.replace(self.info)

    @contextmanager
    def active(self):
        import fcntl

        self.directory.mkdir(mode=0o700, exist_ok=True, parents=True)
        with self.slot.open("x") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                self.publish()
                yield self
            finally:
                self.info.unlink(missing_ok=True)
                self.slot.with_suffix(".tmp").unlink(missing_ok=True)
                self.slot.unlink(missing_ok=True)

    @contextmanager
    def cancellable(self, request, peer):
        """Interrupt only this IPC reader. Leave the write half open for recovery instructions."""
        from .persistent import _address

        name = str(UUID(request)) + ".cancel"
        with socket.socket(socket.AF_UNIX) as listener, _address(self.directory, name) as address:
            listener.bind(address)
            try:
                listener.listen(1)
                wake, done = socket.socketpair()
                with wake, done:
                    def watch():
                        ready = select.select([listener, wake], [], [])[0]
                        if wake in ready:
                            return
                        client, _ = listener.accept()
                        with client:
                            try:
                                peer.shutdown(socket.SHUT_RD)
                                client.sendall(b"ok")
                            except OSError:
                                pass

                    thread = threading.Thread(target=watch, daemon=True)
                    thread.start()
                    try:
                        yield
                    finally:
                        done.close()
                        thread.join()
            finally:
                (self.directory / name).unlink(missing_ok=True)

    @contextmanager
    def worker(self, pid, request):
        self.publish({"pid": pid, "request": request, "state": "busy", "started_at": utc_now().isoformat()})
        try:
            yield
        finally:
            self.publish()


def registrations(state):
    directory = state / "running"
    result = []
    for path in directory.glob("*.json"):
        import fcntl

        try:
            with path.with_suffix("").open("r") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    result.append(json.loads(path.read_text()))
        except (FileNotFoundError, json.JSONDecodeError):
            continue
    return result


def isolated_frontend(entry, root):
    """Match the private bind mount to a live relay, across all its workspaces."""
    try:
        if entry.stat().st_uid != os.getuid():
            return False
        for ns in ("mnt", "net", "pid"):
            if (entry / "ns" / ns).samefile(Path("/proc/self/ns") / ns):
                return False
        app = entry / "root/app"
        if not (entry / "exe").samefile(app / "agy"):
            return False
        info = (app / "relay.sock").lstat()
        if not stat.S_ISSOCK(info.st_mode):
            return False
        identity = [info.st_dev, info.st_ino]
        return any(item.get("frontend_socket") == identity
                   for running in (root / "relay").glob("*/running")
                   for item in registrations(running.parent))
    except (OSError, ValueError, AttributeError, TypeError):
        # Restricted procfs and stale or incomplete registrations cannot
        # establish isolation. Keep the normal credential guard in effect.
        return False


def workers(state):
    return [dict(item["worker"], relay_id=item["id"]) for item in registrations(state) if item["worker"]]


def cancel(state, request):
    """No manager lock. The running turn already owns it."""
    from .persistent import _address

    request = str(UUID(request))
    if not any(w.get("request") == request and w["state"] == "busy" for w in workers(state)):
        raise ValueError("No matching busy request in this workspace.")
    try:
        with socket.socket(socket.AF_UNIX) as client, _address(state / "running", request + ".cancel") as address:
            client.settimeout(2)
            client.connect(address)
            if client.recv(2, socket.MSG_WAITALL) != b"ok":
                raise ConnectionError
    except OSError as exc:
        raise ValueError("Cancellation unconfirmed. Check relay workers and sessions.") from exc


def status(paths, workspace):
    from . import graceful, rules, shared

    state = load_state(paths)
    active = state.get("active")
    meta = state["accounts"].get(active, {})
    checked = parse_timestamp(meta.get("quota_pools_refreshed_at"))
    age = (utc_now() - checked).total_seconds() if checked else None
    policy = normalize_policy(state.get("quota_policy"))
    running = registrations(workspace)
    active_workers = [item["worker"] for item in running if item["worker"]]
    idle = sum(worker.get("state") == "idle" for worker in active_workers)
    switch = state.get("switch_runtime") or {}
    history = state.get("switch_history") or []
    waiting = graceful.status(state)
    decision = rules.decision(state, rules.get_rule(state))
    return {
        "frontends": len(running),
        "stopped_frontends": sum(bool(item.get("stopped")) for item in running),
        "workers": len(active_workers),
        "idle_workers": idle,
        "busy_workers": len(active_workers) - idle,
        "failover_frontends": sum(bool(item.get("failover")) for item in running),
        "tool_continuation_frontends": sum(item.get("continuation_mode") == "tools" for item in running),
        "text_continuation_frontends": sum(item.get("continuation_mode") == "text" for item in running),
        "live_restart_required": get_log_watch_snapshot(paths)["restart_required"],
        "active_account": active,
        "switch_mode": get_switch_mode(state),
        "switch_pending": bool(state.get("pending_relay_switch")) or switch.get("status") == "switching",
        "graceful_switch": waiting["status"],
        "graceful_wait": waiting.get("wait"),
        "graceful_quota_source": decision.source,
        "graceful_matches": bool(decision.low_readings),
        "graceful_action": decision.action,
        "switch_blocked_reason": waiting.get("reason"),
        "switch_blocked_family": waiting.get("family"),
        "switch_blocked_trigger": waiting.get("trigger"),
        "switch_blocked_reset_at": waiting.get("reset_at"),
        "pending_relay_target": (state.get("pending_relay_switch") or {}).get("target"),
        "last_switch_outcome": history[-1].get("outcome") if history else None,
        "quota_age_seconds": int(age) if age is not None else None,
        "quota_fresh": age is not None and 0 <= age <= policy["max_age_seconds"],
        "shared_history": bool(state.get("shared_conversations")),
        "history_migration_pending": shared.MIGRATION in state,
    }
