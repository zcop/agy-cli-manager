"""Opt-in AGY ACP worker. One active turn and at most one pending choice."""
import json
import os
from uuid import UUID

from . import decisions
from .follow_up import FollowUp
from .persistent import PersistentWorker
from .quota import WorkerFailure, classify
from .stream import ToolActivity, TurnTimer, events, write_input


class QuestionPaused(ValueError):
    """The active prompt ended without an unambiguous answer."""


class ACPWorker(PersistentWorker):
    local_review = None
    follow_up = "queue"

    def _arguments(self, command, previous):
        self.sequence = 0
        self.model = command[command.index("--model") + 1] if "--model" in command else None
        return [command[0], "acp"]

    def _respond(self, message):
        data = json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n"
        if len(data) > 4096 or write_input(self.proc, data) != len(data):
            raise ValueError("Could not deliver ACP answer")

    def _exchange(self, prompt, previous, timeout, turn, emit, peer, on_activity, on_update, chat):
        timer = TurnTimer.for_worker(timeout)
        activity = ToolActivity(on_activity, chat, timer.progress)
        stop = getattr(turn, "stop", None)
        sid = previous
        text = []
        questions = []
        seen = set()
        calls = {}
        denial = None
        message = None
        interactive = bool(chat or on_activity or on_update)

        def cancelled(reason):
            nonlocal denial
            denial = reason if interactive else "Permission denied or cancelled."

        def display_update(update, *, live):
            nonlocal message
            kind = update["sessionUpdate"]
            fields = {k: v for k, v in update.items() if k != "sessionUpdate"}
            content = fields.get("content")
            if (kind in ("agent_thought_chunk", "agent_message_chunk") and isinstance(content, dict)
                    and content.get("type") == "text" and isinstance(content.get("text"), str)):
                fields.pop("content")
                # The same message ID is repeated on every token. Show it
                # once before the message so text chunks stay contiguous.
                current = (kind, fields.get("messageId"))
                if current == message:
                    fields.pop("messageId", None)
                message = current
                extra = {k: v for k, v in content.items() if k not in ("type", "text")}
                if extra:
                    fields["content"] = extra
                if fields:
                    on_update(kind, fields)
                if kind == "agent_thought_chunk":
                    on_update("thinking", content["text"])
                elif not live or questions:
                    # Normal live assistant text already goes through emit().
                    on_update(kind, content["text"])
                return
            message = None
            on_update(kind, fields)

        def rpc(method, *, follow=False, **params):
            self.sequence += 1
            request = dict(jsonrpc="2.0", id=self.sequence, method=method, params=params)
            data = json.dumps(request).encode() + b"\n"
            extra = None
            if follow and self.follow_up == "immediate" and self.local_review is not None and peer is not None:
                extra = FollowUp(self.local_review, sid, self.sequence)
            try:
                return receive(method, data, extra)
            finally:
                if extra:
                    extra.close()

        def receive(method, data, extra):
            missing = object()
            result = missing
            starting = []
            for event in events(self.proc, timer, peer, input_data=data, rpc_id=self.sequence,
                                stop=stop, follow_up=extra):
                if extra:
                    self.sequence = extra.current
                if "method" not in event:
                    # AGY ends the previous RPC when it accepts new input, even
                    # while it is still streaming the original assistant step.
                    older = extra is not None and extra.superseded is not None
                    expected = extra.superseded if older else self.sequence
                    if type(event.get("id")) is not int or event["id"] != expected or result is not missing:
                        raise ValueError("Unexpected ACP reply")
                    if "error" in event:
                        if on_update and method == "session/prompt":
                            on_update("Error", event["error"])
                        raise WorkerFailure(classify(event["error"]))
                    if older:
                        if not isinstance(event.get("result"), dict) or event["result"].get("stopReason") != "end_turn":
                            raise WorkerFailure("unknown")
                        extra.superseded = None
                        continue
                    result = event["result"]
                    continue
                payload = event.get("params", {})
                if "id" in event:
                    if (event["method"] != "session/request_permission" or method != "session/prompt"
                            or payload.get("sessionId") != sid):
                        raise ValueError("Unsupported ACP request")
                    call = payload["toolCall"]
                    key = call["toolCallId"]
                    if extra:
                        extra.pause(key)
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
                        # The local dialog leaves the same frontend response
                        # open, so the result can finish the original tool line.
                        with timer.pause(picker=self.local_review is None):
                            decision = decisions.permission(peer, self.root, call, None, self._progress,
                                                            stop=stop, proc=self.proc, on_cancel=cancelled,
                                                            retry_unrecognized=interactive,
                                                            local_review=self.local_review)
                        self._progress("tool" if decision == "allow_once" else "generating")
                        if decision == "reject_once":
                            cancelled("Permission denied in chat.")
                    else:
                        cancelled("AGY did not offer a supported one-time permission choice.")
                    outcome = {"outcome": "cancelled"}
                    if decision in ("allow_once", "reject_once") and decision in options:
                        outcome = {"outcome": "selected", "optionId": options[decision]}
                    timer.check()
                    decisions.check_active(peer, stop, self.proc)
                    self._respond({"id": event["id"], "result": {"outcome": outcome}})
                elif event["method"] == "session/update":
                    if method != "session/prompt":
                        # Never interpret setup or replay events as new tool
                        # calls or decisions. Verify the chat before display.
                        if on_update and method == "session/new":
                            starting.append(payload)
                        elif on_update and sid and payload.get("sessionId") == sid:
                            display_update(payload["update"], live=False)
                        continue
                    if payload.get("sessionId") != sid:
                        raise ValueError("Wrong ACP session")
                    update = payload["update"]
                    kind = update["sessionUpdate"]
                    if on_update:
                        display_update(update, live=True)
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
                        if extra:
                            extra.tool(key, calls.get(key, (None,))[0], status)
                        finished = status in ("completed", "failed", "cancelled")
                        self._progress("generating" if finished else "tool")
                        if isinstance(key, str) and key in calls and status in (
                                "in_progress", "completed", "failed", "cancelled"):
                            activity.report(key, *calls[key], state=status, output=update.get("rawOutput"))
                    elif kind == "agent_thought_chunk":
                        content = update.get("content")
                        if isinstance(content, dict) and content.get("type") == "text":
                            chunk = content.get("text")
                            if timer.progress and not on_update and (not chat or chat.thought_delta) and chunk:
                                timer.progress.thinking_started()
                            if chat:
                                chat.thinking(chunk)
                    elif kind == "agent_message_chunk" and update["content"]["type"] == "text":
                        if not questions:
                            chunk = update["content"]["text"]
                            if not isinstance(chunk, str):
                                raise ValueError("Invalid assistant text")
                            self._progress("generating")
                            text.append(chunk)
                            if emit and chunk:
                                emit(chunk)
                elif on_update and sid and payload.get("sessionId") == sid:
                    on_update(event["method"], payload)
            if result is missing:
                raise WorkerFailure("exited")
            if not isinstance(result, dict):
                raise WorkerFailure("unknown")
            if starting:
                created = str(UUID(result["sessionId"]))
                for payload in starting:
                    if payload.get("sessionId") == created:
                        display_update(payload["update"], live=False)
            if on_update and method == "session/prompt":
                on_update("Result", result)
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
        for index in range(10):
            # A picker answer is a new text prompt. Never resend the original images.
            blocks = prompt if isinstance(prompt, list) else [{"type": "text", "text": prompt}]
            result = rpc("session/prompt", sessionId=sid, prompt=blocks, follow=index == 0)
            if result.get("stopReason") != "end_turn":
                raise WorkerFailure("unknown")
            if not questions:
                return sid, "".join(text) or denial or "Turn complete."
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
