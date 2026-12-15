"""Commands visible at the relay boundary. State lives for one frontend launch."""
from collections.abc import Callable
from dataclasses import dataclass, field
import re
from uuid import uuid4

from agy_cli_manager import manager
from . import graceful, rules
from .history import Chat
from .sessions import TurnBlocked

HELP = """Relay commands
/relay cancel — interrupt an unanswered picker in this conversation
/relay stop — stop this frontend's backend and discard further prompts locally
/relay restart — start a fresh worker on the next prompt, keeping the chat
/relay usage — cached quota for the active account
/relay switch [status|cancel] — request or manage a graceful account switch
/relay new or /relay clear — start a new backend chat on your next prompt
/relay resume [ID] — list workspace chats or select a backend chat
/relay compact — summarize the current backend conversation
/relay current — show the backend chat and cancel a failed selection
/relay model [ID|default] — inspect or override the backend model
/relay effort [LEVEL|default] — inspect or override backend reasoning effort
Backend chat changes leave the frontend transcript on screen."""
GUIDANCE = {
    "rename": "The relay cannot rename backend chats. A frontend title change may only affect this local view.",
    "login": "Run agy-cli-manager login NAME in a terminal, then agy-cli-manager switch NAME.",
    "logout": "The relay does not sign accounts out. Manage saved accounts in agy-cli-manager.",
    "mcp": "MCP servers run in backend AGY. The relay cannot open the backend MCP panel.",
    "skills": "Backend skills are managed in AGY. The relay does not expand skill commands.",
    "config": "Native /config changes the disposable frontend. Configure backend settings in the saved account home.",
    "mode": "The relay cannot change backend execution mode. Use native AGY directly for plan mode.",
    "permissions": "Backend tool permissions come from the active saved profile. Change them in that profile.",
    "hooks": "Backend hooks belong to the saved account home.",
    "agents": "The frontend agent list does not describe the backend account.",
    "plugin": "Manage backend plugins in the saved account home.",
}
NAMES = set(GUIDANCE) | {"help", "usage", "clear", "new", "resume", "compact", "model", "effort"}
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
# These frontend options cannot constrain the host worker. Session settings
# and an agent definition can themselves contain permission overrides.
UNSUPPORTED_OVERRIDES = {
    "mode", "execution-mode", "permission-mode", "approval-mode", "plan", "sandbox",
    "dangerously-skip-permissions", "auto-approve", "yolo", "settings", "agent",
}


def parse_command(prompt):
    if not prompt.lstrip().startswith("/"):
        return None
    parts = prompt.split()
    name = parts[0][1:]
    if name == "relay":
        return (parts[1] if len(parts) > 1 else "help", parts[2:])
    if name in NAMES:
        return name, parts[1:]
    return None


def frontend_args(args):
    """Have AGY forward recognized print commands instead of rejecting them locally."""
    if "--disable-slash-commands" in args:
        return args
    for i, arg in enumerate(args):
        if arg == "--":
            break
        flag, sep, value = arg.partition("=")
        if flag in ("-p", "--print", "--prompt", "--input-format"):
            if not sep:
                value = args[i + 1] if i + 1 < len(args) else ""
            route = value == "stream-json" if flag == "--input-format" else parse_command(value)
            if route:
                return ["--disable-slash-commands", *args]
            if flag != "--input-format":
                break
    return args


def cached_usage(state):
    meta = state["accounts"].get(state.get("active"))
    if not meta:
        return "No account selected. Run agy-cli-manager switch NAME."
    lines = ["Cached usage for the active account"]
    for pool, limits in (meta.get("quota_pools") or {}).items():
        for limit in limits:
            value = limit.get("remaining_percent")
            if isinstance(value, (int, float)):
                reset = limit.get("reset_at") or "unknown"
                lines.append(f"{pool} · {limit.get('label', '')} · {value:g}% remaining · reset {reset}")
    if len(lines) == 1:
        for name, window in manager._usage_windows_for_family(meta, "gemini").items():
            value = window.get("value")
            if window.get("status") == "known" and isinstance(value, (int, float)):
                lines.append(f"Gemini {name} · {value:g}% remaining · reset {window.get('reset_at') or 'unknown'}")
    if len(lines) == 1:
        lines.append("No cached quota available.")
    if policy := rules.decision(state, rules.get_rule(state)).policy:
        lines.append("Switch policy: " + rules.policy_summary(policy))
    lines.append("Last check " + str(meta.get("quota_pools_refreshed_at") or meta.get("last_live_check_at") or "unknown"))
    lines.append("Run agy-cli-manager refresh-usage for a live check.")
    return "\n".join(lines)


def _quota_notice(readings, policy):
    windows = {"weekly": " weekly", "5h": " five-hour"}
    lines = []
    if policy and len(policy["pools"]) > 1:
        lines.append(f"{policy['match'].upper()} rule matched ({policy['threshold_percent']:g}% threshold).")
    for name, low in list(readings.items())[:3]:
        label = rules.pool_label(name) + windows.get(low["window"], "")
        lines.append(f"{label} quota remaining: {low['remaining_percent']:g}%.")
    if len(readings) > 3:
        lines.append(f"{len(readings) - 3} more pools are low.")
    return " ".join(lines)


@dataclass
class Commands:
    paths: manager.ManagerPaths
    catalog: Callable[[str | None], list[Chat]]
    routes: dict = field(default_factory=dict)
    redirected: set = field(default_factory=set, init=False)
    choices: dict = field(default_factory=dict)
    handled: set = field(default_factory=set)
    blocked: set = field(default_factory=set)
    selected: dict = field(default_factory=dict)
    observed: dict = field(default_factory=dict)
    set_stopped: Callable[[bool], None] | None = None
    stopped: bool = False
    warned: tuple | None = None

    def switch_notice(self, message):
        """Show one local warning per frontend while the same condition holds."""
        state = manager.load_state(self.paths)
        rule = rules.get_rule(state)
        decision = rules.decision(state, rule)
        readings = decision.low_readings
        if not readings:
            self.warned = None
            return message
        policy = decision.policy
        key = (state.get("active"), rule, policy, tuple(readings), message)
        if key == self.warned:
            return None
        self.warned = key
        if message:
            return message
        return (_quota_notice(readings, policy) + " "
                "Use /relay switch when ready or /relay usage for details.")

    def observe(self, sid, effort):
        # A fresh frontend defaults to low, even for a backend with custom
        # settings. Only override it after an observed change or a high request.
        if effort is None:
            self.observed.pop(sid, None)
        elif effort == "high" or sid in self.observed:
            self.observed[sid] = effort

    def effective_choices(self, sid):
        if self.choices or sid not in self.observed:
            return self.choices.copy()
        return {"effort": self.observed[sid]}

    def handle(self, sid, prompt, request, *, aliases=None, opened=None):
        command = parse_command(prompt)
        if request in self.handled:
            raise TurnBlocked("This relay request was already received.")
        # Native /resume is local. A request under another conversation ID
        # is the first evidence that the user left a mapped transcript.
        for previous in tuple(self.routes):
            if previous != sid and aliases and previous in aliases and previous not in self.blocked:
                del self.routes[previous]
                self.selected.pop(previous, None)
        if command is None or command == ("compact", []):
            if self.stopped:
                self.handled.add(request)
                return "Backend stopped. Your message stayed local. Use /relay restart, then send a new prompt."
            return None
        name, args = command
        state = manager.load_state(self.paths)
        manager.require_feature(state, "relay")
        self.handled.add(request)
        if name == "cancel" and not args:
            return "No pending relay picker. Use agy-cli-manager relay workers to check busy turns."
        if name in ("stop", "restart") and not args:
            # Fail closed if the owner cannot confirm worker retirement.
            self.stopped = True
            if self.set_stopped:
                self.set_stopped(name == "stop")
            self.stopped = name == "stop"
            if self.stopped:
                return "Backend stopped for this frontend. Use /relay restart to continue."
            return "The next prompt starts a fresh worker. Chat selection and pending turns are unchanged."
        if name in GUIDANCE:
            return GUIDANCE[name]
        if name == "help":
            return HELP
        if name == "usage" and not args:
            return cached_usage(state)
        if name == "switch":
            if args == ["status"]:
                message = graceful.status(state)["message"]
                decision = rules.decision(state, rules.get_rule(state))
                if policy := decision.policy:
                    message += "\nSwitch policy: " + rules.policy_summary(policy)
                    readings = decision.low_readings
                    if readings:
                        message += "\n" + _quota_notice(readings, policy)
                    elif policy["enabled"]:
                        message += "\nNo matching fresh quota reading."
                return message
            if args in ([], ["cancel"]):
                return graceful.request(self.paths, cancel=bool(args))["message"]
            return "Use /relay switch, /relay switch status or /relay switch cancel."
        if name in ("clear", "new") and not args:
            self.blocked.discard(sid)
            self.selected.pop(sid, None)
            self.redirected.add(sid)
            self.routes[sid] = (str(uuid4()), False)
            return "The next prompt starts a fresh backend chat. Earlier history is preserved."
        if name == "current" and not args:
            self.blocked.discard(sid)
            front, resumed = self.route(sid, aliases or {}, opened or set())
            if not resumed:
                return "No backend chat selected. Your next prompt starts a fresh chat."
            match = next((item for item in self.catalog(None) if item.front == front), None)
            if not match:
                self.blocked.add(sid)
                return "Current conversation unavailable. Select /relay resume ID or /relay new."
            return f"Current backend chat {match.back}."
        if name == "resume":
            if not args:
                chats = self.catalog(None)
                return "\n".join(["Recent workspace conversation IDs (selection unchanged)", *(c.back for c in chats[:10]),
                                  "Use /relay resume ID or launch agy --conversation ID to load the transcript."])
            self.blocked.add(sid)
            if len(args) != 1:
                return "Expected one conversation ID. Routing paused until /relay resume ID, /relay current or /relay new."
            prefix = args[0].lower()
            if not re.fullmatch("[a-f0-9-]{1,36}", prefix):
                return "Expected a conversation ID or unique prefix. Routing paused. Use /relay current to cancel."
            matches = self.catalog(prefix)
            if len(matches) != 1:
                return "Missing or ambiguous conversation ID. Routing paused. Use /relay resume to list IDs or /relay current to cancel."
            chat = matches[0]
            self.selected[sid] = chat.back
            self.blocked.discard(sid)
            self.redirected.add(sid)
            self.routes[sid] = (chat.front, True)
            return f"Next prompt resumes backend chat {chat.back}. The current display is unchanged."
        if name in ("model", "effort") and len(args) <= 1:
            if args:
                value = args[0]
                if value == "default":
                    self.choices.pop(name, None)
                elif name == "model" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
                    self.choices[name] = value
                elif name == "effort" and value in EFFORTS:
                    self.choices[name] = value
                else:
                    return "Expected a model ID." if name == "model" else "Allowed effort levels include " + ", ".join(EFFORTS)
            value = self.effective_choices(sid).get(name, "default")
            return f"Backend {name} for this frontend session is {value}."
        return "Unsupported relay command or arguments. Use /relay help."

    def route(self, sid, aliases, opened):
        if sid in self.blocked:
            raise TurnBlocked("Routing paused. Use /relay resume ID, /relay current or /relay new. Your message stayed local.")
        front, resumed = self.routes.get(sid, (aliases.get(sid, sid), sid in aliases))
        return front, resumed or front in opened


def launch_options(args):
    """Read AGY flags, skipping literal values even when they look like flags."""
    it = iter(args)
    for arg in it:
        if arg == "--":
            break
        if not arg.startswith("-"):
            continue
        flag, sep, value = arg.partition("=")
        # AGY accepts Go-style single-dash long flags as well as --name.
        name = flag.lstrip("-").replace("_", "-")
        if not sep and name in ("p", "print", "prompt", "i", "prompt-interactive", "log-file", "project",
                                "add-dir", "json-schema", "input-format", "output-format", "print-timeout",
                                "conversation", "resume", "r", "model", "effort"):
            value = next(it, "")
        yield name, value


def launch_choices(args):
    """Reject unsupported overrides and read selections."""
    choices = {}
    for name, value in launch_options(args):
        if name in UNSUPPORTED_OVERRIDES:
            raise ValueError(
                f"Relay cannot apply --{name} to backend AGY. The active saved profile controls "
                "tool permissions. Remove the option or use native AGY directly.")
        if name == "model" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
            choices["model"] = value
        elif name == "effort" and value in EFFORTS:
            choices["effort"] = value
    return choices
