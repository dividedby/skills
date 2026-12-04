"""Self-tests for isolate.py: measured commands run with loopback-only network.

Fully offline. Every case that could reach a network runs only inside a session
whose probe passed, against a logger on that session's loopback, so nothing can
leak: the control run points the manager's registry variable at the logger and
the logger must record the request (the test is not vacuous); the block run
points it at http://192.0.2.1:9/ (TEST-NET) and the command must fail fast with
EPERM or ENETUNREACH while the logger records nothing. Stub managers and scripts
that fetch from a grandchild run everywhere; the real `go`, `corepack`, `pnpm`
and `rustup` run only when on PATH, with a temporary HOME, GOPATH, caches and
retries set to 0, so nothing of the user's is read or written.

Without isolation (no sandbox-exec, user namespaces refused) the session tests
skip, and fail when PERF_AUDIT_REQUIRE_ISOLATION=1, which CI sets.

Needs only the standard library. No download is made.

Run: python3 -B skills/engineering/perf-audit/isolate.test.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, cast
from unittest import mock

HERE = Path(__file__).resolve().parent
ISOLATE = HERE / "isolate.py"
PY = sys.executable
REQUIRED = os.environ.get("PERF_AUDIT_REQUIRE_ISOLATION") == "1"
TEST_NET = "http://192.0.2.1:9/"
# What a refused connection looks like in a tool's output: the errno, its text, or
# (for a tool that prints only "fetch failed") the address it could not reach.
REFUSED = re.compile(
    r"EPERM|ENETUNREACH|not permitted|unreachable|192\.0\.2\.1", re.IGNORECASE
)
# A refused connection must come back at once; a real tool gets a little longer
# to start and to give up.
STUB_LIMIT = 5
TOOL_LIMIT = 20


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


isolate = load_module("perf_audit_isolate_under_test", ISOLATE)

SESSION = ""
VERDICT: dict[str, Any] = {"isolation": "unavailable", "reason": "not probed"}


def iso(*args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
    """isolate.py as a subprocess: `run` must never join this process."""
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("timeout", 120)
    return subprocess.run([PY, "-B", str(ISOLATE), *args], check=False, **kw)


def in_session(*command: str, **kw: Any) -> subprocess.CompletedProcess[str]:
    return iso("run", SESSION, "--", *command, **kw)


def setUpModule() -> None:
    global SESSION, VERDICT
    tmp = tempfile.mkdtemp(prefix="isolate-test-")
    unittest.addModuleCleanup(shutil.rmtree, tmp, True)
    SESSION = str(Path(tmp) / "net")
    unittest.addModuleCleanup(iso, "stop", SESSION)
    started = iso("start", SESSION)
    if started.returncode == 0:
        probed = iso("probe", SESSION)
        VERDICT = json.loads(probed.stdout.strip().splitlines()[-1])
    else:
        VERDICT = json.loads(started.stdout.strip().splitlines()[-1])


class NeedsIsolation(unittest.TestCase):
    """Runs only where the probe passed: skipped there, a failure in CI."""

    def setUp(self) -> None:
        self.need_isolation()

    @staticmethod
    def need_isolation() -> None:
        if VERDICT["isolation"] == "unavailable":
            message = f"run-time isolation is unavailable: {VERDICT['reason']}"
            if REQUIRED:
                raise AssertionError(message)
            raise unittest.SkipTest(message)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


FETCH = (
    "import sys, time, urllib.request\n"
    "for _ in range(100):\n"
    "    try:\n"
    "        print(urllib.request.urlopen(sys.argv[1], timeout=2).status)\n"
    "        break\n"
    "    except OSError:\n"
    "        time.sleep(0.1)\n"
    "else:\n"
    "    raise SystemExit(1)\n"
)

CONNECT = textwrap.dedent(
    """\
    import errno, json, socket, sys, time
    def result(family, kind, address):
        sock = socket.socket(family, kind)
        sock.settimeout(1.0)
        began = time.monotonic()
        try:
            sock.connect(address)
            name = "connected"
        except OSError as err:
            name = errno.errorcode.get(err.errno or 0, str(err))
        finally:
            sock.close()
        return [name, time.monotonic() - began]
    print(json.dumps({
        "udp4": result(socket.AF_INET, socket.SOCK_DGRAM, ("192.0.2.1", 9)),
        "tcp4": result(socket.AF_INET, socket.SOCK_STREAM, ("192.0.2.1", 9)),
        "udp6": result(socket.AF_INET6, socket.SOCK_DGRAM, ("2001:db8::1", 9)),
        "tcp6": result(socket.AF_INET6, socket.SOCK_STREAM, ("2001:db8::1", 9)),
    }))
    """
)


class Background:
    """A command left running in the session, stopped when the test ends."""

    def __init__(self, case: unittest.TestCase, *command: str, **kw: Any) -> None:
        self.proc = subprocess.Popen(
            [PY, "-B", str(ISOLATE), "run", SESSION, "--", *command],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **kw,
        )
        case.addCleanup(self.stop)

    def stop(self) -> tuple[str, str]:
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            return self.proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            return self.proc.communicate()


def serve(case: unittest.TestCase, directory: Path, port: int) -> None:
    Background(
        case,
        PY,
        "-m",
        "http.server",
        str(port),
        "--bind",
        "127.0.0.1",
        "-d",
        str(directory),
    )
    ready = in_session(PY, "-c", FETCH, f"http://127.0.0.1:{port}/")
    case.assertEqual(ready.returncode, 0, ready.stderr)


# ----------------------------------------------------------------- no session


class SessionlessTests(unittest.TestCase):
    """What the helper says when there is nothing to run in: no isolation needed."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = str(Path(tmp.name) / "net")

    def test_run_without_a_session_refuses_and_runs_nothing(self):
        mark = Path(self.dir).parent / "ran"
        proc = iso("run", self.dir, "--", PY, "-c", f"open({str(mark)!r}, 'w')")
        self.assertEqual(proc.returncode, isolate.EXIT_NO_SESSION)
        self.assertIn("no session was started here", proc.stderr)
        self.assertFalse(mark.exists())

    def test_probe_without_a_session_is_unavailable_with_a_reason(self):
        proc = iso("probe", self.dir)
        self.assertEqual(proc.returncode, 1)
        out = json.loads(proc.stdout)
        self.assertEqual(out["isolation"], "unavailable")
        self.assertTrue(out["reason"])

    def test_an_unavailable_session_refuses_run_and_probe_with_its_reason(self):
        Path(self.dir).mkdir(parents=True)
        reason = "user namespaces are disabled here"
        (Path(self.dir) / "session.json").write_text(
            json.dumps({"mode": "unavailable", "reason": reason})
        )
        run = iso("run", self.dir, "--", PY, "-c", "print('measured')")
        self.assertEqual(run.returncode, isolate.EXIT_NO_SESSION)
        self.assertNotIn("measured", run.stdout)
        self.assertIn(reason, run.stderr)
        probe = iso("probe", self.dir)
        self.assertEqual(probe.returncode, 1)
        self.assertEqual(
            json.loads(probe.stdout)["reason"], f"isolation is unavailable: {reason}"
        )

    def test_a_malformed_command_line_is_a_usage_error(self):
        for args in (
            (),
            ("start",),
            ("probe", "a", "b"),
            ("run", "d"),
            ("run", "d", "--"),
            ("run", "d", "echo"),
            ("frobnicate", "d"),
        ):
            with self.subTest(args):
                proc = iso(*args)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("usage:", proc.stderr)

    def test_stop_is_safe_to_repeat_and_without_a_session(self):
        for _ in range(2):
            self.assertEqual(iso("stop", self.dir).returncode, 0)

    def test_the_reason_names_the_setting_that_stops_a_user_namespace(self):
        values = {
            "/proc/sys/kernel/apparmor_restrict_unprivileged_userns": "1",
            "/proc/sys/kernel/unprivileged_userns_clone": "0",
            "/proc/sys/user/max_user_namespaces": "0",
        }
        with mock.patch.object(isolate, "_sysctl", side_effect=values.get):
            hint = isolate._userns_hint()
        for setting in (
            "kernel.apparmor_restrict_unprivileged_userns",
            "kernel.unprivileged_userns_clone",
            "user.max_user_namespaces",
        ):
            self.assertIn(setting, hint)
        with mock.patch.object(isolate, "_sysctl", return_value=None):
            self.assertEqual(isolate._userns_hint(), "")


# ------------------------------------------------------------------ the session


class SessionTests(NeedsIsolation):
    def test_the_probe_passes_and_names_how_it_isolates(self):
        want = "sandbox-exec" if sys.platform == "darwin" else "netns"
        self.assertEqual(VERDICT, {"isolation": want, "reason": None})
        proc = iso("probe", SESSION)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"isolation": want, "reason": None})

    def test_test_net_connects_fail_within_a_second_and_a_loopback_fetch_works(self):
        proc = in_session(PY, "-c", CONNECT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        seen = json.loads(proc.stdout)
        for kind, (name, seconds) in seen.items():
            with self.subTest(kind):
                self.assertIn(
                    name, ("EPERM", "ENETUNREACH", "EADDRNOTAVAIL", "EHOSTUNREACH")
                )
                self.assertLess(seconds, 1.0)
        for kind in ("udp4", "tcp4"):
            self.assertIn(seen[kind][0], ("EPERM", "ENETUNREACH"))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        (Path(tmp.name) / "index.html").write_text("hello")
        port = free_port()
        serve(self, Path(tmp.name), port)
        fetched = in_session(PY, "-c", FETCH, f"http://127.0.0.1:{port}/")
        self.assertEqual((fetched.returncode, fetched.stdout.strip()), (0, "200"))

    def test_a_server_in_one_run_is_reached_from_another_run(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        port = free_port()
        serve(self, Path(tmp.name), port)
        for _ in range(2):
            proc = in_session(PY, "-c", FETCH, f"http://localhost:{port}/")
            self.assertEqual(proc.stdout.strip(), "200", proc.stderr)

    def test_a_grandchild_is_isolated_too(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / "connect.py"
        script.write_text(CONNECT)
        proc = in_session("sh", "-c", 'sh -c "$0 $1"', PY, str(script))
        seen = json.loads(proc.stdout)
        self.assertNotEqual(seen["udp4"][0], "connected")
        self.assertNotEqual(seen["tcp4"][0], "connected")

    @unittest.skipUnless(
        sys.platform == "linux", "a separate loopback is a Linux namespace"
    )
    def test_the_host_loopback_does_not_see_the_session_server(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        port = free_port()
        serve(self, Path(tmp.name), port)
        outside = subprocess.run(
            [
                PY,
                "-c",
                FETCH.replace("range(100)", "range(2)"),
                f"http://127.0.0.1:{port}/",
            ],
            capture_output=True,
            check=False,
            timeout=30,
        )
        self.assertNotEqual(outside.returncode, 0)

    @unittest.skipUnless(sys.platform == "linux", "a Linux user namespace")
    def test_the_caller_keeps_its_uid_inside_the_namespace(self):
        proc = in_session(PY, "-c", "import os; print(os.getuid(), os.getgid())")
        self.assertEqual(proc.stdout.split(), [str(os.getuid()), str(os.getgid())])

    def test_an_exit_code_passes_through_and_a_failure_names_the_command(self):
        for code in (0, 1, 7, 100):
            with self.subTest(code):
                proc = in_session("sh", "-c", f"exit {code}")
                self.assertEqual(proc.returncode, code)
                line = f"isolate: sh -c 'exit {code}': exit {code} under loopback-only network"
                if code:
                    self.assertIn(line, proc.stderr)
                else:
                    self.assertNotIn("isolate:", proc.stderr)

    def test_output_streams_through_untouched(self):
        proc = in_session(
            PY, "-c", "import sys; print('out'); print('err', file=sys.stderr)"
        )
        self.assertEqual((proc.stdout, proc.stderr), ("out\n", "err\n"))

    def test_a_missing_command_is_127_and_a_signal_is_128_plus_it(self):
        missing = in_session("no-such-command-for-isolate-test")
        self.assertEqual(missing.returncode, 127)
        self.assertIn("command not found", missing.stderr)
        killed = in_session("sh", "-c", "kill -9 $$")
        self.assertEqual(killed.returncode, 137)

    def test_a_signal_to_run_stops_the_command_and_its_children_quietly(self):
        script = (
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "print('up', flush=True); time.sleep(60)"
        )
        job = Background(self, PY, "-c", script)
        assert job.proc.stdout is not None
        self.assertEqual(job.proc.stdout.readline().strip(), "up")
        began = time.monotonic()
        job.proc.send_signal(signal.SIGTERM)
        _, err = job.proc.communicate(timeout=20)
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(job.proc.returncode, 128 + signal.SIGTERM)
        self.assertNotIn("isolate:", err)


# ------------------------------------------------------------- toolchain cases

LOGGER = textwrap.dedent(
    """\
    import http.server, json, pathlib, sys
    log, portfile = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
    class Handler(http.server.BaseHTTPRequestHandler):
        def record(self):
            with log.open("a") as handle:
                handle.write(json.dumps([self.command, self.path]) + "\\n")
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
        do_GET = do_HEAD = do_POST = do_PUT = record
        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    portfile.write_text(str(server.server_address[1]))
    server.serve_forever()
    """
)

# A stand-in for a package manager: it reads the registry variable the way the
# real one would and fetches from it; `grandchild` does so two processes down.
STUB = textwrap.dedent(
    """\
    import errno, os, subprocess, sys, urllib.error, urllib.request
    var, path, how = sys.argv[1:4]
    if how == "grandchild":
        command = f'"{sys.executable}" "{__file__}" {var} {path} direct'
        sys.exit(subprocess.run(["sh", "-c", command]).returncode)
    try:
        urllib.request.urlopen(os.environ[var].rstrip("/") + path, timeout=3).read()
    except urllib.error.HTTPError:
        pass  # the logger answered 404: the fetch reached it
    except OSError as err:
        reason = getattr(err, "reason", err)
        name = errno.errorcode.get(getattr(reason, "errno", 0) or 0, str(reason))
        print("fetch failed:", name, file=sys.stderr)
        sys.exit(1)
    """
)

# pnpm 11 reads the first, older ones the second.
PNPM_REGISTRY = ("pnpm_config_registry", "npm_config_registry")

# case: (registry variable, path it fetches, how the stub reaches it)
STUB_CASES = {
    "rustup toolchain install": (
        "RUSTUP_DIST_SERVER",
        "/dist/channel-rust-stable.toml",
        "direct",
    ),
    "pnpm self-download": ("npm_config_registry", "/pnpm", "direct"),
    "corepack shim": ("COREPACK_NPM_REGISTRY", "/pnpm", "direct"),
    "pnpm install before run": ("npm_config_registry", "/left-pad", "direct"),
    "go direct fetch under GOPRIVATE and GONOPROXY": (
        "GOPROXY",
        "/example.test/dep/@v/list",
        "direct",
    ),
    "go sumdb under GOFLAGS=-mod=mod": (
        "GOSUMDB",
        "/lookup/example.test/dep@v1.0.0",
        "direct",
    ),
    "a repo script fetching from a grandchild": (
        "npm_config_registry",
        "/left-pad",
        "grandchild",
    ),
}


class ToolchainCaseTests(NeedsIsolation):
    """Every manager the static check cannot see inside, run in the session."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.need_isolation()
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.log = cls.root / "requests.log"
        cls.log.touch()
        (cls.root / "logger.py").write_text(LOGGER)
        (cls.root / "stub.py").write_text(STUB)
        portfile = cls.root / "port"
        logger = subprocess.Popen(
            [
                PY,
                "-B",
                str(ISOLATE),
                "run",
                SESSION,
                "--",
                PY,
                str(cls.root / "logger.py"),
                str(cls.log),
                str(portfile),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def stop_logger() -> None:
            logger.terminate()
            logger.wait(timeout=20)

        cls.addClassCleanup(stop_logger)
        deadline = time.monotonic() + 30
        while not (portfile.exists() and portfile.read_text()):
            if time.monotonic() > deadline or logger.poll() is not None:
                raise AssertionError("the request logger did not start in the session")
            time.sleep(0.05)
        cls.url = f"http://127.0.0.1:{portfile.read_text()}"

    def requests(self) -> list[Any]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def attempt(
        self, command: list[str], variables: dict[str, str], cwd: Path | None = None
    ) -> tuple[subprocess.CompletedProcess[str], float]:
        """One run in the session with a clean, temporary environment."""
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        env.update(self.tool_dirs())
        env.update(variables)
        began = time.monotonic()
        proc = in_session(*command, env=env, cwd=cwd or self.root)
        return proc, time.monotonic() - began

    def tool_dirs(self) -> dict[str, str]:
        """Every folder a manager writes to, inside this test's temp folder."""
        base = self.root / "tooling"
        names = {
            "HOME": "home",
            "XDG_CONFIG_HOME": "config",
            "XDG_CACHE_HOME": "cache",
            "XDG_DATA_HOME": "data",
            "GOPATH": "gopath",
            "GOMODCACHE": "gomod",
            "GOCACHE": "gocache",
            "CARGO_HOME": "cargo",
            "RUSTUP_HOME": "rustup",
            "COREPACK_HOME": "corepack",
            "PNPM_HOME": "pnpm-home",
            "pnpm_config_store_dir": "pnpm-store",
            "pnpm_config_cache_dir": "pnpm-cache",
        }
        for name in names.values():
            (base / name).mkdir(parents=True, exist_ok=True)
        return {key: str(base / name) for key, name in names.items()} | {
            "TMPDIR": str(base)
        }

    def control_then_block(
        self,
        command: list[str],
        variable: str | tuple[str, ...],
        extra: dict[str, str] | None = None,
        cwd: Path | None = None,
        limit: float = TOOL_LIMIT,
        value: Any = None,
    ) -> None:
        """The control reaches the logger; the block refuses at once and the
        logger records nothing more."""
        extra = extra or {}
        make = value or (lambda base: base)
        before = len(self.requests())
        names = (variable,) if isinstance(variable, str) else variable
        self.attempt(command, {**extra, **dict.fromkeys(names, make(self.url))}, cwd)
        seen = self.requests()[before:]
        self.assertTrue(seen, "the control run never reached the logger")
        before = len(self.requests())
        proc, seconds = self.attempt(
            command,
            {**extra, **dict.fromkeys(names, make(TEST_NET.rstrip("/")))},
            cwd,
        )
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertLess(seconds, limit)
        self.assertRegex(proc.stdout + proc.stderr, REFUSED)
        self.assertEqual(
            self.requests()[before:], [], "the blocked run reached the logger"
        )

    # ---- required on every host

    def test_each_toolchain_case_fetches_from_the_logger_and_is_refused_elsewhere(self):
        for name, (variable, path, how) in STUB_CASES.items():
            with self.subTest(name):
                self.control_then_block(
                    [PY, str(self.root / "stub.py"), variable, path, how],
                    variable,
                    limit=STUB_LIMIT,
                )

    def test_a_blocked_case_exits_non_zero_naming_the_command(self):
        command = [
            PY,
            str(self.root / "stub.py"),
            "npm_config_registry",
            "/x",
            "direct",
        ]
        proc, _ = self.attempt(command, {"npm_config_registry": TEST_NET})
        self.assertNotEqual(proc.returncode, 0)
        shown = " ".join(command)
        self.assertRegex(
            proc.stderr,
            rf"isolate: .*stub\.py.*: exit {proc.returncode} under loopback-only",
        )
        self.assertIn("stub.py", shown)

    def test_a_script_that_swallows_the_refusal_still_ran_and_nothing_left(self):
        before = len(self.requests())
        script = (
            "import urllib.request\n"
            "try:\n"
            f"    urllib.request.urlopen({TEST_NET!r}, timeout=3)\n"
            "except OSError:\n"
            "    pass\n"
        )
        proc, _ = self.attempt([PY, "-c", script], {})
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("isolate:", proc.stderr)
        self.assertEqual(len(self.requests()), before)

    # ---- the real managers, when they are on PATH

    @unittest.skipUnless(shutil.which("go"), "go is not on PATH")
    def test_go_sumdb_lookup_under_mod_mod(self):
        proxy = self.root / "goproxy" / "example.test" / "dep" / "@v"
        proxy.mkdir(parents=True)
        (proxy / "v1.0.0.info").write_text(
            json.dumps({"Version": "v1.0.0", "Time": "2020-01-01T00:00:00Z"})
        )
        (proxy / "v1.0.0.mod").write_text("module example.test/dep\n")
        with zipfile.ZipFile(proxy / "v1.0.0.zip", "w") as bundle:
            bundle.writestr(
                "example.test/dep@v1.0.0/go.mod", "module example.test/dep\n"
            )
            bundle.writestr("example.test/dep@v1.0.0/dep.go", "package dep\n")
        app = self.root / "goapp"
        app.mkdir()
        (app / "go.mod").write_text(
            "module app\n\ngo 1.21\n\nrequire example.test/dep v1.0.0\n"
        )
        (app / "main.go").write_text(
            'package main\n\nimport _ "example.test/dep"\n\nfunc main() {}\n'
        )
        settings = {
            "GOFLAGS": "-mod=mod",
            "GOPROXY": f"file://{self.root / 'goproxy'}",
            "GOTOOLCHAIN": "local",
        }
        self.control_then_block(
            ["go", "build", "./..."],
            "GOSUMDB",
            extra=settings,
            cwd=app,
            value=lambda base: f"sum.golang.org {base}",
        )

    @unittest.skipUnless(shutil.which("go"), "go is not on PATH")
    def test_go_direct_fetch_under_goprivate_is_refused(self):
        # A module path cannot name the logger's port, so there is no control run.
        proc, seconds = self.attempt(
            ["go", "list", "-m", "192.0.2.1/x@v1.0.0"],
            {
                "GOPRIVATE": "192.0.2.1",
                "GOINSECURE": "192.0.2.1",
                "GONOPROXY": "192.0.2.1",
                "GOFLAGS": "-mod=mod",
                "GOTOOLCHAIN": "local",
            },
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertLess(seconds, TOOL_LIMIT)
        self.assertRegex(proc.stdout + proc.stderr, REFUSED)

    def pnpm_project(self, name: str, package: dict[str, Any]) -> Path:
        project = self.root / name
        project.mkdir()
        (project / "package.json").write_text(
            json.dumps({"name": name, "version": "1.0.0", **package})
        )
        return project

    PNPM: ClassVar[dict[str, str]] = {
        "pnpm_config_fetch_retries": "0",
        "npm_config_fetch_retries": "0",
        "pnpm_config_update_notifier": "false",
    }

    @unittest.skipUnless(shutil.which("pnpm"), "pnpm is not on PATH")
    def test_pnpm_installing_before_it_runs(self):
        project = self.pnpm_project(
            "pnpm-install",
            {"scripts": {"start": "node -e 0"}, "dependencies": {"left-pad": "1.3.0"}},
        )
        self.control_then_block(
            ["pnpm", "start"],
            PNPM_REGISTRY,
            extra={**self.PNPM, "pnpm_config_verify_deps_before_run": "install"},
            cwd=project,
        )

    @unittest.skipUnless(shutil.which("pnpm"), "pnpm is not on PATH")
    def test_pnpm_downloading_itself_from_package_manager(self):
        project = self.pnpm_project("pnpm-self", {"packageManager": "pnpm@9.15.0"})
        self.control_then_block(
            ["pnpm", "--version"],
            PNPM_REGISTRY,
            extra={**self.PNPM, "pnpm_config_pm_on_fail": "download"},
            cwd=project,
        )

    @unittest.skipUnless(shutil.which("corepack"), "corepack is not on PATH")
    def test_the_corepack_shim_fetching_the_package_manager(self):
        project = self.pnpm_project("corepack", {"packageManager": "pnpm@9.15.0"})
        self.control_then_block(
            ["corepack", "pnpm", "--version"],
            "COREPACK_NPM_REGISTRY",
            extra={
                "COREPACK_ENABLE_AUTO_PIN": "0",
                "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
            },
            cwd=project,
        )

    @unittest.skipUnless(shutil.which("rustup"), "rustup is not on PATH")
    def test_rustup_installing_a_toolchain(self):
        project = self.root / "rust"
        project.mkdir()
        (project / "rust-toolchain.toml").write_text(
            '[toolchain]\nchannel = "stable"\nprofile = "minimal"\n'
        )
        self.control_then_block(
            [
                "rustup",
                "toolchain",
                "install",
                "stable",
                "--profile",
                "minimal",
                "--no-self-update",
            ],
            "RUSTUP_DIST_SERVER",
            extra={"RUSTUP_MAX_RETRIES": "0", "RUSTUP_UPDATE_ROOT": TEST_NET},
            cwd=project,
        )


# --------------------------------------------------------------------- macOS

TRAP = """\
(version 1)(allow default)(deny network*)
(allow network* (local ip "localhost:*"))
"""

CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
)


def find_chrome() -> str | None:
    named = os.environ.get("CHROME_PATH")
    for path in (named, *CHROME_CANDIDATES):
        if path and Path(path).is_file():
            return path
    return shutil.which("chromium") or shutil.which("google-chrome")


@unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is macOS only")
class MacOSTests(NeedsIsolation):
    def test_the_profile_denies_outbound_connects_that_a_local_ip_rule_would_allow(
        self,
    ):
        # `(allow network* (local ip "localhost:*"))` lets outbound traffic to any
        # address through. A UDP connect() sends no packet, so it shows that
        # without leaving the machine.
        script = (
            "import socket\n"
            "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
            "s.connect(('192.0.2.1', 9))\n"
        )
        trap = subprocess.run(
            ["sandbox-exec", "-p", TRAP, PY, "-c", script],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(
            trap.returncode, 0, "the trap profile no longer lets a connect through"
        )
        ours = in_session(PY, "-c", script)
        self.assertNotEqual(ours.returncode, 0)
        self.assertIn("Operation not permitted", ours.stderr)

    def test_dns_is_blocked_and_localhost_resolves(self):
        script = (
            "import socket\n"
            "print(socket.gethostbyname('localhost'))\n"
            "try:\n"
            "    socket.gethostbyname('example.com')\n"
            "except OSError:\n"
            "    print('blocked')\n"
        )
        proc = in_session(PY, "-c", script)
        self.assertEqual(proc.stdout.split(), ["127.0.0.1", "blocked"], proc.stderr)

    def test_a_server_bound_to_every_address_is_reached_on_loopback(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        port = free_port()
        Background(
            self,
            PY,
            "-m",
            "http.server",
            str(port),
            "--bind",
            "0.0.0.0",
            "-d",
            tmp.name,
        )
        proc = in_session(PY, "-c", FETCH, f"http://127.0.0.1:{port}/")
        self.assertEqual(proc.stdout.strip(), "200", proc.stderr)

    @unittest.skipUnless(find_chrome(), "no Chromium or Chrome is installed")
    def test_chromium_with_no_sandbox_loads_a_loopback_page_and_not_a_remote_one(self):
        chrome = find_chrome()
        assert chrome is not None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        site = Path(tmp.name) / "site"
        site.mkdir()
        (site / "index.html").write_text(
            "<title>isolated-ok</title><p>loopback page</p>"
        )
        port = free_port()
        serve(self, site, port)
        flags = [
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--no-first-run",
            f"--user-data-dir={tmp.name}/profile",
            "--dump-dom",
        ]
        local = in_session(chrome, *flags, f"http://127.0.0.1:{port}/", timeout=120)
        self.assertIn("isolated-ok", local.stdout, local.stderr[-500:])
        began = time.monotonic()
        remote = in_session(chrome, *flags, TEST_NET, timeout=120)
        self.assertNotIn("<title>", remote.stdout)
        self.assertLess(time.monotonic() - began, 60)


if __name__ == "__main__":
    unittest.main()
