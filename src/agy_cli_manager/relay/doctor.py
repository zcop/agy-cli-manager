"""Local prerequisite checks. Never create a manager layout or launch programs."""
import os
import shutil
import sys
from pathlib import Path

from agy_cli_manager.manager import resolve_agy_binary


def _writable_directory(path):
    # For a fresh installation, check the nearest existing parent.
    while not path.exists() and path.parent != path:
        path = path.parent
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


def inspect_relay(root):
    try:
        binary = shutil.which(resolve_agy_binary())
    except ValueError:
        binary = None
    root = Path(root).absolute()
    checks = {
        "Linux": sys.platform.startswith("linux"),
        "Bubblewrap (/usr/bin/bwrap)": bool(shutil.which("/usr/bin/bwrap")),
        "Python (/usr/bin/python3)": bool(shutil.which("/usr/bin/python3")),
        "agy executable": bool(binary),
        "Temporary directory (/tmp)": Path("/tmp").is_dir() and _writable_directory(Path("/tmp")),
        "Manager storage or parent": _writable_directory(root),
        "Relay storage or parent": _writable_directory(root / "relay"),
    }
    return {
        "checks": checks,
        "static_checks_passed": all(checks.values()),
        "isolation_verified": False,
        "manager_root": str(root),
        "agy_binary": binary,
    }
