"""Let a human review a relay operation in the same Linux terminal.

Only an interactive decision chat uses this transport. Outside a review it
copies terminal bytes verbatim. It never parses AGY output, tests readiness
or generates keystrokes. The host receives review requests on a private
socket, independent of the frontend's terminal and HTTP stream.
"""
from contextlib import contextmanager, ExitStack
import errno
import fcntl
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import termios
import threading
import tty

from . import decisions


def _foreground():
    try:
        return (os.isatty(0) and os.isatty(1) and os.path.samestat(os.fstat(0), os.fstat(1))
                and os.tcgetpgrp(0) == os.getpgrp() and os.getenv("TERM") not in (None, "", "dumb"))
    except OSError:
        return False


@contextmanager
def interactive(enabled):
    if not enabled or not _foreground():
        yield None
        return
    with ExitStack() as stack:
        try:
            master, slave = os.openpty()
            stack.callback(os.close, master)
            stack.callback(os.close, slave)
            receiver, sender = socket.socketpair(type=socket.SOCK_SEQPACKET)
            stack.enter_context(receiver)
            stack.enter_context(sender)
            session = Terminal(master, slave, receiver, sender)
        except (OSError, termios.error):
            print("Local terminal review unavailable. Use the manager dashboard for approvals.", file=sys.stderr)
            yield None
            return
        yield session


class Terminal:
    def __init__(self, master, slave, receiver, sender):
        self.master, self.slave = master, slave
        self.receiver, self.sender = receiver, sender
        self.pending = b""
        self.size = None
        self.saved = termios.tcgetattr(0)
        termios.tcsetattr(slave, termios.TCSANOW, self.saved)
        os.set_blocking(master, False)
        self.resize()

    def resize(self):
        size = fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8))
        if self.size != size:
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, size)
            self.size = size

    @contextmanager
    def launch(self, cmd):
        command = [sys.executable, "-I", "-S", "-B", str(Path(__file__).with_name("lifetime.py")),
                   "terminal", *cmd]

        def stop(signum, _frame):
            raise SystemExit(128 + signum)

        with ExitStack() as cleanup:
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGTERM, signal.SIGHUP):
                    if signal.getsignal(sig) == signal.SIG_DFL:
                        cleanup.callback(signal.signal, sig, signal.signal(sig, stop))
            cleanup.callback(termios.tcsetattr, 0, termios.TCSAFLUSH, self.saved)
            tty.setraw(0)
            with subprocess.Popen(command, stdin=self.slave, stdout=self.slave, stderr=self.slave,
                                  start_new_session=True, env={"PATH": "/usr/bin:/bin"}) as proc:
                yield proc

    def _review(self, frontend):
        from . import review_dialog

        data, fds, flags, _ = socket.recv_fds(self.receiver, 1, 1)
        if (data != b"R" or len(fds) != 1 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)):
            for fd in fds:
                os.close(fd)
            return
        with socket.socket(fileno=fds[0]) as client:
            client.set_inheritable(False)

            def active():
                return (frontend.poll() is None and _foreground()
                        and not select.select([client], [], [], 0)[0])

            def choose(operation):
                if not active():
                    return False
                # Only the host reads the physical terminal here. Discard
                # typeahead on both transitions, including buffered paste.
                self.pending = b""
                termios.tcflush(0, termios.TCIFLUSH)
                try:
                    return review_dialog.choose(operation, active) is True and active()
                finally:
                    tty.setraw(0, termios.TCSAFLUSH)
                    self.resize()

            try:
                decisions.review_local(client, choose)
            except (ValueError, OSError, termios.error):
                # A closed or stale operation can never be approved later.
                return

    def _output(self):
        try:
            data = os.read(self.master, 65536)
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno == errno.EIO:
                return False
            raise
        if not data:
            return False
        while data:
            data = data[os.write(1, data):]
        return True

    def drain(self):
        while self._output():
            pass

    def pump(self, frontend):
        self.resize()
        reads = [self.receiver, self.master]
        if not self.pending:
            reads.append(0)
        ready, writable, _ = select.select(reads, [self.master] if self.pending else [], [], .25)
        if self.receiver in ready:
            self._review(frontend)
            return
        if self.master in ready:
            self._output()
        if 0 in ready:
            self.pending = os.read(0, 4096)
            if not self.pending:
                raise ConnectionAbortedError("Terminal closed")
        if self.pending and (writable or 0 in ready):
            try:
                self.pending = self.pending[os.write(self.master, self.pending):]
            except BlockingIOError:
                pass
