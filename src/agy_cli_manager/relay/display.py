"""Format a single live turn as text, separate from the saved backend reply."""
import json
import re


_FILE_ACTIONS = {
    "read_file": "Reading",
    "view_file": "Reading",
    "write_file": "Writing",
    "write_to_file": "Writing",
    "edit_file": "Editing",
    "replace_file_content": "Editing",
    "multi_replace_file_content": "Editing",
    "list_dir": "Listing",
}


def _filename(parameters):
    """Only display a short, plain filename from a known file operation."""
    if isinstance(parameters, dict):
        for key in ("Path", "path", "AbsolutePath", "TargetFile", "DirectoryPath", "file_path"):
            path = parameters.get(key)
            if isinstance(path, str):
                name = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
                if name not in (".", "..") and name.strip() == name and re.fullmatch(r"[\w. ()+-]{1,64}", name):
                    return name
    return None


def _plain(value):
    """Show terminal control characters as escapes, including in tool output."""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return "".join(c if c.isprintable() or c in "\n\t" else ascii(c)[1:-1] for c in value)


class ChatStream:
    def __init__(self, delta, *, thought_delta=None):
        self.delta = delta
        self.thought_delta = thought_delta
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
        # ACP sometimes sends a paragraph break after a tool in a separate
        # chunk. The section transition already provides that space.
        if self.section in ("activity", "thinking"):
            text = text.lstrip("\n")
        if text:
            self._send("answer", text)

    def activity(self, label):
        self._send("activity", f"· {label}\n")

    @staticmethod
    def tool_label(name, parameters, fallback):
        if name in _FILE_ACTIONS and (filename := _filename(parameters)):
            return f"{_FILE_ACTIONS[name]} {filename}"
        return fallback

    def thinking(self, text):
        if not isinstance(text, str) or not text:
            return
        text = _plain(text)
        if self.thought_delta:
            # Native thoughts have their own display. Keep headings, spacing
            # and answer deduplication independent of those parts.
            for start in range(0, len(text), 4096):
                self.thought_delta(text[start:start + 4096])
        else:
            heading = "" if self.section == "thinking" else "Thinking\n"
            self._send("thinking", heading + text)

    def update(self, kind, data):
        """Full view. Never encode backend operations as frontend function calls."""
        if kind == "thinking" and isinstance(data, str):
            self.thinking(data)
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

    def finish(self, reply, *, interactive_turn=None):
        # Check before deduplication. A blank final frame is normal when the
        # answer already streamed. Activity and diagnostic lines aren't answers.
        if interactive_turn is not None and not reply.strip() and not any(s.strip() for s in self.streamed):
            notice = "AGY finished without a reply."
            if interactive_turn.tool_error:
                notice += " A tool reported an error."
            elif interactive_turn.saw_tool:
                notice += " A tool may have needed approval."
            if interactive_turn.saw_tool:
                notice += " Check what changed before retrying."
            return self.gap + notice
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
            reply = self.gap + reply.lstrip("\n")
        return reply
