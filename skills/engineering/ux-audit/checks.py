"""Deterministic checks of the ux-audit playbook.

Standard library only. Reads JSON and Markdown the model hands it; never opens a
browser, a device or the audited repo, and writes nothing. The judgements that
need eyes (is this focus ring visible, does this flow recover from an error) are
prose in playbook.md; the rules that must not drift between runs are here:

- `platform_handling`: the per-platform WCAG default (automated, manual-required
  or not-applicable) for a success criterion.
- `decide`: one check's status and reason from its evidence. Automation alone
  never yields a pass, and a Chromium result never stands in for a real-device
  row.
- `device_plan`: whether the real-device rows run, from the one question the
  playbook asks per run, and what a skipped row reports.
- `run_state`, `area_verdict`: roll-ups, one verdict per area. A gap is never rolled up into "ready".
  `evaluate` also prints each area's `planned_methods`, `primary_methods` and
  `skipped_methods`, from the catalogue in code plus the rows given (a floor check
  with no row is planned and skipped), and a pass verdict with more than half of
  them skipped, or every primary one, is `not_assessed`.
- `finding_class`, `validate_finding`: objective findings name a WCAG 2.2
  success criterion and level; heuristic findings never pose as one.
- `conformance_claims`: the string test for a report.

Check status and run state use the audit vocabulary (shared/status.py, the
bundled shared/audit/status.py, loaded by `load_helper` from
${CLAUDE_SKILL_DIR}/shared, this folder's `shared/` when the variable is unset).
A missing helper stops the script naming it.

Run: python3 checks.py evaluate FILE   # rows -> statuses, run state, verdict
     python3 checks.py findings FILE   # findings.json -> problems
     python3 checks.py report FILE     # Markdown report -> conformance claims
Each prints one JSON document. `evaluate` reads
{"checks": [{"check_id", "evidence", "defect", "missing"?, "error"?, "criterion"?,
 "applicable"?: false with "reason"}], "device_answer", "attended", "findings"?};
`findings` and `report` exit 1 when they list a problem.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, cast

DOMAIN = "ux"
WCAG_SOURCE = "https://www.w3.org/TR/WCAG22/"
WCAG_VERSION = "2.2"

REAL_DEVICE_REASON = "Needs real-device check"
MANUAL_REASON = "Needs manual check"

AUTOMATED = ("axe", "probe")
JUDGED = ("static", "manual-review", "real-device")
# A pass needs one of these behind it: a person's review or the device itself.
PASS_NEEDS = ("manual-review", "real-device")

# What a run that skipped the real-device rows says to do later. No Simulator:
# it is used only when the owner asks.
LATER_STEPS = (
    "Ask the owner to be present with the iPhone ready.",
    (
        "Run the real-Safari checks on the iPhone through the mobile-safari skill, "
        "under its safety rules."
    ),
    "Release the iPhone at the end of the run.",
)

# Conformance level of every WCAG 2.2 success criterion at level A or AA (31 A and
# 24 AA; 2.2 dropped 4.1.1 Parsing, so it is not here). Level AAA is out of scope.
# The playbook re-reads each against the source on every run.
LEVELS = {
    "1.1.1": "A",
    "1.2.1": "A",
    "1.2.2": "A",
    "1.2.3": "A",
    "1.2.4": "AA",
    "1.2.5": "AA",
    "1.3.1": "A",
    "1.3.2": "A",
    "1.3.3": "A",
    "1.3.4": "AA",
    "1.3.5": "AA",
    "1.4.1": "A",
    "1.4.2": "A",
    "1.4.3": "AA",
    "1.4.4": "AA",
    "1.4.5": "AA",
    "1.4.10": "AA",
    "1.4.11": "AA",
    "1.4.12": "AA",
    "1.4.13": "AA",
    "2.1.1": "A",
    "2.1.2": "A",
    "2.1.4": "A",
    "2.2.1": "A",
    "2.2.2": "A",
    "2.3.1": "A",
    "2.4.1": "A",
    "2.4.2": "A",
    "2.4.3": "A",
    "2.4.4": "A",
    "2.4.5": "AA",
    "2.4.6": "AA",
    "2.4.7": "AA",
    "2.4.11": "AA",
    "2.5.1": "A",
    "2.5.2": "A",
    "2.5.3": "A",
    "2.5.4": "A",
    "2.5.7": "AA",
    "2.5.8": "AA",
    "3.1.1": "A",
    "3.1.2": "AA",
    "3.2.1": "A",
    "3.2.2": "A",
    "3.2.3": "AA",
    "3.2.4": "AA",
    "3.2.6": "A",
    "3.3.1": "A",
    "3.3.2": "A",
    "3.3.3": "AA",
    "3.3.4": "AA",
    "3.3.7": "A",
    "3.3.8": "AA",
    "4.1.2": "A",
    "4.1.3": "AA",
}

# Web: what the probe or axe can decide, and what only a person can.
WEB_AUTOMATED = ("1.1.1", "1.4.3", "2.1.2", "2.5.8", "4.1.2")
WEB_MANUAL = (
    "2.4.7",
    "2.4.11",
    "1.4.10",
    "1.4.12",
    "reading order",
    "3.3.x",
    "4.1.3",
)

AUTOMATED_METHOD = "automated"
MANUAL_METHOD = "manual-required"
REAL_DEVICE_METHOD = "real-device"
NOT_APPLICABLE = "not-applicable"

# The accessibility checks: id -> (criterion, method). Real-device rows repeat a
# manual-required criterion in real Safari.
ACCESSIBILITY_CHECKS = {
    "contrast-minimum": ("1.4.3", AUTOMATED_METHOD),
    "no-keyboard-trap": ("2.1.2", AUTOMATED_METHOD),
    "focus-visible": ("2.4.7", MANUAL_METHOD),
    "focus-visible-real-device": ("2.4.7", REAL_DEVICE_METHOD),
    "reflow": ("1.4.10", MANUAL_METHOD),
    "reflow-real-device": ("1.4.10", REAL_DEVICE_METHOD),
}
# Heuristic checks (usability and visual design) have no criterion. Their ids
# carry one of these prefixes.
HEURISTIC_PREFIXES = ("usability-", "visual-")
# The heuristic checks the playbook names, by area: the floor of planned methods
# for usability and for visual design (content-branding), like ACCESSIBILITY_CHECKS
# for accessibility. A check beyond a floor counts when a row is given for it.
HEURISTIC_CHECKS = (
    "usability-task-flow",
    "usability-system-status",
    "usability-error-recovery",
    "visual-hierarchy",
    "visual-consistency",
)
NOTHING_PLANNED_REASON = "No check applies: every check was not applicable"
# A heuristic row passes or fails only on a read of the source or a judgement.
HEURISTIC_EVIDENCE = ("static", "manual-review")

OBJECTIVE = "objective"
HEURISTIC = "heuristic"

# Phrases that read as a conformance statement. An audit samples checks on a
# page; it never says the page conforms.
_CLAIM = re.compile(
    r"\b(?:non-)?\w{0,20}?(?:complian|conform|complies|comply)\w*"
    r"|\b(?:meets?|met|passe[sd]|passing|satisf(?:y|ies|ied)|fulfil(?:s|led)?"
    r"|achieve[sd]?)\b(?:[^.\n]|\.\d){0,200}?\bwcag"
    # ... unless a parenthesised WCAG reference names one criterion ("Target
    # size: met (WCAG 2.2 SC 2.5.8, level AA)" is one check's status).
    r"(?!(?<=\(wcag)\s*[\d.]+\s+SC\s*\d)"
    # A verdict after "WCAG", anywhere in the same sentence ("WCAG 2.2 AA:
    # passed"), not after a criterion ("WCAG 2.2 SC 2.4.7 ...: pass").
    r"|\bwcag(?:(?!\bSC\b)(?:[^.\n]|\.\d)){0,200}?"
    r"\b(?:pass(?:es|ed)?|met|compliant|conformant|satisf(?:y|ies|ied)"
    r"|fulfil(?:s|led)?|achieved?)\b",
    re.IGNORECASE,
)
# One check's status, read as a pair: a verdict bound to one WCAG anchor. A base
# `_CLAIM` match is dropped only when both its verdict and its anchor are bound by
# a form below (see `conformance_claims`). Whitespace is `[ \t]{0,3}` throughout: an
# unbounded `\s*` backtracks quadratically on a long run of spaces.
_VERDICT = r"(?:meets?|met|pass(?:e[sd]|ing)?|satisf(?:y|ies|ied)|fulfil(?:s|led)?|achieve[sd]?)"
_W = r"[ \t]{0,3}"
_LEVEL = r"(?:level[ \t]{1,3})?A{1,3}\b"
# One criterion: "WCAG 1.4.3", "WCAG 2.2 SC 2.5.8". Not a range or a list.
_CITE = rf"(?P<w>wcag)(?:{_W}2\.[012])?(?:[ \t]{{1,3}}SC)?[ \t]{{1,3}}[1-4]\.\d\.\d{{1,2}}(?![\d.]*\d)"
_IN_BRACKET = rf"\({_W}{_CITE}(?:,?[ \t]{{1,3}}{_LEVEL})?{_W}\)"
# A form starts at a line start (after a bullet), after `: ; |`, or after a sentence end.
_OPEN = rf"(?:^{_W}(?:[-*][ \t]{{1,3}})?|[:;|]{_W}|[.!?][ \t]{{1,3}})"
_END = rf"(?={_W}(?:[.;,)|]|$))"
_STATUS_FORMS = (
    # "met (WCAG 1.4.3)"
    (
        "status-then-bracket",
        re.compile(
            rf"{_OPEN}(?P<v>{_VERDICT}){_W}{_IN_BRACKET}", re.IGNORECASE | re.MULTILINE
        ),
    ),
    # "Contrast (WCAG 1.4.3): passed"
    (
        "bracket-then-status",
        re.compile(
            rf"{_IN_BRACKET}{_W}:{_W}(?P<v>{_VERDICT})\b{_END}",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
    # "WCAG 2.4.7 (level AA): pass."
    (
        "label-then-status",
        re.compile(
            rf"{_OPEN}{_CITE}(?:{_W}\({_W}{_LEVEL}{_W}\)|,?[ \t]{{1,3}}{_LEVEL})?"
            rf"{_W}:{_W}(?P<v>{_VERDICT})\b{_END}",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
)
# A form is ignored when its label (the clause up to it) speaks for the whole
# page: "All criteria: met (WCAG 1.4.3)", "The page: passed (WCAG 1.4.3)".
_WHOLE_LABEL = re.compile(
    r"\b(?:all|every|each|everything|overall|entire|whole)\b"
    r"|^(?:(?:the|this|our)[ \t]+)?(?:page|site|website|app|application|product)$",
    re.IGNORECASE,
)
# What the audit says about itself: that it makes no conformance claim. Masked
# before the search, so a report can state its own limit.
_DISCLAIMER = re.compile(
    r"\b(?:no|not\s+an?|never\s+an?|without\s+an?)\s+(?:wcag(?:\s+[\d.]+)?(?:\s+a{1,3})?\s+)?"
    r"(?:conformance|compliance)\s+(?:claims?|statements?|assertions?)\b"
    r"|\b(?:conformance|compliance)\b(?:\s+\w+){0,3}\s+(?:is|are|was|were)\s+not\s+"
    r"(?:claimed|asserted|stated|made)\b"
    r"|\b(?:does|do|did)\s+not\s+(?:claim|assert|state)\s+(?:wcag(?:\s+[\d.]+)?(?:\s+a{1,3})?\s+)?"
    r"(?:conformance|compliance)\b",
    re.IGNORECASE,
)
_GAP_STATUSES = ("not-assessed", "error", "blocked")
_SLUG = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
_REVISION = re.compile(rf"^WCAG {re.escape(WCAG_VERSION)}\b")
_SC_ID = re.compile(r"\bSC (\d\.\d\.\d+)\b")
# Anything in a heuristic finding that reads as WCAG: the word in any form
# ("WCAG", "wcag22"), a success criterion, a criterion id, a conformance level,
# or a W3C standards or WAI URL. Searched case-insensitively in every free-text
# field, so a heuristic finding cannot pose as a criterion.
_WCAG_TEXT = re.compile(
    r"wcag|success\s+criteri|\bSC\s*\d|\b\d\.\d\.\d+\b|\blevel\s+a{1,3}\b"
    r"|w3\.org/(?:wai|tr)\b",
    re.IGNORECASE,
)

# The three assessments, and the area each reports under.
AREAS = ("accessibility", "usability", "content-branding")
# The checks whose skip stops an area holding a pass verdict, set here and never
# by a report's rows. Usability and content-branding have only heuristic checks, so
# every planned one is primary.
PRIMARY_OF: dict[str, tuple[str, ...]] = {
    "accessibility": ("contrast-minimum", "no-keyboard-trap"),
    "usability": (),
    "content-branding": (),
}


class HelperNotFound(Exception):
    """A bundled helper is missing from ${CLAUDE_SKILL_DIR}/shared."""


def load_helper(name: str, skill_dir: str | None = None) -> ModuleType:
    """Load shared/<name> from ${CLAUDE_SKILL_DIR}/shared, by path.

    Never ${CLAUDE_PLUGIN_ROOT} and never the checkout's shared/audit: a per-skill
    install carries only its own folder.
    """
    base = (
        skill_dir
        or os.environ.get("CLAUDE_SKILL_DIR")
        or str(Path(__file__).resolve().parent)
    )
    path = Path(base) / "shared" / name
    if not path.is_file():
        raise HelperNotFound(
            f"helper {name} not found in ${{CLAUDE_SKILL_DIR}}/shared ({path.parent}); "
            "run scripts/build-audit-bundles.py"
        )
    spec = importlib.util.spec_from_file_location(f"ux_audit_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise HelperNotFound(f"helper {name} cannot be loaded from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        cast(SourceFileLoader, spec.loader).exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


_status = load_helper("status.py")
PASS = _status.PASS
FAIL = _status.FAIL
NOT_ASSESSED = _status.NOT_ASSESSED
ERROR = _status.ERROR
_coverage = load_helper("coverage.py")
NO_ROW_REASON: str = _coverage.NO_ROW_REASON


# ------------------------------------------------------------------ platforms


def platform_handling(platform: str, criterion: str, injects_ui: bool = False) -> str:
    """How a success criterion is handled on a platform.

    Returns `automated` (the probe or axe can decide it, a person still confirms
    a pass), `manual-required` (only a person can) or `not-applicable`. Web
    follows the table above; a criterion the table does not name is
    manual-required, since automation alone never yields a pass. A userscript is
    not-applicable unless it injects visible UI, then the web rules apply to that
    UI. Native is all manual-required.
    """
    if platform == "web":
        key = "3.3.x" if criterion.startswith("3.3.") else criterion
        return AUTOMATED_METHOD if key in WEB_AUTOMATED else MANUAL_METHOD
    if platform == "userscript":
        if not injects_ui:
            return NOT_APPLICABLE
        return platform_handling("web", criterion)
    if platform == "native":
        return MANUAL_METHOD
    raise ValueError(
        f"unknown platform {platform!r}: expected web, userscript or native"
    )


# ------------------------------------------------------------------- statuses


def check_spec(
    check_id: str, criterion: str | None = None
) -> tuple[str, str | None, str]:
    """(class, criterion, method) of a check.

    The catalog checks carry their own criterion. Any other objective check names
    its WCAG 2.2 criterion explicitly (it must be one in `LEVELS`) and gets the
    web method for it; an id ending `-real-device` is a real-device row.
    Heuristic ids (`usability-*`, `visual-*`) have no criterion and are judged.
    An id that is malformed, or neither catalogued, heuristic nor tied to a known
    criterion, raises ValueError.
    """
    if check_id in ACCESSIBILITY_CHECKS:
        known, method = ACCESSIBILITY_CHECKS[check_id]
        if criterion not in (None, known):
            raise ValueError(f"{check_id} is SC {known}, not SC {criterion}")
        return OBJECTIVE, known, method
    if not _SLUG.match(check_id):
        raise ValueError(f"malformed ux check id {check_id!r}")
    if check_id.startswith(HEURISTIC_PREFIXES):
        if criterion is not None:
            raise ValueError(f"{check_id} is a heuristic check and has no criterion")
        return HEURISTIC, None, MANUAL_METHOD
    if criterion in LEVELS:
        method = (
            REAL_DEVICE_METHOD
            if check_id.endswith("-real-device")
            else platform_handling("web", criterion)
        )
        return OBJECTIVE, criterion, method
    raise ValueError(
        f"unknown ux check id {check_id!r}: an objective check names a WCAG "
        f"{WCAG_VERSION} criterion"
    )


def area_of(check_id: str) -> str:
    """The area a check reports under."""
    if check_id.startswith("usability-"):
        return "usability"
    if check_id.startswith("visual-"):
        return "content-branding"
    return "accessibility"


def decide(
    check_id: str,
    evidence: Iterable[str],
    defect: bool,
    missing: str | None = None,
    criterion: str | None = None,
    error: str | None = None,
) -> tuple[str, str | None]:
    """One check's (status, reason) from its evidence.

    `evidence` lists the kinds behind the row (axe, probe, static, manual-review,
    real-device); `defect` is whether the evidence shows the criterion failing.
    `missing` is the reason for a row whose tool never ran (for example no probe);
    it defaults to the manual-check reason. `error` is the message of a tool that
    ran and failed (a navigation error, a crash, output that would not parse): the
    row is `error` with that message, never a pass, unless a defect already shows
    in the evidence. `criterion` is the WCAG criterion of a
    check outside the catalog (see `check_spec`). Heuristic checks are judged
    only: no automated evidence clears them.

    - A real-device row rests on the device: without `real-device` evidence it is
      Not assessed, whatever Chromium showed.
    - Any other row with a defect and some evidence is `fail`.
    - A heuristic row (usability, visual) needs `static` or `manual-review`
      evidence either way; with only automated evidence it is Not assessed.
    - Otherwise a pass needs a manual review (or the device) behind it. Automated
      evidence alone, or static reading alone, is Not assessed.
    """
    method = check_spec(check_id, criterion)[2]
    kinds = list(evidence)
    unknown = [k for k in kinds if k not in AUTOMATED + JUDGED]
    if unknown:
        raise ValueError(f"unknown evidence kind(s): {', '.join(unknown)}")
    if error is not None and not str(error).strip():
        raise ValueError(f"{check_id}: an error row needs the tool's message")
    if error is not None and not defect:
        return ERROR, str(error)
    if method == REAL_DEVICE_METHOD:
        if "real-device" not in kinds:
            return NOT_ASSESSED, REAL_DEVICE_REASON
        return (FAIL, None) if defect else (PASS, None)
    if defect and not kinds:
        raise ValueError(f"{check_id}: a defect with no evidence behind it")
    if check_spec(check_id, criterion)[0] == HEURISTIC and not set(kinds) & set(
        HEURISTIC_EVIDENCE
    ):
        # Judged, never automated: a probe or axe result decides nothing here.
        return NOT_ASSESSED, missing or MANUAL_REASON
    if defect:
        return FAIL, None
    if set(kinds) & set(PASS_NEEDS):
        return PASS, None
    return NOT_ASSESSED, missing or MANUAL_REASON


def run_state(statuses: Iterable[str]) -> str:
    """`partial` when any check could not be decided, else `complete`."""
    return (
        "partial"
        if any(_status.validate_check_status(s) in _GAP_STATUSES for s in statuses)
        else "complete"
    )


def floor_checks(area: str) -> list[str]:
    """The checks an area plans for whatever rows a run gives: the catalogue's
    accessibility checks, or the heuristic checks of that area."""
    if area == "accessibility":
        return list(ACCESSIBILITY_CHECKS)
    return [c for c in HEURISTIC_CHECKS if area_of(c) == area]


def area_verdict(
    severities: Sequence[str],
    gap_reasons: Sequence[str],
    failures: int = 0,
    planned: Sequence[str] | None = None,
    skipped: Sequence[Mapping[str, str]] = (),
    *,
    primary: Sequence[str],
) -> tuple[str, str | None]:
    """An area's (verdict, not_assessed_reason).

    Order, worst first: a blocker is `not_ready`; a high or med finding, or any
    failed check (`failures`, with or without a finding yet), is
    `ready_with_fixes`; a gap (a check nobody could run) is `not_assessed` with
    the first gap's reason; only then does a low finding or nothing at all give
    `ready`. A gap or a failed check therefore always outranks a low finding, and
    a failed check never leaves an area `ready`.

    `planned` and `skipped` are the area's coverage lists. A `ready` or
    `ready_with_fixes` verdict with more than half of the planned methods skipped
    becomes `not_assessed` with the count in its reason (`status.settle_verdict`),
    and so does one with every `primary` method skipped (see `PRIMARY_OF`),
    and a `ready` verdict with nothing planned (every row not applicable) is
    `not_assessed` too; `not_ready` is never downgraded.
    """
    return _coverage.area_verdict(
        severities,
        gap_reasons,
        failures,
        planned,
        skipped,
        NOTHING_PLANNED_REASON,
        primary,
    )


# ---------------------------------------------------------------- real device


def device_plan(answer: str | None, attended: bool) -> dict[str, Any]:
    """Whether the real-device rows run, from the one question asked per run.

    The question: is the owner present and the iPhone ready? Only a yes in an
    attended run runs them. No, no answer, an unattended run and an orchestrated
    run (which cannot ask) all skip them: Not assessed, reason "Needs real-device
    check", with the steps to run later.
    """
    if answer not in (None, "yes", "no"):
        raise ValueError(f"unknown answer {answer!r}: expected yes, no or None")
    if attended and answer == "yes":
        return {"run": True, "reason": None, "later_steps": []}
    return {
        "run": False,
        "reason": REAL_DEVICE_REASON,
        "later_steps": list(LATER_STEPS),
    }


# ------------------------------------------------------------------- findings


def finding_class(check_id: str, criterion: str | None = None) -> str:
    """`objective` for a WCAG criterion check, `heuristic` for usability or visual.

    The v2 findings schema fixes `kind` to quality, process or unknown, so the
    class is carried by the check id (an objective id outside the catalog also
    names its criterion).
    """
    return check_spec(check_id, criterion)[0]


def revision_criterion(revision: str) -> str | None:
    """The success criterion a rule-source revision names.

    A revision starts with `WCAG 2.2` and may record the edition read (ADR 0045),
    e.g. `WCAG 2.2 (2024-12-12) SC 2.5.8`; it must name exactly one criterion.
    """
    if not _REVISION.match(revision):
        return None
    ids = _SC_ID.findall(revision)
    return ids[0] if len(ids) == 1 else None


def _blank(text: str, spans: Iterable[tuple[int, int]]) -> str:
    """`text` with each span replaced by spaces, so every offset is unchanged."""
    chars = list(text)
    for begin, end in spans:
        chars[begin:end] = " " * (end - begin)
    return "".join(chars)


def _label(text: str, end: int) -> str:
    """The clause that labels a status: from the last sentence break up to `end`."""
    start = max(text.rfind(c, 0, end) for c in ".;!?|\n") + 1
    return text[start:end].strip(" \t:(-*")


def conformance_claims(text: str) -> list[str]:
    """Every phrase in `text` that reads as a conformance claim.

    A statement that the audit itself makes no such claim is not one; a negative
    judgement of the page ("not compliant", "non-conformant") still is. A
    criterion's own status ("met (WCAG 1.4.3)") is not: `_STATUS_FORMS` bind its
    verdict and its WCAG anchor, and a base match is dropped only when it uses
    a bound verdict and a bound anchor. Blanking only removes matches, so the
    result is always a subset of what `_CLAIM` alone finds.
    """
    masked = _DISCLAIMER.sub(" ", text)
    verdicts: list[tuple[int, int]] = []
    anchors: list[tuple[int, int]] = []
    for _, form in _STATUS_FORMS:
        for m in form.finditer(masked):
            if _WHOLE_LABEL.search(_label(masked, min(m.start("v"), m.start("w")))):
                continue
            verdicts.append(m.span("v"))
            anchors.append(m.span("w"))
    views = (
        (masked,)
        if not verdicts
        else (_blank(masked, verdicts), _blank(masked, anchors))
    )
    spans = sorted({m.span() for view in views for m in _CLAIM.finditer(view)})
    found: list[str] = []
    reached = 0
    for begin, end in spans:
        if begin >= reached:  # leftmost match first; skip one inside it
            found.append(masked[begin:end])
            reached = end
    return found


def _free_text(finding: Mapping[str, Any]) -> list[str]:
    """Every free-text field of a finding that can carry a citation."""
    source = finding.get("rule_source") or {}
    proof = finding.get("proof") or {}
    parts: list[Any] = [
        finding.get("claim"),
        finding.get("fix"),
        *(finding.get("limitations") or []),
        proof.get("detail"),
        *(e.get("ref") for e in finding.get("evidence") or []),
        source.get("source"),
        source.get("revision"),
    ]
    return [str(p) for p in parts if p]


def validate_finding(finding: Mapping[str, Any]) -> list[str]:
    """Problems with one ux finding beyond the v2 schema; empty when sound."""
    problems: list[str] = []
    fid = finding.get("id", "?")
    check_id = str(finding.get("check_id", ""))
    if finding.get("domain") != DOMAIN:
        problems.append(f"{fid}: domain is not {DOMAIN!r}")
    evidence = finding.get("evidence") or []
    if (
        evidence
        and finding.get("key") != f"{DOMAIN}:{check_id}:{evidence[0].get('ref')}"
    ):
        problems.append(f"{fid}: key is not ux:<check_id>:<first evidence ref>")
    claim = str(finding.get("claim", ""))
    source = finding.get("rule_source") or {}
    revision = str(source.get("revision") or "")
    # A check outside the catalog names its criterion in the rule source.
    claimed = (
        None
        if check_id.startswith(HEURISTIC_PREFIXES)
        else revision_criterion(revision)
    )
    try:
        klass, criterion, _ = check_spec(check_id, claimed)
    except ValueError as err:
        return problems + [f"{fid}: {err}"]
    if klass == OBJECTIVE:
        assert criterion is not None
        level = LEVELS[criterion]
        # Match the id on boundaries: SC 2.1.21 is not SC 2.1.2.
        cites = re.search(rf"\bSC {re.escape(criterion)}(?!\d|\.\d)", claim)
        if not cites or f"(level {level})" not in claim:
            problems.append(
                f"{fid}: claim lacks 'SC {criterion}' and '(level {level})'"
            )
        if (
            str(source.get("source") or "").rstrip("/").lower()
            != WCAG_SOURCE.rstrip("/").lower()
            or revision_criterion(revision) != criterion
        ):
            problems.append(
                f"{fid}: rule_source is not {WCAG_SOURCE} with a WCAG {WCAG_VERSION} "
                f"revision naming SC {criterion}"
            )
    else:
        cited = any(_WCAG_TEXT.search(t) for t in _free_text(finding))
        if cited:
            problems.append(f"{fid}: a heuristic finding cites a WCAG criterion")
        if finding.get("confidence") not in ("medium", "low"):
            problems.append(f"{fid}: a heuristic finding has confidence above medium")
    text = " ".join(
        [
            claim,
            str(finding.get("fix", "")),
            *map(str, finding.get("limitations") or []),
        ]
    )
    for phrase in conformance_claims(text):
        problems.append(f"{fid}: conformance claim {phrase!r}")
    return problems


# ------------------------------------------------------------------------ CLI


def evaluate(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Statuses, run state and a verdict per area for a run's rows.

    A row is {"check_id", "evidence", "defect", "missing"?, "error"?, "criterion"?}:
    `missing` is the reason for a tool that never ran (not-assessed), `error` the
    message of a tool that ran and failed (status `error`); `criterion` is for an
    objective check outside the catalog. `"applicable": false` with a `reason`
    marks a check the surface does not have (status `not-applicable`); a defect or
    a missing reason there is an error. Each area
    (accessibility, usability, content-branding) gets its own verdict from its own
    findings and gaps, and appears when it has a row or a finding.

    An area that appears also plans its floor checks (`floor_checks`): one with no
    row is added as `not-assessed` ("Needs evidence: no row reported"), a gap like
    any other. `coverage` gives each area's `planned_methods` (every check that
    applies) and `skipped_methods` (each planned check with no pass or fail).
    """
    plan = device_plan(doc.get("device_answer"), bool(doc.get("attended")))
    rows = []
    for row in doc.get("checks", []):
        evidence = list(row.get("evidence", []))
        if not plan["run"]:
            # No device this run: nothing it shows can be used, and no reviewer
            # means no manual review either.
            evidence = [k for k in evidence if k != "real-device"]
        if not doc.get("attended"):
            evidence = [k for k in evidence if k != "manual-review"]
        if row.get("applicable", True) is False:
            check_spec(row["check_id"], row.get("criterion"))
            if row.get("defect"):
                raise ValueError(
                    f"{row['check_id']}: a defect on a check that does not apply"
                )
            if not str(row.get("reason") or "").strip():
                raise ValueError(
                    f"{row['check_id']}: a not-applicable row needs its reason"
                )
            status, reason = NOT_APPLICABLE, str(row["reason"])
        else:
            status, reason = decide(
                row["check_id"],
                evidence,
                bool(row.get("defect")),
                row.get("missing"),
                row.get("criterion"),
                row.get("error"),
            )
        rows.append(
            {
                "check_id": row["check_id"],
                "area": area_of(row["check_id"]),
                "status": status,
                "reason": reason,
                "evidence": evidence,
            }
        )
    findings = doc.get("findings", [])
    # An area that appears plans its floor checks. One with no row is a
    # `not-assessed` row, the same as one reported that way: planned and skipped,
    # a gap in the verdict and a `partial` run. Leaving a row out never scores
    # better than reporting it.
    for area in AREAS:
        if not any(r["area"] == area for r in rows) and not any(
            area_of(f["check_id"]) == area for f in findings
        ):
            continue
        given = {r["check_id"] for r in rows if r["area"] == area}
        rows.extend(
            {
                "check_id": c,
                "area": area,
                "status": NOT_ASSESSED,
                "reason": NO_ROW_REASON,
                "evidence": [],
            }
            for c in _coverage.missing_ids(floor_checks(area), given)
        )
    areas: dict[str, dict[str, Any]] = {}
    coverage: dict[str, dict[str, Any]] = {}
    state = run_state(r["status"] for r in rows)
    for area in AREAS:
        mine = [r for r in rows if r["area"] == area]
        severities = [f["severity"] for f in findings if area_of(f["check_id"]) == area]
        if not mine and not severities:
            continue
        found = {f["check_id"] for f in findings}
        failed = [r["check_id"] for r in mine if r["status"] == FAIL]
        unmatched = [c for c in failed if c not in found]
        planned, skipped = _status.method_coverage(
            (r["check_id"], r["status"], r["reason"]) for r in mine
        )
        primary = _coverage.primary_methods(PRIMARY_OF[area], planned)
        verdict, why = area_verdict(
            severities,
            [r["reason"] for r in mine if r["status"] in _GAP_STATUSES],
            len(failed),
            planned,
            skipped,
            primary=primary,
        )
        areas[area] = {
            "verdict": verdict,
            "not_assessed_reason": why,
            "unmatched_failures": unmatched,
        }
        coverage[area] = {
            "planned_methods": planned,
            "primary_methods": primary,
            "skipped_methods": skipped,
        }
    return {
        "run_state": state,
        "checks": rows,
        "areas": areas,
        "coverage": coverage,
        "device": plan,
    }


def _load(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("evaluate", "findings", "report"):
        sub.add_parser(name).add_argument("file")
    args = parser.parse_args(argv)
    if args.command == "evaluate":
        print(json.dumps(evaluate(_load(args.file)), indent=2))
        return 0
    if args.command == "findings":
        doc = _load(args.file)
        problems = [p for f in doc.get("findings", []) for p in validate_finding(f)]
        print(json.dumps({"problems": problems}, indent=2))
        return 1 if problems else 0
    claims = conformance_claims(Path(args.file).read_text(encoding="utf-8"))
    print(json.dumps({"conformance_claims": claims}, indent=2))
    return 1 if claims else 0


if __name__ == "__main__":
    sys.exit(main())
