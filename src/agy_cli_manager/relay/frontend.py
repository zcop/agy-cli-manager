"""Loopback Gemini endpoint in the network-isolated frontend."""
import hmac
import json
import select
from uuid import UUID
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

if __package__:
    from .titles import collect
    from .picker import Picker
    from .frontend_log import frontend_logs
    from .isolation import verify_offline
    from .translator import (AmbiguousHistory, InvalidConversation, conversation_id, encode_reply,
                             extract_prompt, observed_effort, observed_model)
else:  # Direct script execution inside the frontend sandbox.
    from titles import collect
    from picker import Picker
    from frontend_log import frontend_logs
    from isolation import verify_offline
    from translator import (AmbiguousHistory, InvalidConversation, conversation_id, encode_reply,
                            extract_prompt, observed_effort, observed_model)


class Frontend(BaseHTTPRequestHandler):
    relay_path = "/app/relay.sock"
    keepalive_seconds = 30

    def log_message(self, *args):
        pass

    def handle(self):
        # AGY can cancel even while we send a local error. Keep client disconnects
        # out of socketserver's traceback handler, which shares AGY's terminal.
        with suppress(BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            super().handle()

    def start_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.started = True

    def local_reply(self, message):
        self.start_stream()
        self.wfile.write(encode_reply(message))

    def request_error(self, message):
        data = json.dumps({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": message}}).encode()
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def offline_notice(self, detail, *, interrupted=False):
        if interrupted and getattr(self.server, "interactive", False):
            return ("Relay connection lost. " + detail + " Nothing will be resent. "
                    "Check agy-cli-manager relay sessions and any tool effects. "
                    "Use /relay current to check the connection.")
        return ("Relay is not running. " + detail + " Exit with /quit. "
                "Check agy-cli-manager relay sessions before retrying. "
                "Reopen with agy-cli-manager relay run.")

    def closed_picker(self, channel):
        # Never write a late decision. The relay may have sent a final
        # explanation while the native picker was waiting for the user.
        expired = "Relay decision expired. No answer sent."
        try:
            channel.settimeout(.25)
            with channel.makefile("rb") as reader:
                line = reader.readline(4096)
            if not line:
                return self.offline_notice(expired, interrupted=True)
            event = json.loads(line)
            if (isinstance(event, dict) and event.get("backend_exit") is True
                    and isinstance(event.get("final"), str)):
                return "No answer sent. " + event["final"].lstrip()
        except ConnectionError:
            return self.offline_notice(expired, interrupted=True)
        except (ValueError, OSError, RecursionError):
            pass
        return expired + " Check agy-cli-manager relay sessions."

    def do_POST(self):
        models = getattr(self.server, "model_ids", None)
        header, expected = (("Authorization", "Bearer " + self.server.key) if models
                            else ("X-Goog-Api-Key", self.server.key))
        if not hmac.compare_digest(self.headers.get(header, "").encode(), expected.encode()):
            self.send_error(403)
            return
        if not self.path.partition("?")[0].endswith(":streamGenerateContent"):
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            # AGY echoes the displayed history with its next prompt and every
            # picker answer. Full tool output can exceed the compact limit.
            limit = 32 * 1024 * 1024 if getattr(self.server, "full_stream", False) else 4_000_000
            if size > limit:
                self.request_error("Chat history is too large for this request. Reopen AGY and resume the "
                                   "backend chat. This request stayed local.")
                return
            if size <= 0:
                raise ValueError
            raw = self.rfile.read(size)
            # Requests can queue behind a long stream. As in forward(), AGY
            # uses one request per connection. Check for cancellation before
            # claiming a picker or sending a new command to the manager.
            if len(raw) != size or select.select([self.connection], [], [], 0)[0]:
                return
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError
            pending_picker = getattr(self.server, "pending_picker", None)
            if pending_picker:
                channel, picker = pending_picker
                closed = bool(select.select([channel], [], [], 0)[0])
                # Title generation, retries and unrelated requests can arrive
                # before the actual answer. They must not claim the open IPC.
                if not picker.addressed_by(body.get("contents")):
                    # An abandoned native picker may never send a callback. Only
                    # the same conversation can explicitly abandon its open IPC.
                    try:
                        sid, prompt, images = extract_prompt(body)
                    except (ValueError, RecursionError):
                        sid, prompt, images = None, None, None
                    cancel = (sid, prompt, images) == (picker.conversation, "/relay cancel", [])
                    if not cancel and not (closed and sid == picker.conversation):
                        self.local_reply("A relay decision is pending. Answer the picker or send "
                                         "/relay cancel in its conversation. This request stayed local.")
                        return
                else:
                    cancel = False
                    try:
                        sid = conversation_id(body)
                    except ValueError:
                        self.local_reply("Picker reply missing valid conversation metadata. No decision sent.")
                        return
                    if sid != picker.conversation:
                        self.local_reply("Picker reply belongs to another conversation. No decision sent.")
                        return
                self.server.pending_picker = None
                if closed:
                    with channel:
                        self.local_reply(self.closed_picker(channel))
                    return
                if cancel:
                    channel.close()
                    self.local_reply("Relay decision interrupted. No answer sent. "
                                     "Review relay sessions and any tool effects before continuing.")
                    return
                try:
                    answer = picker.consume(sid, body["contents"])
                except (ValueError, RecursionError) as exc:
                    # Only fixed picker validation messages may reach the UI.
                    reason = str(exc) if isinstance(exc, ValueError) else "Invalid reply structure"
                    channel.close()
                    self.local_reply(f"Relay rejected picker reply. {reason}. No decision sent. Review relay sessions.")
                    return
                message = {"picker": picker.call["id"], "answer": answer}
            else:
                sid, prompt, images = extract_prompt(body, history=getattr(self.server, "history", None))
                if models:
                    model = observed_model(self.path, body, models)
                    if not model:
                        self.local_reply("Unknown model or effort. Choose a listed model with /model. "
                                         "Your message stayed local.")
                        return
                    selection = {"model": model}
                else:
                    selection = observed_effort(self.path, body)
                request = str(UUID(bytes=hmac.digest(self.server.key.encode(), raw, "sha256")[:16]))
                message = [sid, prompt, request, selection]
                if images:
                    message.append(images)
                channel = socket.socket(socket.AF_UNIX)
        except InvalidConversation:
            self.request_error("Relay couldn't identify the chat. Check /resume before retrying. "
                               "This request stayed local.")
            return
        except AmbiguousHistory:
            self.request_error("Relay could not separate your message from earlier chat history. "
                               "Reopen AGY and use /resume to review the chat. This request stayed local.")
            return
        except (ValueError, RecursionError):
            self.request_error("Relay requires text or a matching picker reply. "
                               "Only inline PNG and JPEG images are supported with --decisions "
                               "(4 images, 2 MiB total). This request stayed local.")
            return
        self.started = False
        connected = bool(pending_picker)
        try:
            if not pending_picker:
                channel.connect(self.relay_path)
                connected = True
            channel.sendall(json.dumps(message).encode() + b"\n")
            # AGY retries after 60s without response headers. The worker may
            # spend longer than that on tools before it emits any visible text.
            # Keep print mode's HTTP error status for failures before output.
            if getattr(self.server, "interactive", False):
                self.start_stream()
            self.forward(channel, sid)
        except (OSError, ValueError) as exc:
            # Only the sandbox can answer when the relay itself has died.
            # Avoid transient HTTP errors that AGY could silently retry.
            offline = isinstance(exc, (ConnectionError, FileNotFoundError))
            if offline:
                detail = "The last request may be incomplete." if connected else "This message stayed local."
                notice = self.offline_notice(detail, interrupted=connected)
            else:
                notice = "Relay interrupted. Check agy-cli-manager relay sessions before retrying."
            with suppress(OSError):
                if self.started:
                    self.wfile.write(encode_reply("\n" + notice))
                elif offline and getattr(self.server, "interactive", False):
                    self.local_reply(notice)
                else:
                    self.request_error(notice)
        finally:
            if not getattr(self.server, "pending_picker", None):
                channel.close()

    def forward(self, channel, sid):
        pending = bytearray()
        # AGY's gateway has its own five-minute stream idle timeout. Keep it
        # alive even while the worker is waiting for terminal confirmation.
        interval = self.keepalive_seconds if getattr(self.server, "interactive", False) else None
        while True:
            readable, _, _ = select.select([channel, self.connection], [], [], interval)
            if self.connection in readable:
                return  # HTTP client left. Closing the IPC socket cancels the worker.
            if not readable:
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                continue
            data = channel.recv(65536)
            if not data:
                raise ConnectionError("Incomplete relay stream")
            pending.extend(data)
            while (end := pending.find(b"\n")) >= 0:
                event = json.loads(pending[:end])
                del pending[:end + 1]
                final = "final" in event
                text = event.get("final" if final else "delta")
                if "picker" not in event and not isinstance(text, str):
                    raise ValueError
                if "picker" in event and pending:
                    # No further event is valid while awaiting an answer,
                    # except a terminal failure. Drain it instead of losing
                    # the reason and presenting an already expired picker.
                    continue
                if not self.started:
                    self.start_stream()
                if "picker" in event:
                    picker = Picker(sid, event["picker"], call_id=event["id"],
                                    gateway=bool(getattr(self.server, "model_ids", None)))
                    candidate = {"index": 0, "finishReason": "STOP", "content": {
                        "role": "model", "parts": [picker.part]}}
                    self.wfile.write(("data: " + json.dumps({"candidates": [candidate]}) + "\n\n").encode())
                    self.server.pending_picker = (channel, picker)
                    return
                self.wfile.write(encode_reply(text, final=final, thought=event.get("thought") is True))
                self.wfile.flush()
                if final:
                    return


def main():
    admin = Path("/etc/antigravity/admin_settings.json")
    interactive = os.getenv("RELAY_INTERACTIVE") == "1"
    show_banner = interactive and admin.is_file()
    verify_offline(report=not show_banner)
    folder = Path.home() / ".gemini/antigravity-cli"
    folder.mkdir(parents=True, exist_ok=True)
    if not os.statvfs(folder / "conversations").f_flag & os.ST_RDONLY:
        raise RuntimeError("Frontend conversation history must be read-only")
    settings = folder / "settings.json"
    models = (frozenset(item["modelId"] for item in json.loads(admin.read_text())["models"]["list"])
              if admin.is_file() else None)
    if not settings.exists():
        settings.write_text('{}' if models else '{"modelProvider":"gemini"}')
    with HTTPServer(("127.0.0.1", 0), Frontend) as server:
        server.key = secrets.token_hex(32)
        server.history = folder / "conversations"
        server.model_ids = models
        server.interactive = interactive
        server.full_stream = interactive and os.environ.pop("RELAY_FULL_STREAM", None) == "1"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS="disabled:")
        if models:
            env.update(AGY_LLM_GATEWAY_API_KEY=server.key, AGY_LLM_GATEWAY_URL=url)
        else:
            env.update(GEMINI_API_KEY=server.key, GOOGLE_GEMINI_BASE_URL=url)
        if show_banner:
            # AGY owns its header. Identify the relay before handing over the
            # terminal, without rewriting AGY's output or touching its version.
            env["AGY_CLI_HIDE_ACCOUNT_INFO"] = "1"
            print("agy-cli-manager · Local relay · Quota  /relay usage", file=sys.stderr, flush=True)
            if server.full_stream:
                print("Full stream · Tool inputs and results may contain sensitive data.", file=sys.stderr, flush=True)
            if backend := env.pop("RELAY_BACKEND_DIR", None):
                print(f"Backend project  {backend}", file=sys.stderr, flush=True)
        with frontend_logs(sys.argv[1:]) as (args, _):
            code = subprocess.call(["/app/agy", *args], env=env)
        if code == 0 and os.getenv("RELAY_TITLES") == "1":
            server.shutdown()
            if getattr(server, "pending_picker", None):
                server.pending_picker[0].close()
            try:
                changes = collect(folder)
                if changes:
                    with socket.socket(socket.AF_UNIX) as channel:
                        channel.settimeout(5)
                        channel.connect(Frontend.relay_path)
                        channel.sendall(json.dumps({"titles": changes}).encode() + b"\n")
                        with channel.makefile("rb") as response:
                            if json.loads(response.readline(128)) != {"saved": True}:
                                raise ValueError
            except (OSError, ValueError, sqlite3.Error):
                print("Relay could not save frontend titles.", file=sys.stderr)
        return code


if __name__ == "__main__":
    sys.exit(main())
