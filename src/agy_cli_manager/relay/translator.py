"""Translate AGY's local Gemini-format generation requests."""
import base64
import re
from uuid import UUID


def conversation_id(body):
    try:
        instructions = body["systemInstruction"]["parts"]
        ids = [
            value
            for part in instructions
            for value in re.findall(r"^Conversation ID: ([^\n]+)$", part["text"], re.M)
        ]
        if len(ids) != 1:
            raise ValueError("Expected one conversation ID")
        return str(UUID(ids[0]))
    except (TypeError, KeyError, IndexError, AttributeError) as exc:
        raise ValueError("Invalid Gemini conversation") from exc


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


def extract_prompt(body):
    """Return the current user envelope and its inline images, excluding earlier turns."""
    try:
        conversation = conversation_id(body)
        prompts = []
        images = []
        summary = False
        for index, item in enumerate(reversed(body["contents"])):
            if item["role"] == "model":
                break
            parts = item["parts"]
            if item["role"] != "user" or not isinstance(parts, list) or not parts:
                raise ValueError("Unsupported message")
            part = parts[0]
            if set(part) != {"text"}:
                raise ValueError("Only plain text input is supported")
            text = part["text"]
            if len(parts) > 1:
                if (not text.startswith("<USER_REQUEST>\n") or images
                        or any(set(p) != {"inlineData"} for p in parts[1:])):
                    raise ValueError("Unexpected multipart input")
                images = [p["inlineData"] for p in parts[1:]]
                image_blocks(images)
            if index == 0 and text.startswith(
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
        if len(prompts) != 1:
            raise ValueError("Expected one new user request")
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
