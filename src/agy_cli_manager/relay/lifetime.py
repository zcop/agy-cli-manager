"""Linux relay lifetime guards. Helpers run without importing project code."""
from contextlib import contextmanager
import os
import select
import signal
import subprocess
import sys


RECOVERY = ("Check agy-cli-manager relay sessions and any tool effects before resuming. "
            "Reopen with agy-cli-manager relay run.")


@contextmanager
def guard_frontend(directory):
    """Arrange cleanup before a private history snapshot is created."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        guard = subprocess.Popen(
            [sys.executable, "-I", "-S", __file__, "frontend", str(fd), directory],
            pass_fds=(fd,), start_new_session=True, env={}, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
    finally:
        os.close(fd)
    with guard:
        if guard.stdout.read(1) != b"1":
            raise RuntimeError("Could not protect temporary frontend history.")
        try:
            yield
        finally:
            # On a regular exit TemporaryDirectory still owns cleanup. Only
            # an abrupt death closes the pipe without writing this byte.
            guard.stdin.write(b"1")
            guard.stdin.close()


def _watch_frontend(fd, path):
    import shutil

    os.write(1, b"1")
    if not os.read(0, 1):
        # Never remove a directory substituted at the old temporary path.
        try:
            if os.path.samestat(os.fstat(fd), os.stat(path, follow_symlinks=False)):
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass
        print("\nThe chat closed because the relay launcher stopped unexpectedly.", RECOVERY, file=sys.stderr)


def start_worker(command, env, **options):
    """Keep the AGY PID and its private process group across exec."""
    return subprocess.Popen(
        [sys.executable, "-I", "-S", __file__, "worker", str(os.getpid()), *command],
        env=env, start_new_session=True, stderr=subprocess.DEVNULL, **options,
    )


def _watch_processes(owner):
    """Pin the original processes before AGY starts, even on older kernels."""
    pid = os.getpid()
    try:
        relay = os.pidfd_open(owner)
        worker = os.pidfd_open(pid)
    except (AttributeError, OSError):
        # A descriptor opened once in procfs cannot follow a reused PID.
        status = os.open(f"/proc/{owner}/stat", os.O_RDONLY)

        def relay_died():
            import time
            while True:
                try:
                    state = os.pread(status, 4096, 0).rpartition(b") ")[2][:1]
                except OSError:
                    return True
                if state in (b"", b"Z", b"X"):
                    return True
                if os.getppid() != pid:
                    return False
                time.sleep(.25)

        return relay_died
    poll = select.poll()
    poll.register(relay, select.POLLIN)
    poll.register(worker, select.POLLIN)
    return lambda: any(fd == relay for fd, _ in poll.poll())


def _exec_worker(owner, command):
    # Only this fresh single-threaded interpreter forks. Running Python in a
    # preexec_fn of the multithreaded relay can deadlock before exec.
    if os.getsid(0) != os.getpid() or os.getppid() != owner:
        sys.exit(1)
    relay_died = _watch_processes(owner)
    if os.getppid() != owner:
        sys.exit(1)
    if os.fork() == 0:
        for fd in (0, 1, 2):
            os.close(fd)
        if relay_died():
            # Membership pins this group even if AGY exited concurrently.
            # No process ID read from a registry is ever signalled.
            os.killpg(0, signal.SIGKILL)
        os._exit(0)
    os.execvp(command[0], command)


if __name__ == "__main__":
    if sys.argv[1] == "terminal":
        # The interactive child has its own controlling terminal. It never
        # inherits the host review channel or the user's real terminal.
        import fcntl
        import termios

        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        os.execv(sys.argv[2], sys.argv[2:])
    if sys.argv[1] == "frontend":
        _watch_frontend(int(sys.argv[2]), sys.argv[3])
    elif sys.argv[1] == "worker":
        _exec_worker(int(sys.argv[2]), sys.argv[3:])
