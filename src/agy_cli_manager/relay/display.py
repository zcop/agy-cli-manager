"""Format a single live turn as text, separate from the saved backend reply."""
import json


def _plain(value):
    """Show terminal control characters as escapes, including in tool output."""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return "".join(c if c.isprintable() or c in "\n\t" else ascii(c)[1:-1] for c in value)


class ChatStream:
    def __init__(self, delta):
        self.delta = delta
        self.streamed = []
        self.section = None
        self.gap = ""

    @property
    def started(self):
        return self.section is not None

    def _send(self, section, text):
        if self.started and self.section != section:
            text = self.gap + text
        self.section = section
        self.gap = "" if text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
        if section == "answer":
            self.delta(text)
            return
        # Large tool results still travel as ordinary, bounded SSE text parts.
        for start in range(0, len(text), 4096):
            self.delta(text[start:start + 4096])

    def emit(self, text):
        self.streamed.append(text)
        self._send("answer", text)

    def activity(self, label):
        self._send("activity", f"· {label}\n")

    def update(self, kind, data):
        """Full view. Never encode backend operations as frontend function calls."""
        if kind == "thinking" and isinstance(data, str):
            if data:
                heading = "" if self.section == "thinking" else "Thinking\n"
                self._send("thinking", heading + _plain(data))
            return
        fields = dict(data) if isinstance(data, dict) else {"text": data}
        title = kind
        if kind in ("tool", "tool_call", "tool_call_update"):
            name = fields.pop("tool_name", None) or fields.pop("name", None)
            status = fields.pop("state", None) or fields.pop("status", None)
            title = name or "Tool update"
            if status:
                title = f"{title} · {status}"
        lines = ["· " + _plain(title)]
        for key, value in fields.items():
            lines.append(f"{_plain(key)}  {_plain(value)}")
        self._send("activity", "\n".join(lines) + "\n")

    def finish(self, reply):
        # Extra display text must never count towards answer deduplication.
        if self.streamed:
            prefix = "".join(self.streamed)
            if reply.startswith(prefix):
                reply = reply[len(prefix):]
            elif prefix.rstrip().endswith(reply.rstrip()):
                reply = ""
            else:
                reply = "\n" + reply
        if self.section in ("activity", "thinking") and reply:
            reply = self.gap + reply
        return reply
