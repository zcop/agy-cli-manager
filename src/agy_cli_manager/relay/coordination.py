"""Coordinate foreground relay processes sharing one manager root on Linux."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import socket
from time import monotonic, sleep
from uuid import UUID, uuid4

from agy_cli_manager.manager import ensure_layout
from .sessions import TurnBlocked


class SwitchInterrupted(Exception):
    """A verified switch asked this owner to retire its own running worker."""


@contextmanager
def admission(paths):
    """Exclude ordinary manager mutations, then serialize relay state changes.

    Take these locks in this order everywhere. Only worker execution releases
    the admission lock. Never upgrade a shared manager lock in place.
    """
    import fcntl

    ensure_layout(paths)
    root = paths.root / "relay"
    root.mkdir(mode=0o700, exist_ok=True)
    with paths.lock_file.open("a+") as manager, (root / "admission.lock").open("a+") as gate:
        fcntl.flock(manager, fcntl.LOCK_SH)
        fcntl.flock(gate, fcntl.LOCK_EX)
        with ExitStack() as claims:
            yield Group(root, gate, claims)


class Group:
    def __init__(self, root: Path, gate, claims: ExitStack):
        self.root = root
        self.gate = gate
        self.directory = root / "active"
        self.barrier = root / "workers.lock"
        self.turns = root / "turns.lock"
        self.claims = claims
        self.trigger = None

    def claim(self, sid):
        """Hold a single writer across workspaces, including through recovery."""
        import fcntl

        directory = self.root / "writers"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / str(UUID(sid))
        writer = self.claims.enter_context(path.open("a+"))
        try:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise TurnBlocked("This conversation is busy in another frontend. Your message stayed local.") from exc
        # Only the successful claimant may unlink, while still holding admission.
        self.claims.callback(path.unlink, missing_ok=True)

    def busy(self):
        """Check for unfinished turns under admission, including owners reporting failures."""
        import fcntl

        # A frontend launched before the upgrade holds only workers.lock.
        # Admission prevents a new turn from starting between the two checks.
        for path in (self.turns, self.barrier):
            with path.open("a+") as lease:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
        return False

    @contextmanager
    def running(self, turn):
        """Own a switch notification endpoint only while executing this turn."""
        import fcntl
        from .persistent import _address

        self.directory.mkdir(mode=0o700, exist_ok=True)
        name = str(uuid4())
        self.trigger = None
        with (self.turns.open("a+") as turns, self.barrier.open("a+") as lease,
              socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as stop):
            stop.setblocking(False)
            with _address(self.directory, name) as address:
                stop.bind(address)
            try:
                turn.stop = stop
                # A graceful switch must wait until this owner has reacquired
                # admission to save its result or handle a quota failure. The
                # existing shutdown barrier is released earlier for failover.
                fcntl.flock(turns, fcntl.LOCK_SH)
                fcntl.flock(lease, fcntl.LOCK_SH)
                fcntl.flock(self.gate, fcntl.LOCK_UN)
                try:
                    yield
                finally:
                    # The owner has reaped its worker or parked it for normal
                    # idle retirement. Release before waiting for the switch.
                    fcntl.flock(lease, fcntl.LOCK_UN)
                    fcntl.flock(self.gate, fcntl.LOCK_EX)
                    try:
                        self.trigger = str(UUID(bytes=stop.recv(17)))
                    except BlockingIOError:
                        pass
            finally:
                turn.stop = None
                (self.directory / name).unlink(missing_ok=True)

    def interrupt(self, request):
        """Called under admission after both quota and standby verification."""
        import fcntl
        from .persistent import _address

        token = UUID(request).bytes
        if self.directory.exists():
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                sender.setblocking(False)
                for path in self.directory.iterdir():
                    with _address(self.directory, str(UUID(path.name))) as address:
                        try:
                            sender.sendto(token, address)
                        except ConnectionRefusedError:
                            # Socket left by a dead owner. A live owner must
                            # still release its shared lease below.
                            if path.is_socket():
                                path.unlink(missing_ok=True)
        deadline = monotonic() + 5
        with self.barrier.open("a+") as lease:
            while True:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    if monotonic() >= deadline:
                        raise TimeoutError("Relay workers did not stop before switching")
                    sleep(.01)
