#!/usr/bin/env python3
"""Render a self-contained HTML page to PNG with headless Chromium, and check its fonts.

  render.py PAGE.html OUT.png [--width 1080] [--height 1350] [--scale 2]

Needs Playwright and its Chromium:
  python3 -m pip install playwright
  python3 -m playwright install chromium

The page must be self-contained: every request that is not a file: or data: URL is
blocked and reported, WebSockets included (never connected to the server). After
the page loads and its fonts settle, every element's text is checked for a platform
(system) font; one means a line fell back from the embedded fonts. A font that failed to load is reported too. The PNG is written regardless, at
width*scale by height*scale, and its size is verified.

The font check covers DOM text, pseudo-elements and ::first-letter. Text drawn on a
<canvas> and text inside an SVG loaded through <img> are not checked for font fallback;
inline SVG text is DOM text and is.

Exit 0: clean. Exit 1: PNG written but a fallback font, failed font, blocked request or
wrong PNG size was found (each listed on stderr). Exit 2: Playwright or Chromium missing.
"""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

INSTALL = "python3 -m pip install playwright\n  python3 -m playwright install chromium"
SNIPPET_CHARS = 40
SKIP_TAGS = {"HEAD", "SCRIPT", "STYLE", "TITLE", "META", "LINK", "NOSCRIPT", "TEMPLATE"}


def png_size(path: Path) -> tuple[int, int]:
    """Read width and height from the PNG's IHDR chunk."""
    with open(path, "rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        raise ValueError(f"{path} is not a PNG")
    return struct.unpack(">II", head[16:24])


def describe(node: dict, parent: dict | None = None) -> str:
    """`<p class="fine">`, or `<li::marker>` for a pseudo node under its host."""
    if node.get("pseudoType"):
        host = (parent or {}).get("localName", "")
        return f"<{host}{node['nodeName']}>"
    attrs = node.get("attributes", [])
    pairs = dict(zip(attrs[::2], attrs[1::2]))
    label = node.get("localName") or node["nodeName"].lower()
    if pairs.get("id"):
        label += f' id="{pairs["id"]}"'
    if pairs.get("class"):
        label += f' class="{pairs["class"]}"'
    return f"<{label}>"


def snippet(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= SNIPPET_CHARS else text[: SNIPPET_CHARS - 1] + "…"


def pseudo_text(cdp, node: dict, cdp_error: type[Exception]) -> str:
    """The generated text of a ::before/::after node, from its computed `content`."""
    try:
        style = cdp.send("CSS.getComputedStyleForNode", {"nodeId": node["nodeId"]})
    except cdp_error:
        return ""
    content = next(
        (p["value"] for p in style["computedStyle"] if p["name"] == "content"), ""
    )
    text = content.strip("\"'")
    return "" if text in ("none", "normal") else snippet(text)


def walk(node: dict, parent: dict | None = None):
    """Yield (node, parent) for every node, through frames, shadow roots and pseudos."""
    yield node, parent
    for key in ("children", "shadowRoots", "pseudoElements"):
        for child in node.get(key, []):
            yield from walk(child, node)
    if "contentDocument" in node:
        yield from walk(node["contentDocument"], node)


def find_fallbacks(cdp, cdp_error: type[Exception]) -> list[str]:
    """Problem lines for text set in a system (non-custom) font, or that could not be checked.

    Fonts are asked per text node (so text inside `display: contents` is covered) and per
    pseudo-element (`::before`, `::after`, `::marker`), each labelled by its host element.
    """
    cdp.send("DOM.enable")
    cdp.send("CSS.enable")
    root = cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})["root"]
    found = []
    for node, parent in walk(root):
        if parent is None:  # the document itself
            continue
        if node.get("pseudoType"):
            text = pseudo_text(cdp, node, cdp_error)
        elif node.get("nodeType") == 3 and node.get("nodeValue", "").strip():
            if parent["nodeName"] in SKIP_TAGS:
                continue
            text = snippet(node["nodeValue"])
        else:
            continue
        try:
            fonts = cdp.send("CSS.getPlatformFontsForNode", {"nodeId": node["nodeId"]})[
                "fonts"
            ]
        except cdp_error:
            # A pseudo-element with no generated text has no box and draws nothing.
            if text or not node.get("pseudoType"):
                label = (
                    describe(node, parent)
                    if node.get("pseudoType")
                    else describe(parent)
                )
                found.append(f'unchecked: {label} "{text}" (font query failed)')
            continue
        label = describe(node, parent) if node.get("pseudoType") else describe(parent)
        for font in fonts:
            if not font.get("isCustomFont"):
                quoted = f' "{text}"' if text else ""
                found.append(
                    f'fallback: "{font["familyName"]}" used for {label}{quoted}'
                )
    return found


# CDP exposes no node for ::first-letter, so where one changes the font, its first
# family must be an embedded font that loaded.
FIRST_LETTER_JS = """() => {
  const bare = f => f.trim().replace(/^["']|["']$/g, '').toLowerCase();
  const found = [];
  // ::first-letter applies only to block containers.
  const blocks = new Set(['block', 'inline-block', 'list-item', 'flow-root',
    'table-cell', 'table-caption']);
  const loaded = new Set(Array.from(document.fonts)
    .filter(f => f.status === 'loaded').map(f => bare(f.family)));
  const visit = root => {
    for (const el of Array.from(root.querySelectorAll('*'))) {
      if (el.shadowRoot) visit(el.shadowRoot);
      const own = getComputedStyle(el);
      if (!blocks.has(own.display.split(' ').pop())) continue;
      const letter = (el.innerText ?? el.textContent ?? '').trim().slice(0, 1);
      if (!letter) continue;
      const stack = getComputedStyle(el, '::first-letter').fontFamily;
      if (stack === own.fontFamily) continue;
      const first = bare(stack.split(',')[0]);
      if (loaded.has(first)) continue;
      const cls = el.getAttribute('class');
      found.push([el.tagName.toLowerCase() + (cls ? '.' + cls : ''), first, letter]);
    }
  };
  visit(document);
  return found;
}"""


def first_letter_fallbacks(page) -> list[str]:
    """Problem lines for a ::first-letter whose font is not a loaded embedded font."""
    return [
        f'fallback: "{family}" used for <{el}::first-letter> "{letter}"'
        for frame in page.frames  # each frame, since a file: iframe has its own origin
        for el, family, letter in frame.evaluate(FIRST_LETTER_JS)
    ]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("page", type=Path)
    parser.add_argument("output", type=Path, help="PNG to write")
    parser.add_argument(
        "--width", type=int, default=1080, help="viewport width in CSS px"
    )
    parser.add_argument(
        "--height", type=int, default=1350, help="viewport height in CSS px"
    )
    parser.add_argument("--scale", type=int, default=2, help="device scale factor")
    args = parser.parse_args(argv)

    try:
        from playwright.sync_api import Error as PlaywrightError  # pyright: ignore[reportMissingImports]
        from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]
    except ImportError:
        print(
            f"render.py: Playwright is required. Install it with:\n  {INSTALL}",
            file=sys.stderr,
        )
        return 2
    if not args.page.is_file():
        print(f"render.py: {args.page} is not a file", file=sys.stderr)
        return 1

    problems: list[str] = []
    blocked: list[str] = []

    def gate(route):
        if route.request.url.startswith(("file:", "data:")):
            route.continue_()
        else:
            blocked.append(route.request.url)
            route.abort()

    def gate_web_socket(ws):
        # context.route() does not see WebSockets. Not connecting to the server keeps
        # the listener untouched; closing fails the page's socket.
        blocked.append(ws.url)
        ws.close()

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except PlaywrightError as err:
            if "playwright install" in str(err) or "Executable doesn't exist" in str(
                err
            ):
                print(
                    f"render.py: Chromium is not installed for Playwright. Install it with:\n  {INSTALL}",
                    file=sys.stderr,
                )
                return 2
            raise
        try:
            context = browser.new_context(
                viewport={"width": args.width, "height": args.height},
                device_scale_factor=args.scale,
            )
            context.route("**/*", gate)
            context.route_web_socket("**/*", gate_web_socket)
            page = context.new_page()
            page.goto(args.page.resolve().as_uri(), wait_until="load")
            failed = page.evaluate(
                "document.fonts.ready.then(() => Array.from(document.fonts)"
                ".filter(f => f.status === 'error').map(f => f.family))"
            )
            problems += find_fallbacks(context.new_cdp_session(page), PlaywrightError)
            problems += first_letter_fallbacks(page)
            problems += [f'failed font: "{family}" did not load' for family in failed]
            args.output.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(args.output), full_page=False)
        finally:
            browser.close()

    problems += [f"blocked request: {url}" for url in blocked]
    want = (args.width * args.scale, args.height * args.scale)
    got = png_size(args.output)
    if got != want:
        problems.append(f"size: PNG is {got[0]}x{got[1]}, expected {want[0]}x{want[1]}")
    print(f"wrote {args.output}: {got[0]}x{got[1]} px (expected {want[0]}x{want[1]})")
    for line in problems:
        print(line, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
