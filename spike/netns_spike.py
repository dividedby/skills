"""Throwaway spike for #827: prove the Linux loopback-only session.

A holder process unshares a user and network namespace (uid mapped to itself,
not root) and brings `lo` up with an ioctl. Two separate `run` processes join
it with setns and share one loopback: a server in one, a client in the other.
TEST-NET connects must fail fast. Prints one JSON line per check; exits 1 on any
failure. Not product code: this branch is closed unmerged.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time

CLONE_NEWUSER = 0x10000000
CLONE_NEWNET = 0x40000000
SIOCGIFFLAGS = 0x8913
SIOCSIFFLAGS = 0x8914
IFF_UP = 0x1

libc = ctypes.CDLL(None, use_errno=True)
results: list[dict[str, object]] = []


def check(name: str, ok: bool, detail: object = None) -> None:
    results.append({"check": name, "ok": ok, "detail": detail})
    print(json.dumps(results[-1]), flush=True)


def _err(call: str) -> OSError:
    e = ctypes.get_errno()
    return OSError(e, f"{call}: {os.strerror(e)}")


def lo_up() -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        req = struct.pack("16sH14x", b"lo", 0)
        flags = struct.unpack("16sH14x", fcntl.ioctl(s, SIOCGIFFLAGS, req))[1]
        fcntl.ioctl(s, SIOCSIFFLAGS, struct.pack("16sH14x", b"lo", flags | IFF_UP))
    finally:
        s.close()


def holder(ready_w: int) -> None:
    uid, gid = os.getuid(), os.getgid()
    if libc.unshare(CLONE_NEWUSER | CLONE_NEWNET) != 0:
        os.write(ready_w, json.dumps({"error": str(_err("unshare"))}).encode())
        os._exit(1)
    with open("/proc/self/setgroups", "w") as f:
        f.write("deny")
    with open("/proc/self/uid_map", "w") as f:
        f.write(f"{uid} {uid} 1")
    with open("/proc/self/gid_map", "w") as f:
        f.write(f"{gid} {gid} 1")
    try:
        lo_up()
    except OSError as e:
        os.write(ready_w, json.dumps({"error": f"lo up: {e}"}).encode())
        os._exit(1)
    os.write(ready_w, b'{"ok": true}')
    os.close(ready_w)
    signal.pause()


def join(pid: int) -> None:
    for ns in ("user", "net"):
        fd = os.open(f"/proc/{pid}/ns/{ns}", os.O_RDONLY)
        try:
            if libc.setns(fd, 0) != 0:
                raise _err(f"setns {ns}")
        finally:
            os.close(fd)


def run_mode(pid: int, cmd: list[str]) -> None:
    join(pid)
    os.execvp(cmd[0], cmd)


def connect_result(
    family: int, kind: int, addr: tuple[object, ...]
) -> tuple[str, float]:
    s = socket.socket(family, kind)
    s.settimeout(1.0)
    t0 = time.monotonic()
    try:
        s.connect(addr)
        if kind == socket.SOCK_DGRAM:
            s.send(b"x")
        return "connected", time.monotonic() - t0
    except OSError as e:
        return errno.errorcode.get(e.errno or 0, str(e)), time.monotonic() - t0
    finally:
        s.close()


def probe_mode(pid: int) -> None:
    join(pid)
    out = {
        "uid": os.getuid(),
        "udp4": connect_result(socket.AF_INET, socket.SOCK_DGRAM, ("192.0.2.1", 9)),
        "tcp4": connect_result(socket.AF_INET, socket.SOCK_STREAM, ("192.0.2.1", 9)),
        "udp6": connect_result(socket.AF_INET6, socket.SOCK_DGRAM, ("2001:db8::1", 9)),
        "tcp6": connect_result(socket.AF_INET6, socket.SOCK_STREAM, ("2001:db8::1", 9)),
        "ifaces": sorted(n for _, n in socket.if_nameindex()),
    }
    print(json.dumps(out))


def main() -> int:
    if len(sys.argv) > 2 and sys.argv[1] == "run":
        run_mode(int(sys.argv[2]), sys.argv[3:])
    if len(sys.argv) > 2 and sys.argv[1] == "probe":
        probe_mode(int(sys.argv[2]))
        return 0

    check("kernel", True, os.uname().release)
    try:
        with open("/proc/sys/kernel/apparmor_restrict_unprivileged_userns") as f:
            check("apparmor_restrict_unprivileged_userns", True, f.read().strip())
    except OSError as e:
        check("apparmor_restrict_unprivileged_userns", True, f"unreadable: {e}")

    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        holder(w)
        os._exit(0)
    os.close(w)
    msg = os.read(r, 4096).decode()
    os.close(r)
    state = json.loads(msg or '{"error": "holder died"}')
    check("holder unshare+uid map+lo up", "error" not in state, state)
    if "error" in state:
        os.kill(pid, signal.SIGKILL)
        return 1

    me = sys.executable
    script = os.path.abspath(__file__)
    probe = subprocess.run(  # noqa: PLW1510
        [me, script, "probe", str(pid)], capture_output=True, text=True, timeout=30
    )
    check("probe exit", probe.returncode == 0, probe.stderr.strip()[-500:])
    if probe.returncode == 0:
        p = json.loads(probe.stdout)
        check(
            "uid mapped to self, not root",
            p["uid"] == os.getuid() and p["uid"] != 0 or os.getuid() == 0,
            p["uid"],
        )
        for k in ("udp4", "tcp4", "udp6", "tcp6"):
            res, secs = p[k]
            check(
                f"{k} TEST-NET refused within 1s",
                res != "connected" and secs < 1.0,
                p[k],
            )
        check("only lo visible", p["ifaces"] == ["lo"], p["ifaces"])

    # Server and client in two separate `run` joins share one loopback.
    port = 18765
    server = subprocess.Popen(
        [
            me,
            script,
            "run",
            str(pid),
            me,
            "-m",
            "http.server",
            str(port),
            "--bind",
            "127.0.0.1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    fetch_code = (
        "import urllib.request,time\n"
        "for _ in range(50):\n"
        "    try:\n"
        f"        print(urllib.request.urlopen('http://127.0.0.1:{port}/', timeout=2).status); break\n"
        "    except OSError: time.sleep(0.1)\n"
        "else: raise SystemExit(1)\n"
    )
    client = subprocess.run(  # noqa: PLW1510
        [me, script, "run", str(pid), me, "-c", fetch_code],
        capture_output=True,
        text=True,
        timeout=30,
    )
    check(
        "loopback fetch across two run calls",
        client.returncode == 0 and client.stdout.strip() == "200",
        (client.stdout.strip(), client.stderr.strip()[-300:]),
    )
    host = subprocess.run(  # noqa: PLW1510
        [
            me,
            "-c",
            f"import urllib.request;urllib.request.urlopen('http://127.0.0.1:{port}/', timeout=2)",
        ],
        capture_output=True,
        text=True,
    )
    check(
        "host loopback cannot see session server",
        host.returncode != 0,
        host.stderr.strip()[-200:],
    )
    # A grandchild inherits the namespace: curl from a shell spawned by `run`.
    gc = subprocess.run(  # noqa: PLW1510
        [
            me,
            script,
            "run",
            str(pid),
            "sh",
            "-c",
            "sh -c 'curl -sS -m 3 http://192.0.2.1:9/ ; echo rc=$?'",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    check(
        "grandchild curl to TEST-NET fails",
        "rc=0" not in gc.stdout,
        (gc.stdout.strip(), gc.stderr.strip()[-200:]),
    )
    server.terminate()
    server.wait(timeout=10)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    failed = [r for r in results if not r["ok"]]
    print(
        json.dumps(
            {
                "summary": "PASS" if not failed else "FAIL",
                "failed": [r["check"] for r in failed],
            }
        )
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
