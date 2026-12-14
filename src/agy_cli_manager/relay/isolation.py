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


def verify_offline():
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
    print("PASS: separate loopback-only namespace, no external IPv4 or IPv6 route", flush=True, file=sys.stderr)
