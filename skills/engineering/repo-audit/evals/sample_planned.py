"""The sample's coverage rows as a current module prints them, for the strict gate.

`sample-findings.json` is a 1.x document: it has no `planned_methods` or
`primary_methods`, and
`shared/audit/migrate_findings.test.py` relies on that. A v2 copy of it that is to
pass `aggregate.py write` (which runs `verdict_problems(require_planned=True)`)
needs the lists a module prints, so a test calls `with_planned_methods` on its
migrated copy. The ids are each area's catalogue in the module that owns it
(`evals.test.py` ties them to the modules' `checks.py`). `code-quality` and
`privacy` are rated in the sample but no module writes a row for them, so they
plan only `read`; they stay because each holds a pass verdict. A method the
orchestrator adds to `skipped_methods` (the go-public reason, the benchmark) is
planned too.

Standard library only.
"""

from __future__ import annotations

import copy
from typing import Any

ARCHITECTURE = [
    "boundary-crossing",
    "change-coupling",
    "dependency-direction",
    "failure-isolation",
    "import-cycle",
    "pass-through-layer",
    "state-ownership",
    "test-seam",
]

# infra-audit plans every check it has and judges thirteen: the first seven are the
# primary ones, and the checks #890 and #897 added are planned, not primary.
OPS_RELEASE = [
    "ci-cost",
    "dependency-update-tool",
    "unbounded-dependency-range",
    "runbook-current",
    "undocumented-env-var",
    "health-signal",
    "failure-notification",
    "version-pinning",
    "backup-history",
    "cis-docker",
    "config-start-validation",
    "crash-reporting",
    "deployed-tls",
    "exposure",
    "iac-drift",
    "iac-validate",
    "install-steps-review",
    "log-levels-documented",
    "release-channel",
    "restore-evidence",
    "rollout-rollback",
    "service-privilege",
    "update-path-tested",
]

PLANNED = {
    "code-quality": ["read"],
    "architecture": ARCHITECTURE,
    "tests": [
        "assertion-free-test",
        "duplicate-failure-mode",
        "feature-works",
        "mutation-run",
        "recorded-response-age",
        "removed-behaviour-survives",
        "tautological-assertion",
    ],
    "security": [
        "dependency-advisories",
        "object-authorization",
        "secrets-in-repo",
        "untrusted-instructions",
        "go-public feasibility",
    ],
    "privacy": ["read"],
    "performance": ["lab-lcp-regression", "benchmark"],
    "ops-release": OPS_RELEASE,
    "external-facts": [
        "external-facts-by-source",
        "uncited-program-value",
        "update-path-recorded",
    ],
}

# The primary methods each module prints (`evals.test.py` ties them to the modules'
# `checks.py`). An area whose methods are all primary lists every planned one.
PRIMARY = {
    "code-quality": ["read"],
    "architecture": ["import-cycle"],
    "tests": ["removed-behaviour-survives", "mutation-run"],
    "security": ["secrets-in-repo", "dependency-advisories"],
    "privacy": ["read"],
    "performance": PLANNED["performance"],
    "ops-release": [
        "service-privilege",
        "cis-docker",
        "iac-validate",
        "iac-drift",
        "deployed-tls",
        "backup-history",
        "restore-evidence",
    ],
    "external-facts": ["external-facts-by-source"],
}

# test-audit plans `mutation-run` and skips it when no mutation run was requested
TESTS_SKIPPED = {
    "method": "mutation-run",
    "reason": "Needs a mutation run: not requested",
}


def with_planned_methods(doc: dict[str, Any]) -> dict[str, Any]:
    """A copy of a v2 sample document whose rated coverage rows carry `planned_methods`
    and `primary_methods`."""
    out = copy.deepcopy(doc)
    for row in out["coverage"]:
        area = row["area"]
        if area not in PLANNED:
            continue
        row["planned_methods"] = list(PLANNED[area])
        row["primary_methods"] = list(PRIMARY[area])
        if area == "tests":
            row["skipped_methods"] = [dict(TESTS_SKIPPED)]
    return out
