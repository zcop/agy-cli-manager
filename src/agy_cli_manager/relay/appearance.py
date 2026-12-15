"""Remember only the interactive gateway's completed setup and color choices."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
import stat
import tempfile


_COMPLETE = "enterpriseOnboardingComplete"
_COLORS = ("colorScheme", "lightColorScheme", "darkColorScheme")
_LIMIT = 128 * 1024


def _read(name, *, directory=None):
    # The frontend controls these files. Ignore links, pipes and broken writes.
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _LIMIT:
                return None
            data = json.loads(os.read(fd, _LIMIT + 1))
            return data if isinstance(data, dict) else None
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        return None


def _colors(settings):
    if settings is None:
        return None
    colors = {}
    for key in _COLORS:
        if key in settings:
            value = settings[key]
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,63}", value):
                return None
            colors[key] = value
    return colors  # AGY can omit the default scheme.


def _save(path, colors):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".appearance-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump({_COMPLETE: True, **colors}, stream)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def track(root, folder):
    """Seed a fresh private home and observe only preferences changed in this session."""
    path = root / "relay" / "appearance.json"
    saved = _read(path) or {}
    previous = _colors(saved) if saved.get(_COMPLETE) is True else None
    cache = folder / "cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    if previous is not None:
        (folder / "settings.json").write_text(json.dumps(previous))
        (cache / "onboarding.json").write_text(json.dumps({_COMPLETE: True}))

    # Pin both directories before the sandbox can rename or replace them.
    with ExitStack() as stack:
        def anchor(directory):
            fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            return fd

        profile_fd, cache_fd = anchor(folder), anchor(cache)

        def capture():
            nonlocal previous
            status = _read("onboarding.json", directory=cache_fd)
            if not status or status.get(_COMPLETE) is not True:
                return False
            current = _colors(_read("settings.json", directory=profile_fd))
            if current is None:
                return False
            # Closing an unchanged older session must not undo a newer choice.
            if current != previous:
                try:
                    _save(path, current)
                except OSError:
                    return True  # Keep chat usable and try again on exit.
                previous = current
            return True

        # A second terminal can open before the first one exits. Only poll
        # until the initial choice is saved. Check later /theme edits at exit.
        yield capture if previous is None else None
        capture()
