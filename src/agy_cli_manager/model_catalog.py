"""Discover and cache the model IDs advertised for a saved AGY profile."""
import hashlib
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import tempfile
import time


_ROW = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,127})\t([A-Za-z0-9][A-Za-z0-9 ._()+-]{0,127})")
_MAX_BYTES = 65536
_TIMEOUT = 10


def parse_catalog(stdout: str) -> dict[str, str]:
    """Accept only AGY's two-column rows, in the order advertised."""
    models = {}
    for line in stdout.split("\n"):
        match = _ROW.fullmatch(line.removesuffix("\r"))
        if match and "-" in match[1]:
            models.setdefault(match[1], match[2].rstrip())
            if len(models) == 128:
                break
    return models


def _version(home, binary):
    """Invalidate on credential or AGY replacement without reading either file."""
    try:
        files = (home / ".gemini/antigravity-cli/antigravity-oauth-token", binary)
        versions = [(s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                    for s in (path.stat() for path in files)]
    except OSError:
        return None
    return hashlib.sha256(repr(versions).encode()).hexdigest()


def _cached(path, version):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or not 0 <= time.time() - info.st_mtime < 900 or info.st_size > _MAX_BYTES):
                return {}
            saved, _, rows = stream.read(_MAX_BYTES).decode("ascii").partition("\n")
        return parse_catalog(rows) if saved == version else {}
    except (OSError, UnicodeError):
        return {}


def _save(path, version, models):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".models-")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(version + "\n")
            for model, label in models.items():
                stream.write(f"{model}\t{label}\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _discover(home, binary, env):
    """Read bounded stdout only. AGY can print private diagnostics on stderr."""
    deadline = time.monotonic() + _TIMEOUT
    data = bytearray()
    with subprocess.Popen([binary, "models"], cwd=home, env=dict(env, HOME=str(home)),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            while len(data) <= _MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                    break
                chunk = os.read(proc.stdout.fileno(), 8192)
                if not chunk:
                    if proc.wait(timeout=max(0, deadline - time.monotonic())) == 0:
                        return parse_catalog(data.decode("utf-8", errors="replace"))
                    break
                data.extend(chunk)
        finally:
            if proc.poll() is None:
                proc.kill()
    return {}


def get_catalog(paths, home: Path, binary: Path, env: dict, *, refresh=False) -> dict[str, str]:
    """Reuse a private, per-profile catalog for up to 15 minutes."""
    profile = hashlib.sha256(os.fsencode(home)).hexdigest()
    cache = paths.runtime_dir / f"models-{profile}.tsv"
    version = _version(home, binary)
    if not refresh and version and (models := _cached(cache, version)):
        return models
    try:
        models = _discover(home, binary, env)
    except (OSError, ValueError, subprocess.SubprocessError):
        models = {}
    if not models:
        raise ValueError("Could not load models for the active account. Try again.")
    if version and version == _version(home, binary):
        try:
            _save(cache, version, models)
        except OSError:
            pass  # Read-only or unavailable cache storage must not hide valid results.
    return models
