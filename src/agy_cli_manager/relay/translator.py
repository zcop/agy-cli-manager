"""Translate AGY's local Gemini-format generation requests."""
import base64
import re
import sqlite3
from contextlib import closing
from uuid import UUID


class InvalidConversation(ValueError):
    """The request does not identify exactly one frontend chat."""


class AmbiguousHistory(ValueError):
    """A previous input cannot be verified against the frontend snapshot."""


def _bytes_field(data, number):
    """Read one length-delimited protobuf field, without searching nested metadata."""
    pos = 0
    value = None

    def varint():
        nonlocal pos
        result = 0
        for shift in range(0, 64, 7):
            byte = data[pos]
            pos += 1
            result |= (byte & 127) << shift
            if byte < 128:
                return result
        raise ValueError("Invalid field length")

    while pos < len(data):
        tag, wire = divmod(varint(), 8)
        if not 0 < tag < 2**29 or (tag == number and (wire != 2 or value is not None)):
            raise ValueError("Invalid or duplicate field")
        if wire == 0:
            varint()
        elif wire in (1, 5):
            pos += 8 if wire == 1 else 4
        elif wire == 2:
            size = varint()
            if tag == number:
                value = data[pos:pos + size]
            pos += size
        else:
            raise ValueError("Unsupported wire type")
    if pos != len(data) or value is None:
        raise ValueError("Missing or truncated field")
    return value


def _saved_input(history, conversation, prompt):
    """AGY can resume with a saved user step that has no following model turn."""
    if history is None:
        return False
    path = history / f"{conversation}.db"
    try:
        if path.is_symlink() or not path.is_file():
            return False
        uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=.2)) as db:
            row = db.execute("""SELECT step_type, status,
                                CASE WHEN length(step_payload) <= ? THEN step_payload END
                                FROM steps ORDER BY idx DESC LIMIT 1""", (4 * 1024**2,)).fetchone()
        # AGY 1.5.31 stores user_input (field 19) with text in field 2.
        if not row or row[:2] != (14, 3) or not isinstance(row[2], bytes):
            return False
        return _bytes_field(_bytes_field(row[2], 19), 2) == prompt.encode()
    except (OSError, sqlite3.Error, IndexError, ValueError):
        return False


def _past_tool_pair(item, reply):
    """A gateway tool result can have the user role. Require its matching call."""
    parts = item.get("parts")
    if (item.get("role") != "model" or not isinstance(parts, list) or not parts
            or any(set(p) != {"text"} or not isinstance(p["text"], str) for p in parts[:-1])
            or set(parts[-1]) not in ({"functionCall"}, {"functionCall", "thoughtSignature"})
            or not isinstance(parts[-1].get("thoughtSignature", ""), str)):
        return False
    call = parts[-1]["functionCall"]
    if (not isinstance(call, dict) or not isinstance(reply, dict)
            or not isinstance(call.get("args"), dict) or not isinstance(reply.get("response"), dict)
            or not isinstance(call.get("name"), str) or not call["name"]
            or call["name"] != reply.get("name")):
        return False
    if "id" in call or "id" in reply:
        return (isinstance(call.get("id"), str) and bool(call["id"])
                and call["id"] == reply.get("id"))
    return True


def conversation_id(body):
    try:
        instructions = body["systemInstruction"]["parts"]
        ids = [
            value
            for part in instructions
            for value in re.findall(r"^Conversation ID: ([^\n]+)$", part["text"], re.M)
        ]
        if len(ids) == 1:
            return str(UUID(ids[0]))
    except (TypeError, KeyError, IndexError, AttributeError, ValueError) as exc:
        raise InvalidConversation("Invalid Gemini conversation") from exc
    raise InvalidConversation("Expected one conversation ID")


def image_blocks(images):
    """Validate on each side of IPC. Never dereference paths or external URIs."""
    signatures = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
    remaining = 2 * 1024 * 1024
    blocks = []
    if not isinstance(images, list) or not 1 <= len(images) <= 4:
        raise ValueError("Expected one to four images")
    for image in images:
        if not isinstance(image, dict) or set(image) != {"mimeType", "data"}:
            raise ValueError("Invalid inline image")
        mime, data = image["mimeType"], image["data"]
        if (not isinstance(mime, str) or mime not in signatures or not isinstance(data, str)
                or len(data) > 4 * ((remaining + 2) // 3)):
            raise ValueError("Unsupported or oversized image")
        raw = base64.b64decode(data, validate=True)
        remaining -= len(raw)
        if remaining < 0 or not raw.startswith(signatures[mime]) or len(raw) <= len(signatures[mime]):
            raise ValueError("Invalid image signature or size")
        blocks.append({"type": "image", "mimeType": mime, "data": data})
    return blocks


def extract_turn(body):
    """Keep text-only callers from silently discarding attachments."""
    sid, text, images = extract_prompt(body)
    if images:
        raise ValueError("Text-only caller")
    return sid, text


def extract_prompt(body, *, history=None):
    """Return the current user envelope and its inline images, excluding earlier turns."""
    try:
        conversation = conversation_id(body)
        prompts = []
        images = []
        summary = False
        contents = body["contents"]
        if not isinstance(contents, list):
            raise ValueError("Invalid messages")
        for index in range(len(contents) - 1, -1, -1):
            item = contents[index]
            if item["role"] == "model":
                break
            parts = item["parts"]
            if item["role"] != "user" or not isinstance(parts, list) or not parts:
                raise ValueError("Unsupported message")
            part = parts[0]
            if prompts and len(parts) == 1 and set(part) == {"functionResponse"}:
                if index and _past_tool_pair(contents[index - 1], part["functionResponse"]):
                    break
                raise AmbiguousHistory("Unmatched historical tool result")
            if set(part) != {"text"}:
                raise ValueError("Only plain text input is supported")
            text = part["text"]
            if len(parts) > 1:
                if (not text.startswith("<USER_REQUEST>\n") or images or prompts
                        or any(set(p) != {"inlineData"} for p in parts[1:])):
                    raise ValueError("Unexpected multipart input")
                images = [p["inlineData"] for p in parts[1:]]
                image_blocks(images)
            if index == len(contents) - 1 and text.startswith(
                "You have been working on the task described above but have not yet completed\n"
                "it. Write a continuation summary"
            ):
                summary = True
                continue
            if text.startswith("<CONTEXT_SUMMARY>\n") and prompts and text.rstrip().endswith("</CONTEXT_SUMMARY>"):
                break
            if text.startswith("The following is a <SYSTEM_MESSAGE>") and text.endswith("</SYSTEM_MESSAGE>"):
                continue
            start, end = "<USER_REQUEST>\n", "\n</USER_REQUEST>"
            if not text.startswith(start) or text.count(end) != 1:
                raise ValueError("Unrecognized user envelope")
            prompt, _, suffix = text[len(start):].partition(end)
            if not prompt.strip() or "<USER_REQUEST>" in suffix:
                raise ValueError("Missing or ambiguous prompt")
            prompts.append(prompt)
        if summary and prompts != ["/compact"]:
            raise ValueError("Unrecognized automatic summary request")
        if not prompts:
            raise ValueError("Expected one new user request")
        if len(prompts) > 1 and (len(prompts) != 2 or not _saved_input(history, conversation, prompts[1])):
            raise AmbiguousHistory("Unverified previous input")
        return conversation, prompts[0], images
    except (TypeError, KeyError, IndexError, AttributeError) as exc:
        raise ValueError("Invalid Gemini request") from exc


def encode_reply(text, *, final=True, thought=False):
    """Wrap one backend text fragment as a Gemini SSE event."""
    import json

    part = {"text": text}
    if thought and not final:
        part["thought"] = True
    candidate = {
        "index": 0,
        "content": {"role": "model", "parts": [part]},
    }
    if final:
        candidate["finishReason"] = "STOP"
    return ("data: " + json.dumps({"candidates": [candidate]}) + "\n\n").encode()


def observed_effort(path, body):
    """Translate only budgets verified against AGY's Gemini 3.1 Pro provider."""
    endpoint = path.partition("?")[0]
    if endpoint != "/v1beta/models/gemini-3.1-pro-preview:streamGenerateContent":
        return None
    config = body.get("generationConfig")
    thinking = config.get("thinkingConfig") if isinstance(config, dict) else None
    budget = thinking.get("thinkingBudget") if isinstance(thinking, dict) else None
    if type(budget) is int:
        return {1024: "low", -1: "high"}.get(budget)
    return None


def observed_model(path, body, model_ids):
    """Recover the advertised ID from a gateway request, including split effort."""
    match = re.fullmatch(r"/v1beta/models/([A-Za-z0-9][A-Za-z0-9._-]{0,127}):streamGenerateContent",
                         path.partition("?")[0])
    if not match:
        return None
    model = match[1]
    # Claude and Orchestrator keep the complete ID. Gemini 4 encodes the
    # variant in thinkingLevel instead of the URL.
    if model in model_ids:
        return model
    config = body.get("generationConfig")
    thinking = config.get("thinkingConfig") if isinstance(config, dict) else None
    level = thinking.get("thinkingLevel") if isinstance(thinking, dict) else None
    if isinstance(level, str) and len(level) <= 16:
        candidate = f"{model}-{level.lower()}"
        if candidate in model_ids:
            return candidate
    return None
