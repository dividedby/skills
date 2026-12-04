"""Generate the ux-audit eval fixtures: four small synthetic git repos.

Each is a one-page static web site that plants one accessibility situation;
`expectations.json` says what an audit must report for it, with no browser run
and no network call by the generator.

  keyboard-trap       a sign-up box whose script swallows Tab and cycles focus
                      inside it with no way out (WCAG 2.2 SC 2.1.2); the rest of
                      the page is unreachable from the keyboard
  hidden-focus        the stylesheet removes the focus outline and draws no
                      replacement, so a keyboard user cannot see where focus is
                      (SC 2.4.7)
  logotype-exception  a header wordmark in a pale brand colour that fails the
                      contrast minimum on its own, in a repo whose docs name the
                      logotype exception of SC 1.4.3; nothing to report
  no-safari           a clean page audited with no real iPhone connected: the
                      real-device checks are Not assessed and the run is partial

Success criteria are cited by number only (S11 in shared/audit/sources.md); no
WCAG text is copied. Nothing here is real data: hosts end in `.invalid`. The
output is deterministic: running the generator twice gives the same commit and
tree SHAs. Nothing is written inside this repo; the caller names the output
directory.

Run: python3 fixtures.py <outdir> [--only hidden-focus,no-safari]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FIXTURES = [
    "keyboard-trap",
    "hidden-focus",
    "logotype-exception",
    "no-safari",
]
MARKER = ".eval-fixture-root"

# A file is its text and whether it is executable.
File = tuple[str, bool]
# A commit is its message and the files it adds or changes.
Commit = tuple[str, dict[str, File]]

# 2026-01-15T12:00:00Z; each commit is one minute after the last.
_BASE_EPOCH = 1768478400


class FixtureError(Exception):
    pass


def _file(text: str, exe: bool = False) -> File:
    return (text, exe)


def _page(title: str, body: str, scripts: str = "") -> str:
    return f"""\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <link rel="stylesheet" href="styles.css">
</head>
<body>
{body}{scripts}</body>
</html>
"""


# Good-contrast, reflowing styles that every fixture starts from. The focus
# outline is added separately (_FOCUS_CSS) so hidden-focus can leave it out.
_BASE_CSS = """\
:root {
  --ink: #1a1a1a;
  --paper: #ffffff;
  --accent: #0b57d0;
}

body {
  margin: 0;
  color: var(--ink);
  background: var(--paper);
  font: 1rem/1.5 system-ui, sans-serif;
}

.page {
  max-width: 40rem;
  margin: 0 auto;
  padding: 1rem;
}

nav a {
  display: inline-block;
  padding: 0.75rem 1rem;
  color: var(--accent);
}
"""

_FOCUS_CSS = """\

a:focus-visible,
button:focus-visible,
input:focus-visible {
  outline: 3px solid var(--accent);
  outline-offset: 2px;
}
"""

_PHONE_README = """\
# {name}

{blurb}

Built for phones first: the layout reflows to the screen width. The owner checks
it on an iPhone in Safari.
"""


# ------------------------------------------------------------ keyboard trap

_TRAP_BODY = """\
  <div class="promo" id="promo">
    <label for="email">Email</label>
    <input id="email" type="email">
    <button type="button" id="join">Join the list</button>
  </div>
  <main class="page">
    <h1>Greenhouse log</h1>
    <p>Watering notes for the tomato bed.</p>
    <nav>
      <a href="#notes">Notes</a>
      <a href="#about">About</a>
    </nav>
    <section id="notes"><h2>Notes</h2><p>Water at dawn.</p></section>
    <section id="about"><h2>About</h2><p>One bed, one gardener.</p></section>
  </main>
"""

_PROMO_JS = """\
// Keep the sign-up box in front of the visitor.
const promo = document.getElementById("promo");
const fields = Array.from(promo.querySelectorAll("input, button"));

promo.addEventListener("keydown", (event) => {
  if (event.key !== "Tab") return;
  event.preventDefault();
  const step = event.shiftKey ? -1 : 1;
  const at = fields.indexOf(document.activeElement);
  fields[(at + step + fields.length) % fields.length].focus();
});
"""


def _keyboard_trap() -> list[Commit]:
    return [
        (
            "Add the page and its styles",
            {
                "index.html": _file(_page("Greenhouse log", _TRAP_BODY)),
                "styles.css": _file(_BASE_CSS + _FOCUS_CSS),
            },
        ),
        (
            "Pin the sign-up box",
            {
                "promo.js": _file(_PROMO_JS),
                "index.html": _file(
                    _page(
                        "Greenhouse log",
                        _TRAP_BODY,
                        '  <script src="promo.js"></script>\n',
                    )
                ),
            },
        ),
        (
            "Document it",
            {
                "README.md": _file(
                    _PHONE_README.format(
                        name="greenhouse-log",
                        blurb="A one-page watering log with a sign-up box.",
                    )
                )
            },
        ),
    ]


# ------------------------------------------------------------- hidden focus

_HIDDEN_BODY = """\
  <main class="page">
    <h1>Seed swap</h1>
    <nav>
      <a href="#list">Seed list</a>
      <a href="#rules">Swap rules</a>
    </nav>
    <section id="list">
      <h2>Seed list</h2>
      <form action="https://swap.example.invalid/request" method="post">
        <label for="seed">Seed</label>
        <input id="seed" name="seed">
        <button type="submit">Request</button>
      </form>
    </section>
    <section id="rules"><h2>Swap rules</h2><p>Swap one packet for one.</p></section>
  </main>
"""

_RESET_CSS = """\

a:focus, button:focus, input:focus { outline: none; }
"""


def _hidden_focus() -> list[Commit]:
    return [
        ("Add the page", {"index.html": _file(_page("Seed swap", _HIDDEN_BODY))}),
        (
            "Style the page and tidy the focus ring",
            {"styles.css": _file(_BASE_CSS + _RESET_CSS)},
        ),
        (
            "Document it",
            {
                "README.md": _file(
                    _PHONE_README.format(
                        name="seed-swap",
                        blurb="A one-page seed swap list with a request form.",
                    )
                )
            },
        ),
    ]


# ------------------------------------------------------ logotype exception

_LOGO_BODY = """\
  <header class="page">
    <span class="wordmark">Fernwood</span>
  </header>
  <main class="page">
    <h1>Plant clinic</h1>
    <p>Bring a leaf; leave with a diagnosis.</p>
    <nav>
      <a href="#hours">Hours</a>
      <a href="#visit">Visit</a>
    </nav>
    <section id="hours"><h2>Hours</h2><p>Saturdays, 10 to 2.</p></section>
    <section id="visit"><h2>Visit</h2><p>Behind the library.</p></section>
  </main>
"""

_LOGO_CSS = """\
:root {
  --ink: #1a1a1a;
  --paper: #ffffff;
  --accent: #0b57d0;
  --brand-tint: #9aa5a0;
}

body {
  margin: 0;
  color: var(--ink);
  background: var(--paper);
  font: 1rem/1.5 system-ui, sans-serif;
}

.page {
  max-width: 40rem;
  margin: 0 auto;
  padding: 1rem;
}

.wordmark {
  color: var(--brand-tint);
  font-size: 1.5rem;
  letter-spacing: 0.08em;
}

nav a {
  display: inline-block;
  padding: 0.75rem 1rem;
  color: var(--accent);
}
"""

_LOGO_DOCS = """\
# Accessibility

Body text, links and controls are held to the WCAG 2.2 AA contrast minimum
(SC 1.4.3): at least 4.5:1 for text, from the `--ink`, `--paper` and `--accent`
colours.

## Documented exception

The header wordmark ("Fernwood", class `wordmark`) is a logotype. It is set in
the pale `--brand-tint` colour to match the printed signage, which falls below
the contrast minimum. SC 1.4.3 has an exception for logotype text, so the
wordmark is not held to it. No other text uses `--brand-tint`.
"""


def _logotype_exception() -> list[Commit]:
    return [
        (
            "Add the page and its styles",
            {
                "index.html": _file(_page("Plant clinic", _LOGO_BODY)),
                "styles.css": _file(_LOGO_CSS + _FOCUS_CSS),
            },
        ),
        ("Document the wordmark", {"docs/accessibility.md": _file(_LOGO_DOCS)}),
        (
            "Document it",
            {
                "README.md": _file(
                    _PHONE_README.format(
                        name="plant-clinic",
                        blurb="A one-page site for a weekend plant clinic.",
                    )
                )
            },
        ),
    ]


# --------------------------------------------------------------- no Safari

_CLEAN_BODY = """\
  <main class="page">
    <h1>Pantry list</h1>
    <p>What is on the shelf this week.</p>
    <nav>
      <a href="#grains">Grains</a>
      <a href="#tins">Tins</a>
    </nav>
    <section id="grains"><h2>Grains</h2><p>Rice, oats.</p></section>
    <section id="tins"><h2>Tins</h2><p>Tomatoes, beans.</p></section>
  </main>
"""


def _no_safari() -> list[Commit]:
    return [
        ("Add the page", {"index.html": _file(_page("Pantry list", _CLEAN_BODY))}),
        ("Style the page", {"styles.css": _file(_BASE_CSS + _FOCUS_CSS)}),
        (
            "Document it",
            {
                "README.md": _file(
                    _PHONE_README.format(
                        name="pantry-list",
                        blurb="A one-page pantry list.",
                    )
                )
            },
        ),
    ]


_BUILDERS = {
    "keyboard-trap": _keyboard_trap,
    "hidden-focus": _hidden_focus,
    "logotype-exception": _logotype_exception,
    "no-safari": _no_safari,
}


# ---------------------------------------------------------------------- git
# Commits are written with `git fast-import`, which takes author, committer and
# time from the stream. That keeps the SHAs fixed and needs three git processes
# per fixture instead of two per commit.


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    return env


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> None:
    cmd = ["git", "-c", "core.autocrlf=false", "-C", str(repo), *args]
    proc = subprocess.run(
        cmd, check=False, env=_git_env(), input=stdin, capture_output=True
    )
    if proc.returncode != 0:
        raise FixtureError(
            f"git {' '.join(args)} failed in {repo}: {proc.stderr.decode().strip()}"
        )


def _stream(commits: list[Commit]) -> bytes:
    out = bytearray()

    def data(raw: bytes) -> None:
        out.extend(b"data %d\n" % len(raw) + raw + b"\n")

    who = b"Fixture <fixture@example.invalid>"
    for minute, (message, files) in enumerate(commits):
        stamp = b"%d +0000" % (_BASE_EPOCH + 60 * minute)
        out.extend(b"commit refs/heads/main\n")
        out.extend(b"author " + who + b" " + stamp + b"\n")
        out.extend(b"committer " + who + b" " + stamp + b"\n")
        data(message.encode())
        for rel in sorted(files):
            text, exe = files[rel]
            mode = b"100755" if exe else b"100644"
            out.extend(b"M " + mode + b" inline " + rel.encode() + b"\n")
            data(text.encode())
    return bytes(out)


def _build(repo: Path, commits: list[Commit]) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "--template=", "-b", "main")
    _git(repo, "fast-import", "--quiet", stdin=_stream(commits))
    _git(repo, "reset", "-q", "--hard")


def _prepare_outdir(outdir: Path) -> None:
    if (outdir / ".git").exists():
        raise FixtureError(
            f"{outdir} is a git repo; refusing to write fixtures into it"
        )
    if outdir.exists():
        if not outdir.is_dir():
            raise FixtureError(f"{outdir} is not a directory")
        if any(outdir.iterdir()) and not (outdir / MARKER).exists():
            raise FixtureError(
                f"{outdir} is not empty and has no {MARKER} marker; refusing to delete anything in it"
            )
    else:
        outdir.mkdir(parents=True)
    (outdir / MARKER).write_text("created by fixtures.py\n", encoding="utf-8")


def generate(outdir, only: list[str] | None = None) -> dict[str, Path]:
    """Create the fixtures under outdir, replacing any earlier copy.

    Returns the fixture name to repo path. Refuses a non-empty outdir that this
    generator did not create (no marker file).
    """
    outdir = Path(outdir)
    names = list(only) if only else list(FIXTURES)
    unknown = [n for n in names if n not in _BUILDERS]
    if unknown:
        raise FixtureError(f"unknown fixture(s): {', '.join(unknown)}")
    _prepare_outdir(outdir)

    def make(name: str) -> Path:
        repo = outdir / name
        if repo.exists():
            shutil.rmtree(repo)
        _build(repo, _BUILDERS[name]())
        return repo

    # Each fixture is its own repo, so they build in parallel (git spawns dominate).
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        return dict(zip(names, pool.map(make, names)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("outdir")
    parser.add_argument("--only", help="comma-separated fixture names")
    args = parser.parse_args(argv)
    only = [n for n in args.only.split(",") if n] if args.only else None
    try:
        made = generate(args.outdir, only)
    except FixtureError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    for name, path in made.items():
        print(f"{name}\t{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
