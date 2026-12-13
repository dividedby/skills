#!/usr/bin/env python3
"""Self-tests for render.py. Real headless Chromium on local pages; no network.

Run: python3 -B skills/design/stat-graphic/scripts/render.test.py

Skipped with a message when Playwright or its Chromium is not installed, or (for the
embedded-font cases) when no .ttf/.otf font is found on the machine.
"""

import base64
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import render

FONT_DIRS = (
    "/System/Library/Fonts",
    "/Library/Fonts",
    "/usr/share/fonts",
    "/usr/local/share/fonts",
)
PREFERRED = ("Arial.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf", "Verdana.ttf")
MAX_FONT_BYTES = 3 * 1024 * 1024


def chromium_problem():
    """None when Chromium can launch, else the reason to skip."""
    try:
        from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
    except ImportError:
        return "Playwright is not installed"
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
    except Exception as err:  # noqa: BLE001 - any launch failure means skip
        return f"Chromium cannot launch ({str(err).splitlines()[0]})"
    return None


def find_font():
    """A small .ttf/.otf with plain Latin glyphs, or None."""
    found = []
    for top in FONT_DIRS:
        for root, _dirs, files in os.walk(top):
            for name in files:
                if name.lower().endswith((".ttf", ".otf")):
                    path = Path(root) / name
                    try:
                        size = path.stat().st_size
                    except OSError:
                        continue
                    if size <= MAX_FONT_BYTES:
                        found.append(path)
    found.sort(key=lambda path: (path.name not in PREFERRED, path.name))
    return found[0] if found else None


SKIP_REASON = chromium_problem()
if SKIP_REASON:
    print(f"skip: {SKIP_REASON}; the render cases are not run", file=sys.stderr)
FONT = find_font() if not SKIP_REASON else None


def font_face(family, font):
    data = base64.b64encode(font.read_bytes()).decode()
    fmt = "opentype" if font.suffix.lower() == ".otf" else "truetype"
    return f'@font-face {{ font-family: "{family}"; src: url(data:font/{fmt};base64,{data}) format("{fmt}"); }}'


def page(css, body):
    return f"<!doctype html><html><head><meta charset=utf-8><style>{css}</style></head><body>{body}</body></html>"


@unittest.skipIf(SKIP_REASON is not None, SKIP_REASON or "")
class Render(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def render(self, html, *args, child=None):
        src, out = self.tmp / "page.html", self.tmp / "out.png"
        src.write_text(html)
        if (
            child is not None
        ):  # a separate local page an <iframe src="child.html"> loads
            (self.tmp / "child.html").write_text(child)
        result = subprocess.run(
            [sys.executable, "-B", str(HERE / "render.py"), str(src), str(out), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        return result, out

    def embedded_page(self):
        if FONT is None:
            self.skipTest("no .ttf/.otf font found on this machine to embed")
        return page(
            font_face("Embedded", FONT)
            + " body { font-family: 'Embedded'; margin: 0 }"
            # A drop cap in the embedded font (any case) is not a fallback, and
            # ::first-letter does not apply to inline elements.
            + " .name::first-letter { font-family: 'embedded', serif; font-size: 2em }"
            + " span::first-letter { font-family: Courier }",
            '<h1 class="name">Jalen Hurts</h1>\n<div><span>3,858</span>\n  <span>pass yds</span></div>\n<p class="fine">Source: ESPN, as of 9:00 CT</p>',
        )

    def test_fully_embedded_page_renders_clean_at_the_requested_size(self):
        for args, size in (
            ((), (2160, 2700)),
            (("--width", "300", "--height", "200", "--scale", "1"), (300, 200)),
            (("--width", "300", "--height", "200", "--scale", "3"), (900, 600)),
        ):
            with self.subTest(args=args):
                result, out = self.render(self.embedded_page(), *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(render.png_size(out), size)

    def test_system_font_text_is_reported_with_its_text(self):
        # (css, body replacement for the fine-print paragraph, expected stderr fragments)
        cases = {
            "element": (
                "",
                '<p class="fine" style="font-family: Arial, sans-serif">Source: ESPN</p>',
                ("fallback:", 'class="fine"', "Source: ESPN"),
            ),
            "pseudo-element": (
                ".x::before { content: 'Source: pseudo'; font-family: Arial }",
                '<div class="x"></div>',
                ("fallback:", "<div::before>", "Source: pseudo"),
            ),
            "display-contents": (
                "",
                '<div style="display: contents; font-family: Arial">Contents text</div>',
                ("fallback:", "Contents text"),
            ),
            "list-marker": (
                "",
                '<ol style="font-family: Arial"><li><span>x</span></li></ol>',
                ("fallback:", "<li::marker>"),
            ),
            "first-letter": (
                ".f::first-letter { font-family: Courier; font-size: 40px }",
                '<p class="f">Xfirst</p>',
                ("fallback:", "<p.f::first-letter>"),
            ),
            "body-first-letter": (
                "body::first-letter { font-family: Courier }",
                "",
                ("fallback:", "<body::first-letter>"),
            ),
            "shadow-first-letter": (
                "",
                (
                    '<div><template shadowrootmode="open"><style>p::first-letter'
                    " { font-family: Courier }</style><p>Shadow</p></template></div>"
                ),
                ("fallback:", "<p::first-letter>", '"S"'),
            ),
        }
        for name, (css, extra, expected) in cases.items():
            with self.subTest(case=name):
                html = self.embedded_page().replace("</style>", css + "</style>")
                html = html.replace(
                    '<p class="fine">Source: ESPN, as of 9:00 CT</p>', extra
                )
                result, out = self.render(html)
                self.assertEqual(result.returncode, 1, result.stderr)
                for fragment in expected:
                    self.assertIn(fragment, result.stderr)
                self.assertNotIn(
                    "Jalen Hurts", result.stderr
                )  # embedded line not flagged
                self.assertTrue(out.exists())

    def test_first_letter_in_a_local_iframe_is_reported(self):
        # A file: iframe is cross-origin to its parent, so it is checked as its own frame.
        parent = self.embedded_page().replace(
            '<p class="fine">Source: ESPN, as of 9:00 CT</p>',
            '<iframe src="child.html"></iframe>',
        )
        child = page(
            font_face("Embedded", FONT)
            + " body { font-family: 'Embedded' }"
            + " p::first-letter { font-family: Courier }",
            "<p>Child</p>",
        )
        result, _ = self.render(parent, child=child)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(
            'fallback: "courier" used for <p::first-letter> "C"', result.stderr
        )

    def test_font_that_fails_to_load_is_reported(self):
        html = page(
            '@font-face { font-family: "Broken"; src: url(data:font/ttf;base64,AAAA) format("truetype"); }'
            " body { font-family: 'Broken' }",
            "<p>Fine print</p>",
        )
        result, out = self.render(html)
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"fallback:|failed font:")
        self.assertTrue(out.exists())

    def test_external_request_is_blocked_and_reported(self):
        html = page(
            "body { margin: 0 }",
            '<link rel="stylesheet" href="https://example.com/x.css"><p>Hi</p>',
        )
        result, out = self.render(
            html, "--width", "200", "--height", "200", "--scale", "1"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("blocked request: https://example.com/x.css", result.stderr)
        self.assertTrue(out.exists())

    def test_websocket_is_blocked_and_never_reaches_the_server(self):
        # context.route() does not intercept WebSockets, so a page could reach a
        # loopback service this way and render.py would report nothing.
        connections = []
        stop = threading.Event()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(0.1)
            url = f"ws://127.0.0.1:{listener.getsockname()[1]}/x"

            def accept():
                while not stop.is_set():
                    try:
                        conn, _ = listener.accept()
                    except OSError:
                        continue
                    connections.append(conn)
                    conn.close()

            thread = threading.Thread(target=accept, daemon=True)
            thread.start()
            try:
                html = page(
                    "body { margin: 0 }",
                    f"<p>Hi</p><script>new WebSocket('{url}')</script>",
                )
                result, out = self.render(
                    html, "--width", "200", "--height", "200", "--scale", "1"
                )
            finally:
                stop.set()
                thread.join()
        self.assertEqual(connections, [])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"blocked request: {url}", result.stderr)
        self.assertTrue(out.exists())


class Helpers(unittest.TestCase):
    def test_png_size_reads_the_ihdr(self):
        ihdr = (
            b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + (2160).to_bytes(4, "big")
        )
        ihdr += (2700).to_bytes(4, "big")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.png"
            path.write_bytes(ihdr)
            self.assertEqual(render.png_size(path), (2160, 2700))
            path.write_bytes(b"not a png at all, just text")
            with self.assertRaises(ValueError):
                render.png_size(path)

    def test_missing_playwright_exits_2_with_the_install_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "stubs" / "playwright"
            stub.mkdir(parents=True)
            (stub / "__init__.py").write_text(
                "raise ImportError('playwright is not installed')\n"
            )
            result = subprocess.run(
                [sys.executable, "-B", str(HERE / "render.py"), "a.html", "b.png"],
                capture_output=True,
                text=True,
                check=False,
                env=dict(os.environ, PYTHONPATH=str(stub.parent)),
            )
        self.assertEqual(result.returncode, 2)
        self.assertIn("python3 -m pip install playwright", result.stderr)
        self.assertIn("python3 -m playwright install chromium", result.stderr)


if __name__ == "__main__":
    unittest.main()
