"""Opt-in automatic relay launch for interactive Bash, scoped to one manager root."""
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile

# Bash starts this file with isolated Python. Import the exact installation
# that created the function, never a package from the user's project folder.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agy_cli_manager import manager, monitor


_START = b"# >>> agy-cli-manager relay auto-start >>>"
_END = b"# <<< agy-cli-manager relay auto-start <<<"
_CONFLICT = re.compile(rb"^[ \t]*(?:alias[ \t]+agy=|function[ \t]+agy\b|agy[ \t]*\(\s*\))", re.M)


def _block(python, script, root):
    if any(not os.path.isabs(p) or not p.isprintable() for p in (python, script, root)):
        raise ValueError("Automatic startup needs absolute paths without control characters.")
    command = shlex.join([python, "-I", "-S", "-B", script, root])
    # No PATH change or exported function. Manager checks and backend
    # subprocesses still find the original AGY executable.
    return (b"\n" + _START + b"\n"
            b"if [[ $- == *i* ]]; then\n"
            b"    builtin unalias agy 2>/dev/null || :\n"
            b"    function agy {\n"
            b"        command " + os.fsencode(command) + b' "$@"\n'
            b"    }\n"
            b"fi\n" + _END + b"\n")


def _read(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return b"", None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_mode & 0o022):
        raise ValueError("Automatic startup needs a regular ~/.bashrc owned and writable only by you.")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("The Bash startup file changed. Try again.")
        return stream.read(), stat.S_IMODE(info.st_mode)


def _installed(contents, root):
    """Recognize only an intact block and never remove other shell edits."""
    if _START not in contents and _END not in contents:
        return None
    if contents.count(_START) == contents.count(_END) == 1:
        start = contents.index(_START) - 1
        end = contents.index(_END) + len(_END) + 1
        block = contents[start:end]
        try:
            line = block.partition(b"\n        command ")[2].partition(b"\n")[0]
            python, _, _, _, script, owner, _ = shlex.split(os.fsdecode(line))
            intact = block == _block(python, script, owner)
        except ValueError:
            intact = False
        if intact:
            if owner != root:
                raise ValueError(f"Bash already routes agy to another manager root ({owner}). "
                                 "Disable automatic startup there first.")
            return block
    raise ValueError("The agy-cli-manager block in ~/.bashrc has been edited. Review it before continuing.")


def _replace(path, original, mode, updated):
    # Write beside the original so a failed write cannot truncate the user's startup file.
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".agy-bashrc-")
    temp_path = Path(temp)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(updated)
            stream.flush()
            os.fchmod(stream.fileno(), mode if mode is not None else 0o600)
            os.fsync(stream.fileno())
        if _read(path) != (original, mode):
            raise ValueError("The Bash startup file changed. Review it and try again.")
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def configure(paths, action="status", *, preview=False):
    """Preview, install or remove one Bash function without touching native AGY."""
    if not sys.platform.startswith("linux"):
        raise ValueError("Automatic relay startup requires Linux and interactive Bash.")
    if action not in ("status", "enable", "disable"):
        raise ValueError("Choose status, enable or disable.")
    path = Path.home() / ".bashrc"
    root = str(paths.root.resolve())
    original, mode = _read(path)
    installed = _installed(original, root)
    expected = _block(sys.executable, str(Path(__file__).resolve()), root)
    enabled = installed is not None
    try:
        relay = manager._feature_flags(manager._read_state(paths) if paths.state_file.exists() else {})["relay"]
        owner = monitor.status(paths)["status"]
    except (OSError, ValueError, AttributeError, TypeError):
        # A damaged manager must not prevent the user from restoring their shell.
        if action != "disable":
            raise ValueError("Cannot read manager status. Check your manager root before starting AGY.") from None
        relay, owner = False, "unknown"
    updated = original
    if action == "enable":
        if not relay:
            raise ValueError("Relay is disabled. Enable it in the Relay menu or run agy-cli-manager features enable relay.")
        if _CONFLICT.search(original.replace(installed, b"") if installed else original):
            raise ValueError("An agy alias or function already exists in ~/.bashrc. Review it before enabling routing.")
        updated = original.replace(installed, expected) if installed else original + expected
    elif action == "disable" and installed:
        updated = original.replace(installed, b"")

    changed = updated != original and not preview
    if changed:
        _replace(path, original, mode, updated)
        enabled = action == "enable"
    current_install = enabled and (changed or installed == expected)
    return dict(enabled=enabled, relay_enabled=relay, monitor=owner, startup_file=str(path),
                manager_root=root, action=action, preview=preview, changed=changed,
                would_change=updated != original, current_install=current_install,
                ready=current_install and relay and owner in ("dashboard", "running"))


def launch(paths, argv):
    """Only admit a new chat while this root has a live dashboard or monitor."""
    status = configure(paths)
    if not status["enabled"] or not status["current_install"]:
        raise ValueError("Bash routing changed. Open a new terminal before using agy.")
    if not status["relay_enabled"]:
        raise ValueError("Relay is disabled. Open Relay > Enable relay in the manager.")
    if not status["ready"]:
        command = ["agy-cli-manager"]
        if paths.root != manager.default_root():
            command.extend(["--root", str(paths.root)])
        raise ValueError("Manager is not running. Start the dashboard or run "
                         + shlex.join(command + ["monitor", "start"]) + ", then try agy again.")
    from agy_cli_manager.relay import server
    return server.main(argv, root=paths.root)


if __name__ == "__main__":
    try:
        raise SystemExit(launch(manager.build_paths(Path(sys.argv[1])), sys.argv[2:]))
    except (OSError, ValueError, RuntimeError) as error:
        print(f"agy: {error}", file=sys.stderr)
        raise SystemExit(2)
    except KeyboardInterrupt:
        raise SystemExit(130)
