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

# Describe only recognized command prefixes. Arguments can include credentials,
# project paths, queries and arbitrary user input.
_COMMAND_LABELS = {
    "git status": "Git status",
    "git diff": "Git diff",
    "git log": "Git history",
    "git grep": "Code search",
    "rg": "Code search",
    "grep": "Text search",
    "find": "File search",
    "ls": "Directory listing",
    "pytest": "Tests",
    "python -m pytest": "Tests",
    "python3 -m pytest": "Tests",
    "python -m unittest": "Tests",
    "python3 -m unittest": "Tests",
    "npm test": "Tests",
    "npm run build": "Project build",
    "cargo test": "Tests",
    "go test": "Tests",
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


def _duration(seconds):
    minutes, seconds = divmod(seconds, 60)
    if not minutes:
        return f"{seconds}s"
    return f"{minutes}m {seconds}s" if seconds else f"{minutes}m"


class ChatStream:
    def __init__(self, delta, *, thought_delta=None):
        self.delta = delta
        self.thought_delta = thought_delta
        self.streamed = []
        self.section = None
        self.gap = ""
        self.output_count = 0
        self.last_action = None
        self.in_thought = False

    @property
    def started(self):
        return self.section is not None

    def _send(self, section, text):
        self.output_count += 1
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
        self.in_thought = False
        self.streamed.append(text)
        # ACP sometimes sends a paragraph break after a tool in a separate
        # chunk. The section transition already provides that space.
        if self.section in ("activity", "thinking"):
            text = text.lstrip("\n")
        if text:
            self._send("answer", text)

    def _line(self, text):
        prefix = "\n" if self.section == "activity" and self.gap == "\n\n" else ""
        self._send("activity", f"{prefix}· {text}")

    def activity(self, label):
        self._line(label + "\n")

    def action(self, label, result=None, *, previous=None):
        """Stream a single action line. Parallel tools can finish out of order."""
        self.in_thought = False
        self.last_action = label + (f" · {result}" if result else "")
        if result and previous == self.output_count:
            self._send("activity", f" · {result}\n")
        else:
            self._line(self.last_action + ("\n" if result else ""))
        return self.output_count

    def thinking_started(self):
        """AGY may collapse its native thinking display. Mark a live phase once."""
        if not self.in_thought and self.section not in ("answer", "thinking"):
            self.in_thought = True
            self.last_action = "Thinking"
            self.activity("Thinking")

    def queued(self):
        self.activity("Message queued locally. Waiting for other chats to finish before switching accounts.")

    def after_decision(self):
        # A native picker ends the current response. Never append a suffix
        # from a pending tool to a new response or the confirmation command.
        self.output_count += 1
        self.in_thought = False
        self.last_action = None

    def waiting(self, elapsed):
        # Relay lines are ordinary text in the frontend. Never insert one
        # between pieces of an answer, a code block or a thinking paragraph.
        if self.section in ("answer", "thinking"):
            return False
        detail = f"Last update — {self.last_action}" if self.last_action else "Waiting for AGY to reply"
        self.activity(f"{_duration(elapsed)} elapsed · {detail} · Ctrl+C to interrupt")
        return True

    @staticmethod
    def tool_label(name, parameters, fallback):
        if name in _FILE_ACTIONS and (filename := _filename(parameters)):
            return f"{_FILE_ACTIONS[name]} {filename}"
        if name == "search_web":
            return "Searching the web"
        if name == "run_command" and isinstance(parameters, dict):
            command = parameters.get("CommandLine")
            if isinstance(command, str):
                words = command[:128].split()
                for n in range(min(3, len(words)), 0, -1):
                    if label := _COMMAND_LABELS.get(" ".join(words[:n])):
                        return label
        return fallback

    @staticmethod
    def read_summary(output):
        if isinstance(output, str) and (match := re.fullmatch(r"([0-9]{1,9}) lines?, [0-9]{1,12} bytes?", output)):
            lines = int(match[1])
            return f"{lines} line" if lines == 1 else f"{lines} lines"
        return "done"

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
