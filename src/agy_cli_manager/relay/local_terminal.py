"""Review a relay operation or send a follow-up in the same Linux terminal.

Only an interactive decision chat uses this transport. The host receives
per-operation sockets from the relay independent of the frontend. AGY's
output is passed through verbatim and never parsed for state or readiness.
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
from .follow_up import NATIVE_PREFIXES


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
        stack.callback(session._close_input)
        yield session


class Terminal:
    immediate = False
    follow_up = None
    native_line = False
    native_menu = False
    paste_suffix = None

    def __init__(self, master, slave, receiver, sender):
        self.master, self.slave = master, slave
        self.receiver, self.sender = receiver, sender
        self.pending = b""
        self.size = None
        self.saved = termios.tcgetattr(0)
        termios.tcsetattr(slave, termios.TCSANOW, self.saved)
        os.set_blocking(master, False)
        self.resize()

    def enable_immediate(self):
        import curses

        try:
            curses.setupterm(fd=1)
        except (curses.error, OSError):
            return False
        self.immediate = True
        return True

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

    def _close_input(self):
        if self.follow_up is not None:
            self.follow_up.close()
            self.follow_up = None
            self.native_menu = False

    def _review(self, frontend):
        from . import review_dialog

        data, fds, flags, _ = socket.recv_fds(self.receiver, 1, 1)
        if len(fds) != 1 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            for fd in fds:
                os.close(fd)
            return
        client = socket.socket(fileno=fds[0])
        client.set_inheritable(False)
        if self.immediate:
            self._close_input()
            if data == b"F" and client.type == socket.SOCK_SEQPACKET:
                self.follow_up = client
                return
        with client:
            if data != b"R":
                return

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

    def _read_output(self):
        try:
            return os.read(self.master, 65536)
        except BlockingIOError:
            return b""
        except OSError as exc:
            if exc.errno == errno.EIO:
                return b""
            raise

    @staticmethod
    def _display(data):
        data = memoryview(data)
        while data:
            data = data[os.write(1, data):]

    def _output(self):
        data = self._read_output()
        self._display(data)
        return bool(data)

    def _compose(self, frontend, initial):
        from . import follow_up_dialog
        from .follow_up import valid_text

        # Capture this exact endpoint. A later turn or a replacement relay
        # cannot receive a draft from a previous task.
        channel = self.follow_up
        buffered = bytearray()

        def active():
            if (channel is not self.follow_up or frontend.poll() is not None or not _foreground()
                    or select.select([channel, self.receiver], [], [], 0)[0]):
                return False
            # Keep draining the frontend while the editor owns the terminal.
            # Close the editor on excessive output instead of blocking a turn.
            while len(buffered) < 512 * 1024:
                data = self._read_output()
                if not data:
                    return True
                buffered.extend(data)
            return False

        def deliver(text):
            if not valid_text(text) or not active():
                return "closed"
            try:
                channel.settimeout(1)
                channel.send(text.encode())
                answer = channel.recv(2)
                return {b"1": "sent", b"0": "closed"}.get(answer, "unknown")
            except OSError:
                # The worker may have received the packet. Never replay it.
                return "unknown"
            finally:
                self._close_input()

        try:
            follow_up_dialog.compose(initial, active, deliver)
        finally:
            tty.setraw(0, termios.TCSAFLUSH)
            self.resize()
            self._display(buffered)

    def _native_keys(self, data):
        # Keep bracketed pastes with the native editor, including embedded
        # returns. The closing delimiter can straddle several terminal reads.
        if self.paste_suffix is not None or b"\x1b[200~" in data:
            self.native_line = True
            keys = (self.paste_suffix or b"") + data
            end = b"\x1b[201~"
            if end not in keys:
                self.paste_suffix = keys[-(len(end) - 1):]
                return
            self.paste_suffix = None
            data = keys.rsplit(end, 1)[-1]
        if data == b"\x1b":
            self.native_line = False
            return
        if self.follow_up is not None and data.startswith((b"/", b"!", b"@", b"\x1b[A", b"\x1b[B")):
            # Enter can open a search field inside /resume or /model. Leave
            # input with AGY for the remainder of this offer.
            self.native_menu = True
        if any(c in data for c in (b"\n", b"\r", b"\x03")):
            self.native_line = not data.endswith((b"\n", b"\r", b"\x03"))
        elif data and data[0] >= 32:
            self.native_line = True

    def _input(self, frontend):
        # Leave slash commands, shell input and native navigation with AGY.
        # For ordinary typing read just the first character. The editor then
        # gets the rest directly, including any keys typed while it opened.
        direct = self.follow_up is not None and not self.native_line and not self.native_menu
        data = os.read(0, 1 if direct else 4096)
        if not data:
            raise ConnectionAbortedError("Terminal closed")
        if direct and data == b"\x1b":
            # Keep keyboard escape sequences together. Navigation and focus
            # events must not route all subsequent typing to the native queue.
            if select.select([0], [], [], .01)[0]:
                data += os.read(0, 4095)
        elif direct:
            if data[0] >= 0xc2:
                size = 2 if data[0] < 0xe0 else 3 if data[0] < 0xf0 else 4
                while len(data) < size and select.select([0], [], [], .05)[0]:
                    more = os.read(0, size - len(data))
                    if not more:
                        break
                    data += more
            char = data.decode(errors="surrogateescape")
            if char.isprintable() and char not in NATIVE_PREFIXES:
                self._compose(frontend, char)
                return
        if self.immediate:
            self._native_keys(data)
        self.pending = data

    def drain(self):
        while self._output():
            pass

    def pump(self, frontend):
        self.resize()
        reads = [self.receiver, self.master]
        if self.follow_up is not None:
            reads.append(self.follow_up)
        if not self.pending:
            reads.append(0)
        ready, writable, _ = select.select(reads, [self.master] if self.pending else [], [], .25)
        if self.receiver in ready:
            self._review(frontend)
            return
        if self.follow_up in ready:
            self._close_input()
        if self.master in ready:
            self._output()
        if 0 in ready:
            self._input(frontend)
        if self.pending and (writable or 0 in ready):
            try:
                self.pending = self.pending[os.write(self.master, self.pending):]
            except BlockingIOError:
                pass
