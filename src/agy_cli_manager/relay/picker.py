"""Correlate one synthetic AGY question with its model callback.

Correlation does not authenticate a human choice. Never grant real tool
permissions on the strength of model text.
"""
import base64
from threading import Lock
from uuid import UUID, uuid4


class Picker:
    def __init__(self, conversation, question, *, call_id=None, gateway=False):
        self.conversation = conversation
        key = uuid4() if call_id is None else UUID(call_id)
        self.call = {"name": "ask_question", "id": str(key), "args": question}
        self.part = {"functionCall": self.call}
        self._gateway_echo = None
        if gateway:
            # AGY's gateway strips both function IDs. It echoes the opaque
            # signature on the call part. Use our one-time UUID only for
            # this synthetic local question. It never goes to the backend.
            signature = base64.b64encode(key.bytes).decode("ascii")
            self.part["thoughtSignature"] = signature
            self._gateway_echo = {"thoughtSignature": signature, "functionCall": {
                "name": self.call["name"], "args": question}}
        self._lock = Lock()
        self._used = False

    def _gateway_pair(self, call, reply):
        if self._gateway_echo is None or call["role"] != "model" or reply["role"] != "user":
            return False
        parts, answers = call["parts"], reply["parts"]
        if (not _question_parts(parts) or parts[-1] != self._gateway_echo
                or not isinstance(answers, list) or len(answers) != 1
                or set(answers[0]) != {"functionResponse"}):
            return False
        response = answers[0]["functionResponse"]
        return (isinstance(response, dict) and set(response) == {"name", "response"}
                and response["name"] == self.call["name"])

    def addressed_by(self, contents):
        """Stale callbacks must leave the current question open."""
        if not isinstance(contents, list):
            return False
        end = _history_end(contents)
        if not end:
            return False
        item = contents[end - 1]
        if not isinstance(item, dict) or not isinstance(item.get("parts"), list):
            return False
        if any(isinstance(part, dict) and isinstance(part.get("functionResponse"), dict)
               and part["functionResponse"].get("id") == self.call["id"] for part in item["parts"]):
            return True
        try:
            return end >= 2 and self._gateway_pair(contents[end - 2], item)
        except (TypeError, KeyError, IndexError):
            return False

    def consume(self, conversation, contents):
        """Accept only the newest matching call/response pair, at most once."""
        with self._lock:
            if self._used or conversation != self.conversation:
                raise ValueError("Stale or unrelated question")
            if not isinstance(contents, list):
                raise ValueError("Malformed question history")
            end = _history_end(contents)
            if end < 2:
                raise ValueError("Missing picker pair")
            try:
                call, reply = contents[end - 2:end]
                # AGY merges streamed assistant text and the trailing picker into one model turn.
                parts = call["parts"]
                if not _question_parts(parts) or len(reply["parts"]) != 1:
                    raise ValueError("Ambiguous picker parts")
                original = parts[-1]
                answer = reply["parts"][0]
                if call["role"] != "model" or "functionCall" not in original:
                    raise ValueError("Missing question call")
                if set(answer) != {"functionResponse"}:
                    raise ValueError("Unexpected answer part")
                response = answer["functionResponse"]
                if not self._gateway_pair(call, reply):
                    if original["functionCall"] != self.call:
                        raise ValueError("Question call mismatch")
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


def _question_parts(parts):
    return (isinstance(parts, list) and bool(parts) and isinstance(parts[-1], dict)
            and all(isinstance(p, dict) and set(p) == {"text"} and isinstance(p["text"], str)
                    for p in parts[:-1]))


def _history_end(contents):
    end = len(contents)
    while end and _system_notice(contents[end - 1]):
        end -= 1
    return end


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
