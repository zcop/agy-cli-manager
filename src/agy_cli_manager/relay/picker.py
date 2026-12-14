"""Correlate one synthetic AGY question with its model callback.

Correlation does not authenticate a human choice. Never grant real tool
permissions on the strength of model text.
"""
from threading import Lock
from uuid import UUID, uuid4


class Picker:
    def __init__(self, conversation, question, *, call_id=None):
        self.conversation = conversation
        key = uuid4() if call_id is None else UUID(call_id)
        self.call = {"name": "ask_question", "id": str(key), "args": question}
        self._lock = Lock()
        self._used = False

    def addressed_by(self, contents):
        """Route by the latest response ID before validating the whole pair."""
        if not isinstance(contents, list):
            return False
        for item in reversed(contents):
            if _system_notice(item):
                continue
            if not isinstance(item, dict) or not isinstance(item.get("parts"), list):
                return False
            return any(isinstance(part, dict) and isinstance(part.get("functionResponse"), dict)
                       and part["functionResponse"].get("id") == self.call["id"]
                       for part in item["parts"])
        return False

    def consume(self, conversation, contents):
        """Accept only the newest matching call/response pair, at most once."""
        with self._lock:
            if self._used or conversation != self.conversation:
                raise ValueError("Stale or unrelated question")
            if not isinstance(contents, list):
                raise ValueError("Malformed question history")
            end = len(contents)
            while end and _system_notice(contents[end - 1]):
                end -= 1
            if end < 2:
                raise ValueError("Missing picker pair")
            try:
                call, reply = contents[end - 2:end]
                # AGY merges streamed assistant text and the trailing picker into one model turn.
                parts = call["parts"]
                if (not parts or len(reply["parts"]) != 1 or
                        any(set(p) != {"text"} or not isinstance(p["text"], str) for p in parts[:-1])):
                    raise ValueError("Ambiguous picker parts")
                original = parts[-1]
                answer = reply["parts"][0]
                if call["role"] != "model" or "functionCall" not in original:
                    raise ValueError("Missing question call")
                if original["functionCall"] != self.call:
                    raise ValueError("Question call mismatch")
                if set(answer) != {"functionResponse"}:
                    raise ValueError("Unexpected answer part")
                response = answer["functionResponse"]
                if response["id"] != self.call["id"] or response["name"] != self.call["name"]:
                    raise ValueError("Answer ID or tool mismatch")
                if set(response["response"]) != {"output"}:
                    raise ValueError("Unexpected answer fields")
                output = response["response"]["output"]
                if not isinstance(output, str):
                    raise ValueError("Invalid question output")
            except (TypeError, KeyError, IndexError) as exc:
                raise ValueError("Malformed question callback") from exc
            self._used = True
            return output


def _system_notice(item):
    """AGY may append a standalone system notice after a turn."""
    if not isinstance(item, dict) or item.get("role") != "user":
        return False
    parts = item.get("parts")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict) or set(parts[0]) != {"text"}:
        return False
    text = parts[0]["text"]
    return (isinstance(text, str) and text.startswith("The following is a <SYSTEM_MESSAGE>")
            and text.endswith("</SYSTEM_MESSAGE>") and "<USER_REQUEST>" not in text)
