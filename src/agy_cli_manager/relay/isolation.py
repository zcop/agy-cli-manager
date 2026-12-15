"""Run the relay frontend in a Linux network and filesystem namespace."""
import errno
import os
import socket
import sys
from pathlib import Path


def sandbox_command(agy, scripts):
    here = Path(__file__).resolve().parent
    cmd = [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--unshare-net", "--disable-userns",
        "--die-with-parent", "--clearenv",
        "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp",
        "--setenv", "PARENT_NET", os.readlink("/proc/self/ns/net"),
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "lib",
        "--symlink", "usr/lib64", "lib64", "--symlink", "usr/bin", "bin",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--ro-bind", str(Path(agy).resolve()), "/app/agy",
    ]
    for name in scripts:
        cmd.extend(["--ro-bind", str(here / name), "/app/" + name])
    return cmd


def can_mirror(project: Path) -> bool:
    # Keep clear of existing mounts, symlinks, the private home and their
    # parents. In particular, /usr is a read-only view of the host.
    reserved = ("/app", "/bin", "/dev", "/etc", "/lib", "/lib64", "/proc", "/usr", "/home/frontend")
    name = str(project)
    return (project.anchor == "/" and ".." not in project.parts and name.isprintable()
            and name not in ("/", "/home", "/tmp")
            and not any(project.is_relative_to(path) for path in reserved))


def workspace_args(project: Path | None) -> list[str]:
    """Mirror the backend directory name inside Bubblewrap, never its contents."""
    if project is None:
        return ["--dir", "/work", "--chdir", "/work"]
    name = str(project)
    if not can_mirror(project):
        display = name if name.isprintable() else repr(name)
        return ["--setenv", "RELAY_BACKEND_DIR", display, "--dir", "/work", "--chdir", "/work"]
    return ["--dir", name, "--chdir", name]


def verify_offline(*, report=True):
    parent = os.environ.get("PARENT_NET")
    if not parent or parent == os.readlink("/proc/self/ns/net"):
        raise RuntimeError("Missing private network namespace")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("Unexpected network interface")
    # UDP connect only checks routing. No packets or prompts are sent.
    for family, address in [(socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")]:
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.connect((address, 443))
        except OSError as exc:
            if exc.errno in {errno.ENETUNREACH, errno.EAFNOSUPPORT}:
                continue
            raise
        raise RuntimeError("Unexpected external network route")
    if report:
        print("PASS: separate loopback-only namespace, no external IPv4 or IPv6 route", flush=True, file=sys.stderr)
