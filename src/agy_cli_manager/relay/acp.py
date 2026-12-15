"""Opt-in AGY ACP worker. One active prompt and at most one pending choice."""
import json
import os
from uuid import UUID

from . import decisions
from .persistent import PersistentWorker
from .quota import WorkerFailure, classify
from .stream import ToolActivity, TurnTimer, events, write_input


class QuestionPaused(ValueError):
    """The active prompt ended without an unambiguous answer."""


class ACPWorker(PersistentWorker):
    def _arguments(self, command, previous):
        self.sequence = 0
        self.model = command[command.index("--model") + 1] if "--model" in command else None
        return [command[0], "acp"]

    def _respond(self, message):
        data = json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n"
        if len(data) > 4096 or write_input(self.proc, data) != len(data):
            raise ValueError("Could not deliver ACP answer")

    def _exchange(self, prompt, previous, timeout, turn, emit, peer, on_activity):
        timer = TurnTimer.for_worker(timeout)
        activity = ToolActivity(on_activity)
        stop = getattr(turn, "stop", None)
        sid = previous
        text = []
        questions = []
        seen = set()
        calls = {}
        denied = False

        def rpc(method, **params):
            nonlocal denied
            self.sequence += 1
            request = dict(jsonrpc="2.0", id=self.sequence, method=method, params=params)
            data = json.dumps(request).encode() + b"\n"
            missing = object()
            result = missing
            for event in events(self.proc, timer, peer, input_data=data, rpc_id=self.sequence, stop=stop):
                if "method" not in event:
                    if event.get("id") != self.sequence or result is not missing:
                        raise ValueError("Unexpected ACP reply")
                    if "error" in event:
                        raise WorkerFailure(classify(event["error"]))
                    result = event["result"]
                    continue
                payload = event.get("params", {})
                if "id" in event:
                    if (event["method"] != "session/request_permission" or method != "session/prompt"
                            or payload.get("sessionId") != sid):
                        raise ValueError("Unsupported ACP request")
                    call = payload["toolCall"]
                    key = call["toolCallId"]
                    options = {opt["kind"]: opt["optionId"] for opt in payload["options"]}
                    if (key in seen or not key or calls.get(key) != (call["name"], call["rawInput"])
                            or len(options) != len(payload["options"]) or len(set(options.values())) != len(options)):
                        raise ValueError("Ambiguous ACP permission")
                    seen.add(key)
                    decision = "cancelled"
                    if {"reject_once", "allow_once"} <= options.keys() and peer is not None:
                        self._progress("permission")
                        # Both the picker and the separate host confirmation are
                        # human decisions. Neither consumes the task time limit.
                        with timer.pause():
                            decision = decisions.permission(peer, self.root, call, None, self._progress,
                                                            stop=stop, proc=self.proc)
                        self._progress("tool" if decision == "allow_once" else "generating")
                    denied |= decision != "allow_once"
                    outcome = {"outcome": "cancelled"}
                    if decision in ("allow_once", "reject_once") and decision in options:
                        outcome = {"outcome": "selected", "optionId": options[decision]}
                    timer.check()
                    decisions.check_active(peer, stop, self.proc)
                    self._respond({"id": event["id"], "result": {"outcome": outcome}})
                elif method == "session/prompt" and event["method"] == "session/update":
                    if payload.get("sessionId") != sid:
                        raise ValueError("Wrong ACP session")
                    update = payload["update"]
                    kind = update["sessionUpdate"]
                    if kind == "tool_call":
                        args = update.get("rawInput", update.get("args"))
                        if update["toolCallId"] in calls:
                            raise ValueError("Repeated tool call")
                        calls[update["toolCallId"]] = (update.get("name"), args)
                        if update.get("name") == "ask_question":
                            questions.append(args)
                    if kind in ("tool_call", "tool_call_update"):
                        key = update.get("toolCallId")
                        status = update.get("status")
                        finished = status in ("completed", "failed", "cancelled")
                        self._progress("generating" if finished else "tool")
                        if isinstance(key, str) and key in calls and status in ("in_progress", "completed", "failed"):
                            activity.report(key, calls[key][0], failed=status == "failed")
                    elif kind == "agent_message_chunk" and update["content"]["type"] == "text":
                        if not questions:
                            chunk = update["content"]["text"]
                            if not isinstance(chunk, str):
                                raise ValueError("Invalid assistant text")
                            self._progress("generating")
                            text.append(chunk)
                            if emit and chunk:
                                emit(chunk)
            if result is missing:
                raise WorkerFailure("exited")
            if not isinstance(result, dict):
                raise WorkerFailure("unknown")
            return result

        if self.sid is None:
            rpc("initialize", protocolVersion=1, clientCapabilities={})
            if previous:
                resumed = rpc("session/resume", sessionId=previous, cwd=os.getcwd(), mcpServers=[])
                if resumed.get("sessionId", previous) != previous:
                    raise ValueError("Unexpected ACP session on resume")
            else:
                session = rpc("session/new", cwd=os.getcwd(), mcpServers=[])
                sid = str(UUID(session["sessionId"]))
            if self.model:
                rpc("session/set_model", sessionId=sid, modelId=self.model)
        if turn:
            turn.initialized(sid)
        for _ in range(10):
            # A picker answer is a new text prompt. Never resend the original images.
            blocks = prompt if isinstance(prompt, list) else [{"type": "text", "text": prompt}]
            result = rpc("session/prompt", sessionId=sid, prompt=blocks)
            if result.get("stopReason") != "end_turn":
                raise WorkerFailure("unknown")
            if not questions:
                return sid, "".join(text) or ("Permission denied or cancelled." if denied else "Turn complete.")
            if len(questions) != 1 or peer is None:
                raise QuestionPaused("Unsupported ACP question")
            try:
                self._progress("question")
                with timer.pause():
                    prompt = decisions.ask(peer, questions.pop(), None, stop=stop, proc=self.proc)
                self._progress("generating")
            except WorkerFailure:
                raise
            except (TypeError, ValueError, AttributeError) as exc:
                raise QuestionPaused("Invalid question or answer") from exc
            if not prompt or prompt.startswith("/"):
                # The next ACP prompt would otherwise answer this unresolved question.
                raise QuestionPaused("Question unanswered")
        raise ValueError("Too many questions in one turn")
