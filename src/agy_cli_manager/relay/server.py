"""One private manager relay per launched frontend. Linux only."""
import hashlib
import json
import os
import select
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing, contextmanager, suppress, nullcontext
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4
from dataclasses import dataclass

from agy_cli_manager import model_catalog, quota_checks
from agy_cli_manager.account_readiness import AccountBlock, active_account, cached_quota_block
from agy_cli_manager.manager import (
    account_dir, build_paths, default_root, load_state, manager_lock, get_features, SWITCH_RECOVERY_MESSAGE,
    get_live_dir, resolve_agy_binary, require_feature, _model_quota_family, _quota_policy,
)
from agy_cli_manager.profile_history import MIGRATION, RESUME, history_home
from .isolation import can_mirror, sandbox_command, workspace_args
from .lifetime import RECOVERY, guard_frontend, start_worker
from . import commands, continuation, coordination, frontend_preferences, graceful, quota, recovery, settings, switch_pause, titles
from .quota import worker_environment
from .sessions import Turn, TurnBlocked
from .runtime import Registration
from .translator import image_blocks
from .persistent import PersistentWorker, retire_idle
from .acp import ACPWorker, QuestionPaused
from .display import ChatStream
from .stream import TurnTimer, events, response
from .history import CONVERSATIONS, catalog, history_selection, prepare_projects, resolve_resume_args, snapshot_history

MAX_REQUEST_BYTES = 8_000_000


class AccountError(ValueError):
    """Safe to display. Never include raw credential or state values."""


class QuotaBlocked(AccountError):
    """A quota limit blocked the turn. Interactive clients can show the pool rule."""


class BackendExited(AccountError):
    """The backend closed without a usable answer. The relay is still alive."""

    def __init__(self):
        super().__init__("Backend AGY stopped unexpectedly. This turn may be incomplete. "
                         "Check the chat and any tool results.")


class EmptyPool(AccountError):
    """Allow the isolated frontend to show setup instructions."""


def _quota_error(paths, home, message):
    """Offer a switch only if verification left the same account in service."""
    state = load_state(paths)
    if state.get("active") == home.name and not switch_pause.status(state):
        return QuotaBlocked(message)
    return AccountError(message)


def _account_error(block, family, pool_policy):
    """Translate manager readiness into safe, actionable frontend messages."""
    if block.reason == "empty_pool":
        return EmptyPool(
            "agy-cli-manager has no saved accounts. Your message stayed local.\n\n"
            "In a terminal, add an account with `agy-cli-manager login work` "
            "or import your existing login with `agy-cli-manager import-current work`.\n\n"
            "Run `agy-cli-manager switch work`, then resend your message. "
            "You can replace `work` with your preferred account name."
        )
    if block.reason == "no_active_account":
        return AccountError("No saved account selected. Run agy-cli-manager switch NAME.")
    if block.reason == "disabled":
        return AccountError("Active account disabled. Run agy-cli-manager switch NAME.")
    if block.reason == "cooldown":
        return AccountError("Active account in cooldown. Wait or run agy-cli-manager switch NAME.")
    if block.reason == "invalid_credential":
        return AccountError(
            "Missing, invalid or expired credential. Run agy-cli-manager login NAME "
            "or agy-cli-manager switch NAME."
        )
    label = "Gemini" if family == "gemini" else "Claude/GPT"
    if block.reason == "quota_exhausted":
        if pool_policy:
            return QuotaBlocked(f"The active account reports 0% {label} quota. Check /relay usage for other pools.")
        return QuotaBlocked(f"The active account reports 0% {label} quota. Check agy-cli-manager status "
                            "or run agy-cli-manager switch NAME.")
    if block.reason == "all_quota_exhausted":
        timing = f"Earliest known reset is {block.reset_at.isoformat()}." if block.reset_at else "Reset time is unknown."
        return QuotaBlocked(f"All enabled accounts report 0% {label} quota. {timing} "
                            "Run agy-cli-manager refresh-usage to recheck the active account.")
    return AccountError("Account unavailable. Check agy-cli-manager status.")


def check_cached_quota(accounts, active, family="gemini", *, pool_policy=False):
    block = cached_quota_block(accounts, active, family)
    if block:
        raise _account_error(block, family, pool_policy)


def active_profile(paths, *, for_turn=False, for_history=False, check_quota=True, family="gemini"):
    """Check local state under the manager lock without probing or switching."""
    state = load_state(paths)
    require_feature(state, "relay")
    if state.get("pending_relay_switch"):
        raise AccountError(SWITCH_RECOVERY_MESSAGE + " Your message stayed local.")
    if MIGRATION in state and (for_turn or for_history):
        raise AccountError(RESUME)
    if for_turn and (paused := switch_pause.status(state)):
        raise AccountError(paused["message"] + " Your message stayed local.")
    account = active_account(paths, state, family=family if for_turn else None, check_quota=check_quota)
    if isinstance(account, AccountBlock):
        raise _account_error(account, family, _quota_policy(state.get("quota_policy"))["configured"])
    home = account.home
    if for_turn or for_history:
        try:
            storage = history_home(paths, state, home, create=for_turn)
        except (OSError, ValueError) as exc:
            raise AccountError("History unavailable. Check agy-cli-manager share-history.") from exc
        if for_history:
            return storage, account.proxy
    return home, account.proxy


def _refresh_usage(paths, binary):
    """Check the current saved profile without admitting a chat turn or switching."""
    with coordination.admission(paths):
        home, proxy = active_profile(paths)
        refreshed = quota_checks.refresh_locked(paths, home.name, binary, worker_environment(home, proxy))
        report = commands.usage_text(load_state(paths), refreshed=refreshed)
        return report if refreshed else "Live quota check failed.\n" + report


def _preferred_model(models, *folders):
    """Read only an advertised preference. Never mount the host's settings."""
    for folder in folders:
        if folder is None:
            continue
        path = folder / "antigravity-cli/settings.json"
        try:
            if not path.is_file() or path.stat().st_size > 1_000_000:
                continue
            preference = json.loads(path.read_bytes()).get("model")
        except (OSError, ValueError, AttributeError, RecursionError):
            continue
        for model, label in models.items():
            if preference in (model, label):
                return model
    return next(iter(models))


def _active_models(paths, binary, *, refresh=False):
    """Discover outside admission, then verify the profile is still active."""
    with coordination.admission(paths):
        home, proxy = active_profile(paths)
    models = model_catalog.get_catalog(paths, home, binary, worker_environment(home, proxy), refresh=refresh)
    with coordination.admission(paths):
        if active_profile(paths)[0] != home:
            raise AccountError("The account changed during model discovery. Use /relay models to retry.")
        live = get_live_dir(load_state(paths))
    return home, models, live


def _frontend_models(paths, binary, args, interactive):
    """Return the launch snapshot. Print and structured clients retain their wire format."""
    if args != ["models"] and (
            not interactive or not sys.stdin.isatty()
            or args in (["--help"], ["-h"], ["help"], ["--version"], ["version"])):
        return None
    try:
        home, models, live = _active_models(paths, binary)
        return home.name, models, _preferred_model(models, home / ".gemini", live)
    except (ValueError, OSError) as exc:
        if args == ["models"]:
            raise ValueError("Could not list models. Check the active account and try again.") from exc
        print("Relay could not load the active account's model list. Using the backend default. "
              "Use /relay models refresh to retry.", file=sys.stderr)
        return None, {commands.BACKEND_DEFAULT: "Backend default"}, commands.BACKEND_DEFAULT


def _mount_models(cmd, directory, models, default):
    config = {"models": {"defaultModelId": commands.gateway_id(default), "list": [
        {"modelId": commands.gateway_id(key), "displayName": label} for key, label in models.items()]}}
    path = directory / "admin_settings.json"
    path.write_text(json.dumps(config))
    cmd.extend(["--dir", "/etc/antigravity", "--ro-bind", str(path), "/etc/antigravity/admin_settings.json"])


@dataclass
class ManagedWorker:
    binary: Path
    root: Path
    failover: bool = False
    idle_seconds: int = 0
    persistent: PersistentWorker | None = None
    decisions: bool = False
    continuation_mode: str | None = None
    catalog_account: str | None = None
    model_ids: tuple[str, ...] = ()
    task_timeout_seconds: int = 0
    stream: str = settings.DEFAULT_STREAM
    follow_up: str = settings.DEFAULT_FOLLOW_UP

    def active_models(self, refresh=False):
        try:
            return _active_models(build_paths(self.root), self.binary, refresh=refresh)[1]
        except AccountError:
            raise
        except (OSError, ValueError) as exc:
            raise AccountError("Could not load the active account's models. Try /relay models refresh.") from exc

    def check_model(self, paths, home, proxy, model):
        # Admission is held here. The manager's versioned cache can change
        # during a chat, even without a switch to another profile.
        try:
            models = model_catalog.get_catalog(paths, home, self.binary, worker_environment(home, proxy))
        except (ValueError, OSError) as exc:
            raise AccountError("Could not check the active account's models. No prompt was sent to it. "
                               "Try /relay models refresh.") from exc
        if model not in models:
            raise AccountError("The active account does not offer this model or effort. No prompt was sent to it. "
                               "Use /relay models, then /relay model ID.")

    def __call__(self, prompt, previous, **options):
        if self.model_ids or self.catalog_account:
            options["check_model"] = self.check_model
        return backend(self.binary, prompt, previous, root=self.root, failover=self.failover,
                       persistent=self.persistent, continuation_mode=self.continuation_mode,
                       task_timeout_seconds=self.task_timeout_seconds, **options)


def _validate_choices(choices):
    if choices and set(choices) - {"model", "effort"}:
        raise AccountError("The relay only supports backend model and effort overrides. "
                           "The active saved profile controls tool permissions.")


def backend(binary, prompt, previous, *, root=None, turn=None, emit=None, peer=None, failover=False, registration=None,
            choices=None, persistent=None, images=None, continuation_mode=None, check_model=None,
            task_timeout_seconds=0, on_quiet=None, on_activity=None, on_update=None, chat=None, progress=None):
    _validate_choices(choices)
    mode = continuation.effective_mode(failover, continuation_mode, decisions=isinstance(persistent, ACPWorker))
    content = prompt
    if images is not None:
        if not isinstance(persistent, ACPWorker) or prompt.lstrip().startswith("/"):
            raise AccountError("Images require a regular prompt in --decisions mode. Your message stayed local.")
        try:
            content = [{"type": "text", "text": prompt}, *image_blocks(images)]
        except ValueError as exc:
            raise AccountError("Invalid image attachment. Your message stayed local.") from exc
    paths = build_paths(root or default_root())
    on_hold = progress.queued if progress else None
    with (graceful.admit(paths, binary, turn, peer, on_hold=on_hold) if turn else manager_lock(paths)) as admission:
        if peer is not None and select.select([peer], [], [], 0)[0]:
            raise AccountError("The frontend disconnected before generation.")
        if turn:
            group, previous = admission
        if isinstance(persistent, ACPWorker):
            if (choices or {}).get("effort"):
                raise AccountError("Decision mode does not support effort overrides. Use /relay effort default.")
            if prompt.lstrip().startswith("/") and prompt != "/compact":
                raise AccountError("Unsupported backend slash command in decision mode. Your message stayed local.")
        model = (choices or {}).get("model")
        family = _model_quota_family(model) if model else "gemini"
        # AGY can report 0% while requests still succeed. graceful.admit already
        # applied the threshold rule. Only a failed turn can escalate it.
        home, proxy = active_profile(paths, for_turn=True, check_quota=False, family=family)
        if model and check_model:
            check_model(paths, home, proxy, model)
        if previous:
            source = (home / CONVERSATIONS).resolve() / f"{UUID(previous)}.db"
            if not source.is_file() or source.resolve() != source:
                raise AccountError(
                    "This conversation is unavailable in the active account. Your message stayed local. "
                    "Switch back to the original account or start a new chat."
                )
        if previous and (not persistent or prompt == "/compact"):
            if persistent:
                persistent.close()
            retire_idle(paths.root, previous)
        env = worker_environment(home, proxy)
        offsets = quota.log_offsets(home) if turn and get_features(paths)["log-watch"] else None
        if turn:
            turn.begin(home.name, shared=(home / CONVERSATIONS).is_symlink())
            if previous != turn.previous:
                raise AccountError("Conversation changed. Check relay history.")
            if (mode != "off" and previous
                    and not prompt.lstrip().startswith("/") and (home / CONVERSATIONS).is_symlink()):
                turn.checkpoint = continuation.checkpoint(home, previous, mode=mode)
        try:
            control = (registration.cancellable(turn.request, peer)
                       if registration and turn and peer is not None else nullcontext())
            with control:
                timer = TurnTimer(task_timeout_seconds, on_quiet=on_quiet, progress=progress)
                options = dict(turn=turn, emit=emit, peer=peer, registration=registration,
                               choices=choices, persistent=persistent, timeout=timer, on_activity=on_activity,
                               on_update=on_update, chat=chat)
                try:
                    with group.running(turn) if turn else nullcontext():
                        back, reply = worker_turn(binary, content, previous, env, **options)
                except (quota.WorkerFailure, coordination.SwitchInterrupted) as exc:
                    # A crash requires user review, even when another worker
                    # just logged an account limit or initiated a switch.
                    if isinstance(exc, quota.WorkerFailure) and str(exc) == "exited":
                        raise BackendExited() from exc
                    # Only the switch owner verifies quota. A second worker
                    # can fail at the same time and receive the same notice.
                    interrupted = isinstance(exc, coordination.SwitchInterrupted)
                    trigger = group.trigger if turn else None
                    kind = str(exc)
                    if trigger or interrupted:
                        message = "A quota switch interrupted this turn."
                    else:
                        # A new log event can prompt verification and a warning.
                        # Only an explicit worker quota error can authorize continuation.
                        if kind == "unknown" and quota.new_quota_event(home, offsets):
                            kind = "quota"
                        message = quota.failure_message(
                            paths, home, binary, env, kind,
                            request=turn.request if turn and failover else None, family=family,
                            before_switch=group.interrupt if turn else None)
                        trigger = turn.request if turn else None
                    checkpoint = turn.checkpoint if turn and failover else None
                    if (not trigger or not checkpoint or (not interrupted and str(exc) != "quota")
                            or not checkpoint.eligible(load_state(paths), home.name, trigger, interrupted=interrupted)):
                        message += " Review history before retrying."
                        if kind == "quota":
                            raise _quota_error(paths, home, message) from exc
                        raise AccountError(message) from exc
                    # The switch may have been triggered by a different model
                    # family. Keep the stricter check for automatic continuation.
                    replacement, proxy = active_profile(paths, for_turn=True, family=family)
                    if model and check_model:
                        check_model(paths, replacement, proxy, model)
                    if not checkpoint.saved(replacement, prompt):
                        raise AccountError(message + " Could not verify saved progress. Review history.") from exc
                    if peer is not None and select.select([peer], [], [], 0)[0]:
                        raise ConnectionAbortedError
                    timer.check()
                    turn.transfer(home.name, replacement.name)
                    if progress:
                        progress.last_action = "Switched accounts and requested continuation"
                    try:
                        with group.running(turn):
                            back, reply = worker_turn(binary, "continue", previous,
                                                      worker_environment(replacement, proxy), **options)
                    except (quota.WorkerFailure, coordination.SwitchInterrupted) as failure:
                        if isinstance(failure, quota.WorkerFailure) and str(failure) == "exited":
                            raise BackendExited() from failure
                        raise AccountError("Continuation failed after switching. Review history.") from failure
            if turn:
                try:
                    turn.complete(back)
                except BaseException:
                    if persistent:
                        persistent.close()
                    raise
            return back, reply
        except (AccountError, TurnBlocked):
            raise
        except ConnectionAbortedError as exc:
            raise AccountError("Turn interrupted. Review history and any tool effects before retrying.") from exc
        except QuestionPaused as exc:
            raise AccountError("Backend question skipped or unsupported. No answer was sent. "
                               "Review the conversation before continuing.") from exc
        except subprocess.TimeoutExpired as exc:
            raise AccountError("The AGY worker timed out. Check conversation history before retrying.") from exc
        except (OSError, ValueError, IndexError, KeyError, AttributeError, TypeError,
                subprocess.SubprocessError) as exc:
            raise AccountError(
                "The AGY worker could not complete this turn. Check agy-cli-manager relay doctor "
                "and review history before retrying."
            ) from exc


def worker_turn(binary, prompt, previous, env, *, choices=None, persistent=None, **options):
    # AGY 1.5.30 ignores --mode plan when slash commands are disabled.
    _validate_choices(choices)
    compact = prompt == "/compact"
    if compact and not previous:
        raise ValueError("Compaction needs an existing conversation")
    command = [binary] if compact else [binary, "--disable-slash-commands"]
    for name in ("model", "effort"):
        if choices and name in choices:
            command.extend(["--" + name, choices[name]])
    if persistent and not compact:
        options.pop("registration", None)
        return persistent.run(command, prompt, previous, env, **options)
    if persistent:
        persistent.close()
    back, reply = execute_worker(command, prompt, previous, env, **options)
    return back, "Backend conversation compacted." if compact else reply


def execute_worker(command, prompt, previous, env, *, timeout=None, turn=None, emit=None, peer=None, registration=None,
                   on_activity=None, on_update=None, chat=None):
    cmd = [*command, "--output-format", "stream-json"]
    if previous:
        cmd.extend(["--conversation", previous])
    cmd.append("--print=" + prompt)
    with start_worker(cmd, env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as proc:
        try:
            lifetime = registration.worker(proc.pid, turn.request) if registration and turn else nullcontext()
            with lifetime:
                records = events(proc, timeout, peer, stop=getattr(turn, "stop", None))
                result = response(records, previous, turn, emit, on_activity=on_activity, on_update=on_update,
                                  chat=chat, progress=getattr(timeout, "progress", None))
        except BaseException:
            # Tool subprocesses can outlive AGY and retain the pipe after timeout.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
        if proc.returncode:
            raise quota.WorkerFailure("exited")
    return result


class Request(socketserver.StreamRequestHandler):
    def _save_routes(self, *, first_turn=None):
        path = getattr(self.server, "snapshot", None)
        if path is not None:
            try:
                recovery.save(path, self.server.commands, self.server.opened, first_turn=first_turn)
            except (OSError, ValueError):
                # Never restart with obsolete routing after a failed update.
                path.unlink(missing_ok=True)
                raise

    def _idle_notice(self):
        worker = self.server.worker
        if (getattr(self.server, "show_notices", False) and isinstance(worker, ManagedWorker)
                and worker.persistent and worker.persistent.take_idle_exit()):
            # Keep this separate from the streamed text used to deduplicate replies.
            notice = "Backend AGY stopped unexpectedly while idle. No turn was interrupted.\n\n"
            self.wfile.write(json.dumps({"delta": notice}).encode() + b"\n")

    def _with_notice(self, reply, turn):
        if not getattr(self.server, "show_notices", False) or not isinstance(self.server.worker, ManagedWorker):
            return reply
        router = getattr(self.server, "commands", None)
        if router and turn:
            # Local feedback must never turn a completed reply into a failed request.
            with suppress(OSError, ValueError, TypeError):
                notice = router.switch_notice(turn.notice)
                if notice:
                    return reply + "\n\n" + notice
        return reply

    def handle(self):
        streaming = False
        exited = False
        turn = None

        def delta(text):
            self.wfile.write(json.dumps({"delta": text}).encode() + b"\n")

        def thought_delta(text):
            self.wfile.write(json.dumps({"delta": text, "thought": True}).encode() + b"\n")

        chat = ChatStream(delta)

        try:
            line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            if not line.endswith(b"\n"):
                raise ValueError
            message = json.loads(line)
            if (isinstance(message, dict) and set(message) == {"titles"}
                    and getattr(self.server, "initial_titles", None) is not None):
                titles.save(self.server.database, message["titles"], initial=self.server.initial_titles,
                            aliases=self.server.aliases, opened=self.server.opened, routes=self.server.commands.redirected)
                self.wfile.write(b'{"saved":true}\n')
                return
            if not isinstance(message, list) or len(message) not in (2, 3, 4, 5):
                raise ValueError("Invalid relay request")
            selection = message[3] if len(message) >= 4 else None
            streaming = len(message) >= 3
            request = str(UUID(message[2])) if streaming else str(uuid4())
            sid, prompt = message[:2]
            sid = str(UUID(sid))
            front = self.server.aliases.get(sid, sid)
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 120000:
                raise ValueError
            images = None
            if len(message) == 5:
                images = message[4]
                if (images is None or prompt.lstrip().startswith("/")
                        or not isinstance(self.server.worker, ManagedWorker)):
                    raise AccountError("Images require a regular prompt in --decisions mode. Your message stayed local.")
            router = getattr(self.server, "commands", None)
            opened = getattr(self.server, "opened", set())
            worker = self.server.worker
            if streaming:
                if getattr(self.server, "restarted", False):
                    self.wfile.write(b'{"delta":"Relay restarted. No requests were replayed.\\n\\n"}\n')
                    self.server.restarted = False
                self._idle_notice()
            if router:
                router.observe(sid, selection)
                try:
                    local = router.handle(sid, prompt, request, aliases=self.server.aliases, opened=opened)
                finally:
                    # A failed selection or /relay stop can still block further prompts.
                    self._save_routes()
                if local is not None:
                    self.wfile.write(json.dumps({"final": local} if streaming else local).encode() + b"\n")
                    return
                front, resumed = router.route(sid, self.server.aliases, opened)
                if commands.parse_command(prompt) == ("compact", []):
                    if not resumed:
                        raise TurnBlocked("Start or resume a conversation before compacting it.")
                    prompt = "/compact"
            else:
                resumed = sid in self.server.aliases or front in opened
            with closing(sqlite3.connect(self.server.database)) as db:
                expected = router.selected.get(sid) if router else None
                if expected is None and sid in self.server.aliases and front == self.server.aliases[sid]:
                    expected = sid
                turn = Turn(db, front, request, resumed=resumed, expected=expected)
                notices = streaming and getattr(self.server, "show_notices", False) and isinstance(worker, ManagedWorker)
                if isinstance(worker, ManagedWorker):
                    if not resumed:
                        self._save_routes(first_turn=(front, request))
                    view = worker.stream if notices else None
                    if view == "chat" and worker.model_ids:
                        chat.thought_delta = thought_delta
                    back, reply = worker(prompt, None, turn=turn, images=images, emit=chat.emit if streaming else None,
                                         progress=chat if notices else None,
                                         on_activity=chat.activity if view == "compact" else None,
                                         chat=chat if view == "chat" else None,
                                         on_update=chat.update if view == "full" else None,
                                         peer=getattr(self, "connection", None),
                                         registration=getattr(self.server, "registration", None),
                                         choices=router.effective_choices(sid) if router else None)
                    if streaming:
                        # Reuse may have discovered an exit just as the prompt arrived.
                        self._idle_notice()
                else:
                    turn.begin(None, shared=True)
                    back, reply = worker(prompt, turn.previous)
                    turn.complete(back)
                if hasattr(self.server, "opened") and front not in self.server.opened:
                    self.server.opened.add(front)
                    self._save_routes()
                reply = chat.finish(reply, interactive_turn=turn if notices else None)
                reply = self._with_notice(reply, turn)
        except (AccountError, TurnBlocked) as exc:
            reply = ("\n" if chat.started else "") + str(exc)
            exited = isinstance(exc, BackendExited)
            if isinstance(exc, AccountError) and turn and turn.started:
                reply += f" After reviewing the outcome, run agy-cli-manager relay acknowledge {turn.request}."
            if isinstance(exc, QuotaBlocked):
                reply = self._with_notice(reply, turn)
        except (OSError, ValueError, TypeError, IndexError, AttributeError, KeyError,
                subprocess.SubprocessError, sqlite3.Error) as exc:
            print("Manager relay failed:", type(exc).__name__, file=sys.stderr)
            reply = None
        with suppress(BrokenPipeError, ConnectionResetError):
            final = {"final": reply}
            if exited:
                final["backend_exit"] = True
            self.wfile.write(json.dumps(final if streaming else reply).encode() + b"\n")


def workspace_dir(root):
    workspace = hashlib.sha256(os.fsencode(Path.cwd())).hexdigest()
    return root / "relay" / workspace


def workspace_chats(paths, prefix=None):
    with coordination.admission(paths) if sys.platform.startswith("linux") else manager_lock(paths):
        try:
            home, _ = active_profile(paths, for_history=True)
            chats = catalog(workspace_dir(paths.root) / "sessions.sqlite", home, prefix=prefix)
        except EmptyPool:
            return []
        except (sqlite3.Error, OSError) as exc:
            raise ValueError("Could not read the relay history index.") from exc
    return chats


def list_history(paths):
    chats = workspace_chats(paths)
    if not chats:
        return []
    database = workspace_dir(paths.root) / "sessions.sqlite"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        names = titles.labels(db)
    return [{"conversation_id": chat.back, "size_bytes": chat.size, "modified": chat.modified,
             "title": names.get((chat.front, chat.back))} for chat in chats]


@contextmanager
def _request_server(path, root, worker, aliases, choices, show_notices, initial_titles, *,
                    listener_fd=None, restart=None, local_review=None):
    state = workspace_dir(root)
    database = state / "sessions.sqlite"
    if isinstance(worker, ManagedWorker):
        mode = continuation.effective_mode(worker.failover, worker.continuation_mode, decisions=worker.decisions)
        registration = Registration(state, failover=worker.failover, continuation_mode=mode)
    else:
        registration = Registration(state)
    with socketserver.UnixStreamServer(path, Request, bind_and_activate=listener_fd is None) as relay, registration.active():
        if listener_fd is not None:
            relay.socket.close()
            relay.socket = socket.socket(fileno=listener_fd)
        registration.bind_frontend(path)
        if isinstance(worker, ManagedWorker) and worker.decisions:
            worker.persistent = ACPWorker(root, registration, idle_seconds=worker.idle_seconds)
            worker.persistent.local_review = local_review
            worker.persistent.follow_up = worker.follow_up
        elif isinstance(worker, ManagedWorker) and worker.idle_seconds:
            worker.persistent = PersistentWorker(root, registration, idle_seconds=worker.idle_seconds)
        relay.registration = registration
        relay.database = database
        relay.aliases = aliases
        relay.worker = worker
        relay.initial_titles = initial_titles
        relay.show_notices = show_notices
        paths = build_paths(root)

        def set_stopped(stopped):
            # UnixStreamServer handles one request at a time. Only this
            # frontend's idle worker can be present between turns.
            if isinstance(worker, ManagedWorker) and worker.persistent:
                worker.persistent.close()
            registration.stopped = stopped
            registration.publish()

        relay.commands = commands.Commands(paths, lambda prefix: workspace_chats(paths, prefix),
                                            choices=choices, set_stopped=set_stopped,
                                            model_ids=tuple(worker.model_ids) if isinstance(worker, ManagedWorker) else ())
        if isinstance(worker, ManagedWorker):
            relay.commands.refresh_usage = lambda: _refresh_usage(paths, worker.binary)
            if worker.model_ids:
                relay.commands.active_models = worker.active_models
        relay.opened = set()
        if listener_fd is not None:
            relay.snapshot = Path(path).with_name("routes.json")
            if restart:
                require_feature(load_state(paths), "relay")
                recovery.restore(relay.snapshot, relay.commands, relay.opened, database=database)
                if restart == "manual" and relay.commands.stopped:
                    relay.commands.stopped = False
                    recovery.save(relay.snapshot, relay.commands, relay.opened)
                registration.stopped = relay.commands.stopped
                registration.publish()
                relay.restarted = restart == "automatic"
            else:
                recovery.save(relay.snapshot, relay.commands, relay.opened)
        try:
            yield relay
        finally:
            if isinstance(worker, ManagedWorker) and worker.persistent:
                worker.persistent.close()
                worker.persistent = None


def _serve_child():
    config = json.loads(sys.stdin.buffer.readline())
    root = Path(config.pop("root"))
    worker = ManagedWorker(Path(config.pop("binary")), root, **config.pop("options"))
    fd = config.pop("review_fd", None)
    channel = socket.socket(fileno=fd) if fd is not None else None
    if channel is not None:
        channel.set_inheritable(False)
    with (channel or nullcontext()), _request_server(
            root=root, worker=worker, local_review=channel, **config) as relay:
        os.write(1, b"1")
        # EOF on the launcher's pipe ends the session after the frontend exits.
        while 0 not in select.select([0, relay], [], [])[0]:
            relay.handle_request()


@contextmanager
def _relay_process(root, worker, **config):
    if config.get("review_fd") is None:
        config.pop("review_fd", None)
    if not isinstance(worker, ManagedWorker):
        # In-process library callers can supply a custom Python callback.
        with _request_server(root=root, worker=worker, **config) as relay:
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            try:
                yield None
            finally:
                if thread.is_alive():
                    relay.shutdown()
                thread.join()
        return

    # The launcher owns both children. A dead relay closes only its own
    # backend workers. A replacement receives the listener, never active IPC.
    config.update(root=str(root), binary=str(worker.binary), options=dict(
        failover=worker.failover, idle_seconds=worker.idle_seconds, decisions=worker.decisions,
        task_timeout_seconds=worker.task_timeout_seconds, stream=worker.stream, follow_up=worker.follow_up,
        continuation_mode=worker.continuation_mode, catalog_account=worker.catalog_account,
        model_ids=worker.model_ids))
    command = [sys.executable, "-I", "-S", "-B", "-c",
               "import sys; sys.path.insert(0, sys.argv[1]); "
               "from agy_cli_manager.relay.server import _serve_child; _serve_child()",
               str(Path(__file__).resolve().parents[2])]
    fds = tuple(config[name] for name in ("listener_fd", "review_fd") if config.get(name) is not None)
    with start_worker(command, os.environ, stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=fds) as proc:
        try:
            try:
                proc.stdin.write(json.dumps(config).encode() + b"\n")
                proc.stdin.flush()
                if not select.select([proc.stdout], [], [], 10)[0] or proc.stdout.read(1) != b"1":
                    raise ValueError("Could not start the local relay.")
            except BrokenPipeError as exc:
                raise ValueError("Could not start the local relay.") from exc
            yield proc
        finally:
            with suppress(BrokenPipeError):
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def _relay_hosts(root, worker, **config):
    """Keep the private socket bound only for the life of this interactive launch."""
    if not config["show_notices"] or not isinstance(worker, ManagedWorker):
        with _relay_process(root, worker, **config) as proc:
            yield proc
        return

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(config["path"])
        listener.listen(5)
        restart_after = 0
        restart = None
        while True:
            try:
                with _relay_process(root, worker, **config, listener_fd=listener.fileno(),
                                    restart=restart) as proc:
                    yield proc
            except (OSError, ValueError, subprocess.SubprocessError):
                if restart is None:
                    raise
            else:
                if monotonic() >= restart_after:
                    restart = "automatic"
                    restart_after = monotonic() + 30
                    continue
            # No relay owns the listener. Only an explicit /relay restart
            # can advance this generator again while the frontend is open.
            yield listener
            restart = "manual"
            restart_after = monotonic() + 30


def _offline_request(listener, hosts):
    """Answer locally. Never transfer an offline message to a replacement."""
    active = listener
    try:
        client, _ = listener.accept()
        with client, client.makefile("rb") as reader:
            client.settimeout(2)
            line = reader.readline(MAX_REQUEST_BYTES + 1)
            if not line.endswith(b"\n"):
                return listener
            message = json.loads(line)
            reply = ("Relay is not running. This message stayed local. "
                     "Use /relay restart, then send a new prompt.")
            if (isinstance(message, list) and len(message) in (3, 4)
                    and message[1] == "/relay restart"
                    and (len(message) == 3 or message[3] in (None, "low", "high")
                         or (isinstance(message[3], dict) and set(message[3]) == {"model"}
                             and isinstance(message[3]["model"], str)
                             and commands.MODEL_ID.fullmatch(message[3]["model"])))
                    and all(isinstance(key, str) and str(UUID(key)) == key for key in (message[0], message[2]))):
                active = next(hosts)
                if active is listener:
                    reply = ("Could not restart the relay. Check agy-cli-manager relay doctor. "
                             "Try /relay restart again or exit with /quit. No work was started.")
                else:
                    reply = ("Relay restarted. No work was resumed. Review any pending request, "
                             "then send a new prompt.")
            client.sendall(json.dumps({"final": reply}).encode() + b"\n")
    except (OSError, ValueError, RecursionError):
        # A disconnected client cannot undo a successful restart.
        pass
    return active


def _run_frontend(cmd, hosts, *, first_setup=None, terminal=None):
    host = next(hosts)
    launch = terminal.launch(cmd) if terminal else subprocess.Popen(cmd, env={"PATH": "/usr/bin:/bin"})
    with launch as frontend:
        next_capture = 0
        try:
            # Reap an unexpectedly stopped relay without writing over the TUI.
            while host is not None:
                if first_setup and monotonic() >= next_capture:
                    next_capture = monotonic() + .5
                    if first_setup():
                        first_setup = None
                if terminal:
                    terminal.pump(frontend)
                    if frontend.poll() is not None:
                        terminal.drain()
                        return frontend.returncode
                    if isinstance(host, socket.socket):
                        if select.select([host], [], [], 0)[0]:
                            host = _offline_request(host, hosts)
                    elif host.poll() is not None:
                        host = next(hosts, None)
                    continue
                if isinstance(host, socket.socket):
                    if frontend.poll() is not None:
                        return frontend.returncode
                    if select.select([host], [], [], .5)[0]:
                        host = _offline_request(host, hosts)
                    continue
                try:
                    return frontend.wait(timeout=.5)
                except subprocess.TimeoutExpired:
                    if host.poll() is not None:
                        host = next(hosts, None)
            return frontend.wait()
        finally:
            if frontend.poll() is None:
                frontend.kill()
                frontend.wait()


def _interactive_chat(args):
    return (not (args and args[0] in ("acp", "models", "help", "version")) and
            not any(name in ("p", "print", "prompt", "input-format", "output-format", "h", "help", "version")
                    for name, _ in commands.launch_options(args)))


def run(binary, root, args, worker, *, keep_titles=False):
    choices = commands.launch_choices(args)
    if not binary or not Path(binary).is_file():
        raise ValueError("Cannot find the original agy binary.")
    if not sys.platform.startswith("linux") or not Path("/usr/bin/bwrap").is_file():
        raise ValueError("Relay mode requires Linux and /usr/bin/bwrap.")
    # Preserve exact replies for print mode and structured integrations.
    show_notices = _interactive_chat(args)
    paths = build_paths(root)
    snapshot = (_frontend_models(paths, Path(binary), args, show_notices)
                if isinstance(worker, ManagedWorker) else None)
    if snapshot:
        worker.catalog_account, models, default = snapshot
        if args == ["models"]:
            for model, label in models.items():
                print(f"{model}\t{label}")
            return 0
        worker.model_ids = tuple(models)
        # AGY applies launch flags to the picker. Pinning them again here
        # would silently ignore the user's next native /model selection.
        choices = {}
    state = workspace_dir(root)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, guard_frontend(tmp):
        profile = Path(tmp) / "frontend"
        profile.mkdir(mode=0o700)
        (profile / CONVERSATIONS).mkdir(parents=True, mode=0o700)
        database = state / "sessions.sqlite"
        aliases = {}
        selection = history_selection(args)
        if selection != "fresh" and args not in (["--help"], ["-h"], ["help"]):
            try:
                with coordination.admission(paths):
                    home, _ = active_profile(paths, for_history=True)
                    aliases = snapshot_history(database, home, profile, selection=selection)
            except AccountError:
                if selection is not None:
                    raise  # Never silently turn an explicit resume into a fresh chat.
            except (sqlite3.Error, OSError) as exc:
                raise ValueError("Could not prepare backend conversation history.") from exc
        if aliases:
            prepare_projects(profile)
        args = resolve_resume_args(args, selection, aliases)
        path = tmp + "/relay.sock"
        initial_titles = None
        if keep_titles:
            try:
                initial_titles = titles.prepare((profile / CONVERSATIONS).parent, database, aliases)
            except (OSError, sqlite3.Error) as exc:
                raise ValueError("Could not prepare workspace titles. Retry without --titles.") from exc
        from .local_terminal import interactive

        own_terminal = show_notices and isinstance(worker, ManagedWorker) and worker.decisions
        with interactive(own_terminal) as terminal, closing(_relay_hosts(
                root, worker, path=path, aliases=aliases, choices=choices,
                review_fd=terminal.sender.fileno() if terminal else None,
                show_notices=show_notices, initial_titles=initial_titles)) as hosts:
            if own_terminal and worker.follow_up == "immediate":
                if terminal is None or not terminal.enable_immediate():
                    raise ValueError("Immediate follow-ups require a foreground terminal. "
                                     "Use agy-cli-manager relay run --follow-up queue.")
                print("Immediate follow-ups · Type while AGY works to open the manager input box. "
                      "Enter sends directly to AGY. Resume manually after a switch.", file=sys.stderr, flush=True)
            args = commands.frontend_args(args, model_ids=worker.model_ids if snapshot else ())
            cmd = sandbox_command(binary, ("frontend.py", "translator.py", "isolation.py",
                                           "frontend_log.py", "picker.py", "titles.py"))
            if snapshot:
                _mount_models(cmd, Path(tmp), models, default)
            if show_notices:
                cmd.extend(["--setenv", "RELAY_INTERACTIVE", "1"])
                if isinstance(worker, ManagedWorker) and worker.stream == "full":
                    cmd.extend(["--setenv", "RELAY_FULL_STREAM", "1"])
            if keep_titles:
                cmd.extend(["--setenv", "RELAY_TITLES", "1"])
            directory = Path.cwd()
            cmd.extend(["--ro-bind", path, "/app/relay.sock", "--bind", str(profile), "/home/frontend",
                        "--ro-bind", str(profile / CONVERSATIONS), str(Path("/home/frontend") / CONVERSATIONS),
                        "--setenv", "HOME", "/home/frontend", "--setenv", "TERM", os.getenv("TERM", "xterm"),
                        *workspace_args(directory if snapshot else None), "--", "/usr/bin/python3", "-B",
                        "/app/frontend.py", *args])
            terminal_options = {"terminal": terminal} if terminal else {}
            if snapshot:
                # A fallback /work confirmation cannot identify the host folder.
                project_path = directory if can_mirror(directory) else None
                with frontend_preferences.track(root, (profile / CONVERSATIONS).parent,
                                                workspace=state, project=project_path,
                                                immediate=worker.follow_up == "immediate") as first_setup:
                    code = _run_frontend(cmd, hosts, first_setup=first_setup, **terminal_options)
            else:
                code = _run_frontend(cmd, hosts, **terminal_options)
            if show_notices and code not in (0, 130, -signal.SIGINT):
                print("\nThe AGY chat window closed unexpectedly.", RECOVERY, file=sys.stderr)
            return code


def main(args, *, root=None, failover=None, worker_idle_seconds=300, decisions=False, keep_titles=False,
         continuation_mode=None, task_timeout_seconds=None, stream=None, follow_up=None):
    # Reject unsupported options before reading any profile or resolving AGY.
    # Direct callers of run() also enter through the same argument check.
    commands.launch_choices(args)
    root = (root or default_root()).resolve()
    paths = build_paths(root)
    # Snapshot once per frontend. Existing sessions keep the consent they launched with.
    defaults = settings.get_settings(load_state(paths))
    if stream is None:
        stream = defaults.get("stream", settings.DEFAULT_STREAM)
    settings.validate_stream(stream)
    if follow_up is None:
        follow_up = defaults.get("follow_up", settings.DEFAULT_FOLLOW_UP)
    settings.validate_follow_up(follow_up)
    if not _interactive_chat(args):
        follow_up = settings.DEFAULT_FOLLOW_UP
    if follow_up == "immediate":
        decisions = True
        if continuation_mode not in (None, "off"):
            raise ValueError("Immediate follow-ups require manual resume. Use --continuation manual "
                             "or --follow-up queue.")
    if task_timeout_seconds is None:
        task_timeout_seconds = defaults.get("task_timeout_seconds", 0)
    settings.validate_task_timeout(task_timeout_seconds)
    if failover is None:
        failover = defaults["failover"]
    if continuation_mode is None and failover and not decisions:
        continuation_mode = defaults["continuation"]
    continuation.effective_mode(failover, continuation_mode, decisions=decisions)
    if not sys.platform.startswith("linux"):
        raise ValueError("Relay mode requires Linux and /usr/bin/bwrap.")
    if not 0 <= worker_idle_seconds <= 86400:
        raise ValueError("Worker idle timeout must be between 0 and 86400 seconds.")
    if args not in (["--help"], ["-h"], ["help"]):
        try:
            with coordination.admission(paths):
                active_profile(paths)
        except AccountError:
            pass  # Ordinary chat displays setup instructions and rechecks each turn.
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            print("agy relay: Cannot read manager state. Check agy-cli-manager status.", file=sys.stderr)
            return 2
    binary = Path(resolve_agy_binary()).resolve()
    previous_mask = os.umask(0o077)
    try:
        # Single print requests gain nothing from an idle worker.
        if any(name in ("p", "print", "prompt") for name, _ in commands.launch_options(args)):
            worker_idle_seconds = 0
        worker = ManagedWorker(binary, root, failover, worker_idle_seconds, decisions=decisions,
                               continuation_mode=continuation_mode, task_timeout_seconds=task_timeout_seconds,
                               stream=stream, follow_up=follow_up)
        return run(binary, root, args, worker, keep_titles=keep_titles)
    finally:
        os.umask(previous_mask)
