"""Single-use frontend questions and independent host confirmation for ACP."""
import json
import re
import select
import shlex
import socket
import sys
from time import monotonic
from uuid import UUID, uuid4

from agy_cli_manager.manager import default_root
from .coordination import SwitchInterrupted
from .persistent import _address
from .quota import WorkerFailure


def _check_worker(proc):
    if proc is not None and proc.poll() is not None:
        raise WorkerFailure("exited")


def _wait(reads, deadline, stop, proc):
    if stop is not None:
        reads.append(stop)
    while True:
        # None lets the user take as long as needed. Keep checking the
        # worker even when the user has left the picker open overnight.
        wait = None if deadline is None else max(0, deadline - monotonic())
        if proc is not None:
            wait = .5 if wait is None else min(.5, wait)
        ready = select.select(reads, [], [], wait)[0]
        # The ACP stream is suspended while a picker or confirmation is open.
        # A worker exit takes precedence over a switch or a late answer.
        _check_worker(proc)
        if stop in ready:
            raise SwitchInterrupted
        if ready or (deadline is not None and monotonic() >= deadline):
            return ready


def check_active(peer, stop, proc):
    """Reject a decision if the worker, frontend or profile changed before delivery."""
    if peer in _wait([peer] if peer is not None else [], 0, stop, proc):
        raise ConnectionAbortedError("Frontend closed")


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Ambiguous reply")
    return fields


def _line(channel, deadline, peer=None, *, stop=None, proc=None):
    data = bytearray()
    while len(data) <= 65536:
        reads = [channel] if peer is None else [channel, peer]
        ready = _wait(reads, deadline, stop, proc)
        if peer in ready:
            raise ConnectionAbortedError("Frontend closed")
        if not ready:
            raise TimeoutError("Decision timed out")
        chunk = channel.recv(65536)
        if not chunk:
            raise ConnectionAbortedError("Decision channel closed")
        data.extend(chunk)
        if b"\n" in data:
            if data.count(b"\n") != 1 or not data.endswith(b"\n"):
                raise ValueError("Ambiguous reply")
            return json.loads(data, object_pairs_hook=_unique_fields)
    raise ValueError("Oversized reply")


def _send(channel, message):
    channel.sendall(json.dumps(message).encode() + b"\n")


def _pick(peer, args, deadline, *, stop=None, proc=None, permission_prompt=False):
    """Only one question with a fixed set of single-select options is supported."""
    questions = args.get("questions")
    if not isinstance(questions, list) or len(questions) != 1:
        raise ValueError("Expected one question")
    question = questions[0]
    options = question.get("options")
    if (question.get("is_multi_select") or not isinstance(question.get("question"), str)
            or not question["question"].strip()
            or any(not c.isprintable() and c != "\n" for c in question["question"])
            or not isinstance(options, list) or not 2 <= len(options) <= 20
            or not all(isinstance(value, str) and value.strip() == value and value
                       and value.isprintable() and value != "User Skipped" for value in options)
            or len(set(options)) != len(options) or len(json.dumps(args)) > 16000):
        raise ValueError("Unsupported question")
    key = str(uuid4())
    _check_worker(proc)
    _send(peer, {"picker": args, "id": key})
    reply = _line(peer, deadline, stop=stop, proc=proc)
    if not isinstance(reply, dict) or reply.get("picker") != key:
        raise ValueError("Unrelated picker response")
    answer = reply.get("answer")
    if permission_prompt and isinstance(answer, str):
        # The two fixed permission labels have no significant padding.
        # Never rewrite arbitrary question options or join multiple answers.
        answer = re.sub(r"[ \t\u00a0]+", " ", answer).strip(" ")
    for value in options:
        if answer == "A1: " + value:
            return value, None
    if answer == "A1: User Skipped":
        return None, "skipped"
    if not isinstance(answer, str) or answer in ("", "A1:"):
        return None, "empty"
    return None, "unrecognized"


def ask(peer, args, deadline, *, stop=None, proc=None):
    choice, _ = _pick(peer, args, deadline, stop=stop, proc=proc)
    return choice


def permission(peer, root, call, deadline, progress=None, *, stop=None, proc=None,
               on_cancel=None, retry_unrecognized=False, local_review=None):
    """Only explicit manager review can grant one-time approval."""
    def cancel(message):
        if on_cancel:
            on_cancel(message)
        return "cancelled"

    if not isinstance(call.get("name"), str) or not isinstance(call.get("rawInput"), dict):
        return cancel("The relay could not verify this tool request.")
    operation = json.dumps({"tool": call["name"], "arguments": call["rawInput"]}, ensure_ascii=True)
    if len(operation) > 3500:
        return cancel("The tool request was too large to review. No approval was requested.")
    if local_review is not None:
        # Only the launcher receives the one-use endpoint. A later reviewer
        # cannot answer this operation over the persistent notification socket.
        check_active(peer, stop, proc)
        if deadline is not None and monotonic() >= deadline:
            return cancel("The approval request expired.")
        if progress:
            progress("review")
        key = str(uuid4())
        parent, child = socket.socketpair()
        with parent:
            try:
                with child:
                    if socket.send_fds(local_review, [b"R"], [child.fileno()]) != 1:
                        return cancel("The manager could not open the approval request.")
                _send(parent, {"id": key, "operation": operation})
                answer = _line(parent, deadline, peer, stop=stop, proc=proc)
            except WorkerFailure:
                raise
            except (OSError, ValueError, RecursionError):
                # A lost review can cancel just this tool. A disconnected
                # frontend, switch or worker exit must still stop the turn.
                check_active(peer, stop, proc)
                return cancel("The manager could not verify the approval.")
        check_active(peer, stop, proc)
        if deadline is not None and monotonic() >= deadline:
            return cancel("The approval request expired.")
        if answer == {"allow": key}:
            return "allow_once"
        if answer == {"allow": None}:
            return cancel("Approval cancelled during manager review.")
        return cancel("The manager could not verify the approval.")
    directory = root / "relay" / "confirm"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    label = ("To approve, choose Review in manager, then press 7 in the dashboard.\n"
             f"Backend permission request {operation}")
    args = {"questions": [{"question": label, "options": ["Deny", "Review in manager"]}]}
    choice, reason = _pick(peer, args, deadline, stop=stop, proc=proc, permission_prompt=True)
    if reason == "unrecognized" and retry_unrecognized:
        # A single fresh picker can recover an unreadable selection. The
        # original tool stays paused. No decision or approval is replayed.
        check_active(peer, stop, proc)
        retry = (f"The relay could not read your choice for {operation}.\n"
                 "Choose Review to request one-time approval in the manager.")
        args = {"questions": [{"question": retry, "options": ["Deny", "Review"]}]}
        choice, reason = _pick(peer, args, deadline, stop=stop, proc=proc, permission_prompt=True)
    if choice == "Deny":
        return "reject_once"
    if reason == "skipped":
        return cancel("AGY reported a skipped choice. No approval was requested.")
    if reason == "empty":
        return cancel("AGY returned a blank choice. No approval was requested.")
    if choice not in ("Review in manager", "Review"):
        return cancel("The relay could not read the picker answer. No approval was requested.")
    # Only expose the one-use socket after the chat has requested approval.
    key = str(uuid4())
    with socket.socket(socket.AF_UNIX) as listener, _address(directory, key) as address:
        listener.bind(address)
        try:
            listener.listen(1)
            prefix = ["agy-cli-manager"]
            if root != default_root().resolve():
                prefix.extend(["--root", str(root)])
            command = shlex.join([*prefix, "relay", "confirm", key])
            if progress:
                progress("confirmation", confirmation_id=key)
            _send(peer, {"delta": "**Paused — waiting for your approval**\n\n"
                                  f"Press **7** in the manager dashboard (Relay > Approvals). "
                                  f"Review **#{key[:8]}** and approve or cancel.\n\n"
                                  f"Or run this in another terminal.\n{command}\n\n"})
            ready = _wait([listener, peer], deadline, stop, proc)
            if peer in ready or listener not in ready:
                return cancel("The approval request closed before confirmation.")
            client, _ = listener.accept()
            with client:
                # Listing approvals never connects. The first reviewer owns
                # this exact request until they answer or it is cancelled.
                listener.close()
                if progress:
                    progress("review")
                check_active(peer, stop, proc)
                _send(client, {"id": key, "operation": operation})
                if _line(client, deadline, peer, stop=stop, proc=proc) != {"allow": key}:
                    return cancel("Approval cancelled during manager review.")
                return "allow_once"
        finally:
            (directory / key).unlink(missing_ok=True)


def _review_request(client, choose, *, expected=None):
    request = _line(client, monotonic() + 10)
    if not isinstance(request, dict) or set(request) != {"id", "operation"}:
        raise ValueError("Unexpected permission request")
    key, operation = request["id"], request["operation"]
    if (not isinstance(key, str) or len(key) != 36 or str(UUID(key)) != key
            or (expected is not None and key != expected)
            or not isinstance(operation, str) or not 0 < len(operation) <= 3500
            or not operation.isascii() or not operation.isprintable()):
        raise ValueError("Unexpected permission request")
    allow = choose(operation) is True
    _send(client, {"allow": key if allow else None})
    return allow


def review_local(client, choose):
    """Review one private launcher request. The caller owns the received socket."""
    try:
        return _review_request(client, choose)
    except (OSError, EOFError) as exc:
        raise ValueError("The local approval request is no longer available.") from exc


def review(root, key, choose):
    """Review one operation on the host. Only an explicit True allows it once."""
    key = str(UUID(key))
    try:
        with socket.socket(socket.AF_UNIX) as client, _address(root / "relay/confirm", key) as address:
            client.settimeout(5)
            client.connect(address)
            return _review_request(client, choose, expected=key)
    except (OSError, EOFError) as exc:
        raise ValueError("No matching pending approval. Check the manager root and request ID.") from exc


def confirm(root, key):
    """The second terminal must be outside the isolated frontend and manager lock."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Confirmation requires a human terminal.")

    def choose(operation):
        print("Review this single backend operation carefully.\n" + operation)
        return input("Type ALLOW to authorize once, or press Enter to cancel: ") == "ALLOW"

    return review(root, key, choose)
