"""Run measured commands with loopback-only network, so no toolchain config can
turn the network back on.

Standard library only. A session holds the isolation the other commands share, so
the app server, the pre-flight probe and every Lighthouse run see one loopback:

  isolate.py start DIR            begin a session; prints {"isolation", "reason"}
  isolate.py probe DIR            self-test inside the session; prints the same
  isolate.py run DIR -- COMMAND   run COMMAND in the session, exit code passed on
  isolate.py stop DIR             end the session (safe to repeat)

`isolation` is `sandbox-exec` (macOS), `netns` (Linux) or `unavailable`, with the
reason. `start` and `probe` exit 1 when it is unavailable, so a caller never
measures without isolation by accident.

- macOS: `run` wraps the command in `sandbox-exec` with PROFILE: every network
  call is denied except loopback and unix sockets, DNS included.
- Linux: `start` forks a holder that unshares a user and a network namespace (the
  caller's uid mapped to itself, not root) and brings `lo` up; `run` joins the
  holder's namespaces with `setns`, so two `run` calls share one loopback and a
  grandchild inherits it. This needs no `ip`, `bwrap` or `firejail`; it needs a
  kernel that lets an unprivileged user create a user namespace.

`probe` sends no packets: a UDP `connect()` to the TEST-NET addresses 192.0.2.1
and 2001:db8::1 must fail, and a TCP connect to a loopback listener must work.

`run` prints `isolate: <command>: exit <n> under loopback-only network` to stderr
when the command exits non-zero, and passes the exit code through (128 plus the
signal for a command a signal ended). A signal sent to `run` goes to the command's
whole process group, so `kill` of a background server stops the server; no
message is printed for a command stopped that way.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import os
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

NETNS = "netns"
SANDBOX = "sandbox-exec"
UNAVAILABLE = "unavailable"
# `run` could not start the command at all (no session, no isolation).
EXIT_NO_SESSION = 125
USAGE = (
    "usage: isolate.py start DIR | probe DIR | stop DIR | run DIR -- COMMAND [ARG...]"
)

# Tested on macOS 27. The trap: `(allow network* (local ip "localhost:*"))` lets
# outbound TCP to any address through, so each direction is its own rule.
PROFILE = """\
(version 1)(allow default)(deny network*)
(allow network-bind (local ip "localhost:*"))
(allow network-inbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))
(allow network* (local unix-socket))
(allow network-outbound (remote unix-socket))
(deny network-outbound (literal "/private/var/run/mDNSResponder"))
"""

TEST_NET4 = "192.0.2.1"
TEST_NET6 = "2001:db8::1"

CLONE_NEWUSER = 0x10000000
CLONE_NEWNET = 0x40000000
SIOCGIFFLAGS = 0x8913
SIOCSIFFLAGS = 0x8914
IFF_UP = 0x1
# A holder nobody stopped ends itself after this long.
HOLDER_LIFETIME = 6 * 3600


# --------------------------------------------------------------------- state


def _state_file(session: str) -> Path:
    return Path(session) / "session.json"


def _read_state(session: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_state_file(session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_state(session: str, state: dict[str, Any]) -> None:
    Path(session).mkdir(parents=True, exist_ok=True)
    _state_file(session).write_text(json.dumps(state), encoding="utf-8")


def _verdict(mode: str, reason: str | None) -> dict[str, Any]:
    return {"isolation": mode, "reason": reason}


# --------------------------------------------------------------------- Linux

_libc: ctypes.CDLL | None = None


def _libc_calls() -> ctypes.CDLL:
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    return _libc


def _errno_error(call: str) -> OSError:
    code = ctypes.get_errno()
    return OSError(code, f"{call}: {os.strerror(code)}")


def _sysctl(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _userns_hint() -> str:
    """Which kernel setting most likely stops an unprivileged user namespace."""
    hints = []
    if _sysctl("/proc/sys/kernel/apparmor_restrict_unprivileged_userns") == "1":
        hints.append(
            "kernel.apparmor_restrict_unprivileged_userns=1: run "
            "`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`"
        )
    if _sysctl("/proc/sys/kernel/unprivileged_userns_clone") == "0":
        hints.append(
            "kernel.unprivileged_userns_clone=0: run "
            "`sudo sysctl -w kernel.unprivileged_userns_clone=1`"
        )
    if _sysctl("/proc/sys/user/max_user_namespaces") == "0":
        hints.append(
            "user.max_user_namespaces=0: raise it with "
            "`sudo sysctl -w user.max_user_namespaces=15000`"
        )
    return "; ".join(hints)


def _lo_up() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        request = struct.pack("16sH14x", b"lo", 0)
        flags = struct.unpack("16sH14x", fcntl.ioctl(sock, SIOCGIFFLAGS, request))[1]
        fcntl.ioctl(sock, SIOCSIFFLAGS, struct.pack("16sH14x", b"lo", flags | IFF_UP))
    finally:
        sock.close()


def _write_proc(path: str, text: str) -> None:
    with open(path, "w", encoding="ascii") as handle:
        handle.write(text)


def _holder(ready: int) -> None:
    """The session's long-lived process: it owns the namespaces and sleeps."""
    try:
        uid, gid = os.getuid(), os.getgid()
        if _libc_calls().unshare(CLONE_NEWUSER | CLONE_NEWNET) != 0:
            raise _errno_error("unshare")
        _write_proc("/proc/self/setgroups", "deny")
        _write_proc("/proc/self/uid_map", f"{uid} {uid} 1")
        _write_proc("/proc/self/gid_map", f"{gid} {gid} 1")
        _lo_up()
    except (OSError, ValueError) as err:  # the parent prints the reason
        os.write(ready, json.dumps({"error": str(err)}).encode())
        os._exit(1)
    os.write(ready, b'{"ok": true}')
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    # A copy of the caller's pipes would keep them open for as long as we live.
    os.closerange(3, min(os.sysconf("SC_OPEN_MAX"), 65536))
    signal.alarm(HOLDER_LIFETIME)
    while True:
        signal.pause()


def _start_netns(session: str) -> dict[str, Any]:
    if sys.platform != "linux":
        return _verdict(UNAVAILABLE, f"no network namespaces on {sys.platform}")
    state = _read_state(session)
    if state and state.get("mode") == NETNS and _holder_alive(state.get("pid")):
        return _verdict(NETNS, None)
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        try:
            _holder(write_fd)
        finally:
            os._exit(0)
    os.close(write_fd)
    with os.fdopen(read_fd, "rb") as pipe:
        message = pipe.read().decode(errors="replace")
    try:
        ready = json.loads(message) if message else {}
    except ValueError:
        ready = {}
    if not ready.get("ok"):
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        why = ready.get("error") or "the namespace holder exited without a message"
        hint = _userns_hint()
        reason = f"cannot create a user and network namespace ({why})"
        return _verdict(UNAVAILABLE, f"{reason}; {hint}" if hint else reason)
    _write_state(session, {"mode": NETNS, "pid": pid})
    return _verdict(NETNS, None)


def _holder_alive(pid: Any) -> bool:
    if not isinstance(pid, int):
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"isolate.py" in cmdline


def _join(pid: int) -> None:
    for kind in ("user", "net"):
        fd = os.open(f"/proc/{pid}/ns/{kind}", os.O_RDONLY)
        try:
            if _libc_calls().setns(fd, 0) != 0:
                raise _errno_error(f"setns {kind}")
        finally:
            os.close(fd)


# --------------------------------------------------------------------- commands


def start(session: str) -> dict[str, Any]:
    """Begin a session; the verdict says which isolation, or why none."""
    Path(session).mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        if shutil.which("sandbox-exec"):
            verdict = _verdict(SANDBOX, None)
            _write_state(session, {"mode": SANDBOX})
            return verdict
        verdict = _verdict(UNAVAILABLE, "sandbox-exec is not on PATH")
    else:
        verdict = _start_netns(session)
    if verdict["isolation"] == UNAVAILABLE:
        _write_state(session, {"mode": UNAVAILABLE, "reason": verdict["reason"]})
    return verdict


def stop(session: str) -> None:
    state = _read_state(session)
    if state and state.get("mode") == NETNS and _holder_alive(state.get("pid")):
        pid = state["pid"]
        try:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
    try:
        _state_file(session).unlink()
    except OSError:
        pass


def _no_session(state: dict[str, Any] | None) -> str | None:
    """Why `run` cannot start a command in this session, or None."""
    if state is None:
        return "no session was started here (run isolate.py start first)"
    mode = state.get("mode")
    if mode == UNAVAILABLE:
        return f"isolation is unavailable: {state.get('reason')}"
    if mode == NETNS and not _holder_alive(state.get("pid")):
        return "the session's namespace holder is not running"
    if mode not in (SANDBOX, NETNS):
        return "the session file is not readable"
    return None


def run(session: str, command: list[str]) -> int:
    """Run a command in the session and return its exit code."""
    state = _read_state(session)
    shown = shlex.join(command)
    problem = _no_session(state)
    if problem or state is None:
        print(f"isolate: {shown}: {problem}", file=sys.stderr)
        return EXIT_NO_SESSION
    if shutil.which(command[0]) is None:
        # Resolved here, so the code is 127 on both platforms (sandbox-exec would
        # answer 71 for a command it cannot exec).
        print(f"isolate: {shown}: command not found", file=sys.stderr)
        return 127
    argv = command
    if state["mode"] == SANDBOX:
        argv = ["sandbox-exec", "-p", PROFILE, *command]
    else:
        try:
            _join(state["pid"])
        except OSError as err:
            print(f"isolate: {shown}: {err}", file=sys.stderr)
            return EXIT_NO_SESSION
    try:
        proc = subprocess.Popen(argv, start_new_session=True)
    except OSError as err:
        print(f"isolate: {shown}: {err}", file=sys.stderr)
        return 127 if err.errno == errno.ENOENT else 126
    forwarded: list[int] = []

    def forward(signum: int, _frame: object) -> None:
        forwarded.append(signum)
        try:
            os.killpg(proc.pid, signum)
        except ProcessLookupError:
            pass

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, forward)
    code = proc.wait()
    if code < 0:
        code = 128 - code
    if code != 0 and not forwarded:
        print(
            f"isolate: {shown}: exit {code} under loopback-only network",
            file=sys.stderr,
        )
    return code


def _connect_result(family: int, kind: int, address: tuple[str, int]) -> str:
    """`connected`, or the errno name of the refusal. A UDP connect sends no
    packet; only a TCP connect would, and the self-test makes none off-host."""
    try:
        sock = socket.socket(family, kind)
    except OSError:
        return "EAFNOSUPPORT"  # no address family means no route to it
    sock.settimeout(1.0)
    try:
        sock.connect(address)
        return "connected"
    except OSError as err:
        return errno.errorcode.get(err.errno or 0, str(err))
    finally:
        sock.close()


def _selftest() -> int:
    """What the session blocks and allows, as seen from inside it."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        loopback = _connect_result(
            socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", listener.getsockname()[1])
        )
    except OSError as err:
        loopback = errno.errorcode.get(err.errno or 0, str(err))
    finally:
        listener.close()
    result = {
        "udp4": _connect_result(socket.AF_INET, socket.SOCK_DGRAM, (TEST_NET4, 9)),
        "udp6": _connect_result(socket.AF_INET6, socket.SOCK_DGRAM, (TEST_NET6, 9)),
        "loopback": loopback,
    }
    print(json.dumps(result))
    return 0


def probe(session: str) -> dict[str, Any]:
    """Prove the session isolates, from inside it. Sends no packets."""
    state = _read_state(session)
    problem = _no_session(state)
    if problem or state is None:
        return _verdict(UNAVAILABLE, problem)
    me = os.path.abspath(__file__)
    try:
        proc = subprocess.run(
            [sys.executable, me, "run", session, "--", sys.executable, me, "_selftest"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _verdict(UNAVAILABLE, "the self-test did not finish in 30 s")
    try:
        seen = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        tail = proc.stderr.strip()[-300:] or f"exit {proc.returncode}"
        return _verdict(UNAVAILABLE, f"the self-test did not run: {tail}")
    leaks = [
        f"{key} to {host} was not refused"
        for key, host in (("udp4", TEST_NET4), ("udp6", TEST_NET6))
        if seen.get(key) == "connected"
    ]
    if leaks:
        return _verdict(UNAVAILABLE, "; ".join(leaks))
    if seen.get("loopback") != "connected":
        return _verdict(
            UNAVAILABLE, f"a loopback connect failed ({seen.get('loopback')})"
        )
    return _verdict(state["mode"], None)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else ""
    if command == "_selftest":
        return _selftest()
    if command in ("start", "probe", "stop") and len(args) == 2:
        session = args[1]
        if command == "stop":
            stop(session)
            return 0
        verdict = start(session) if command == "start" else probe(session)
        print(json.dumps(verdict))
        return 1 if verdict["isolation"] == UNAVAILABLE else 0
    if command == "run" and len(args) >= 4 and args[2] == "--":
        return run(args[1], args[3:])
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
