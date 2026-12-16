"""One private launcher input at a time for a running AGY ACP prompt."""
from contextlib import suppress
import json
import select
import socket

from . import decisions
from .stream import write_input


MAX_BYTES = 2048
NATIVE_PREFIXES = ("/", "!", "@")


def valid_text(text: str) -> bool:
    # Recheck the actual packet before sending session/prompt. Never inject
    # even unknown or custom commands into a running backend turn.
    return (isinstance(text, str) and text.isprintable() and bool(text.strip())
            and not text.lstrip().startswith(NATIVE_PREFIXES) and len(text.encode()) <= MAX_BYTES)


class FollowUp:
    """Each launcher socket belongs to one active prompt."""

    def __init__(self, launcher, sid, rpc_id):
        self.launcher = launcher
        self.sid = sid
        self.current = rpc_id
        self.superseded = None
        self.blocked = set()
        self.channel = None

    def close(self):
        if self.channel is not None:
            self.channel.close()
            self.channel = None

    def pause(self, key):
        self.blocked.add(key)
        self.close()

    def tool(self, key, name, status):
        if name == "ask_question":
            # The next text input could answer a question. Only the existing
            # picker protocol may submit it, even after the tool is done.
            self.launcher = None
            self.close()
        elif status in ("completed", "failed", "cancelled"):
            self.blocked.discard(key)
        elif status == "pending" or name in ("request_permission", "ask_permission", "ask_custom_permission"):
            self.pause(key)
        elif status == "in_progress":
            self.blocked.discard(key)

    def offer(self):
        if self.launcher is None or self.superseded is not None or self.blocked:
            return None
        if self.channel is None:
            try:
                if not select.select([], [self.launcher], [], 0)[1]:
                    return None
                self.channel, client = socket.socketpair(type=socket.SOCK_SEQPACKET)
                with client:
                    if socket.send_fds(self.launcher, [b"F"], [client.fileno()]) != 1:
                        raise ConnectionError
            except OSError:
                # Loss of this optional shortcut must not kill a healthy turn.
                self.launcher = None
                self.close()
        return self.channel

    def deliver(self, proc, timer, peer, stop):
        """Handle one packet from the launcher without retaining the text."""
        channel, self.channel = self.channel, None
        with channel:
            try:
                raw = channel.recv(MAX_BYTES + 1)
            except OSError:
                self.launcher = None
                return
            if not raw:
                self.launcher = None
            try:
                text = raw.decode()
            except UnicodeDecodeError:
                text = ""
            sent = valid_text(text) and self._write(text, channel, proc, timer, peer, stop)
            # The ACK is for the pipe write. AGY decides when to use this input.
            with suppress(OSError):
                channel.send(b"1" if sent else b"0")

    def _write(self, text, channel, proc, timer, peer, stop):
        request = dict(jsonrpc="2.0", id=self.current + 1, method="session/prompt",
                       params=dict(sessionId=self.sid, prompt=[dict(type="text", text=text)]))
        data = json.dumps(request, ensure_ascii=False).encode() + b"\n"
        timer.check()
        decisions.check_active(peer, stop, proc)
        # A late AGY update, second packet or closed editor wins over delivery.
        if len(data) > select.PIPE_BUF or select.select([proc.stdout, channel], [], [], 0)[0]:
            return False
        try:
            written = write_input(proc, data)
        except BlockingIOError:
            return False
        # Linux pipe writes up to PIPE_BUF are atomic. Any partial result
        # would leave AGY's NDJSON stream unsafe. Never append or retry.
        if written != len(data):
            raise ValueError("Incomplete ACP follow-up")
        self.superseded = self.current
        self.current = request["id"]
        return True
