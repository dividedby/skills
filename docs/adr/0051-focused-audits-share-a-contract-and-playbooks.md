# Focused audits share a contract and playbooks

> **Status: Accepted** — maintainer decision (2026-12-04). **Amends [ADR 0042](./0042-repo-audit-becomes-a-read-only-report.md).**

## Context

ADR 0042 made `repo-audit` one read-only audit of eight rubric areas, run by
lenses under one orchestrating skill. The focused-audit-suite plan splits it into
domain audits (`hygiene`, `infra`, `security`, `ux`, `perf`, `data`, `arch`,
`tests`) and an orchestrator. Seven of the domains are now skills in
`skills/engineering/*-audit/` and the eighth, `tests`, is the `test-audit` module
folder. This ADR records how they compose, how shared files reach them, and what
they share. It records only decisions already made; each cites its source. What is
not decided is under [Open](#open).

## Decision

- **Entry points are user-invoked only; the orchestrator never calls a skill.**
  Each of the seven module skills carries `disable-model-invocation: true`
  ([hygiene](../../skills/engineering/hygiene-audit/SKILL.md),
  [infra](../../skills/engineering/infra-audit/SKILL.md),
  [security](../../skills/engineering/security-audit/SKILL.md),
  [ux](../../skills/engineering/ux-audit/SKILL.md),
  [perf](../../skills/engineering/perf-audit/SKILL.md),
  [data](../../skills/engineering/data-audit/SKILL.md),
  [arch](../../skills/engineering/arch-audit/SKILL.md), each `SKILL.md:5`).
  The Claude Code docs say that flag blocks both the Skill tool and preloading a
  skill into a subagent (registry rows C1 and C2 in
  [`sources.md`](../../shared/audit/sources.md); the skills frontmatter reference
  and "Preload skills into subagents" in the sub-agents page). The plan (§5.3) rules out
  removing the flag to make composition work. So the orchestrator invokes no
  module skill and preloads none. It dispatches domain workers (subagents) and
  gives each its module's playbook and the shared contract, and a standalone entry
  point reads the same playbook, so a module gives the same keys and statuses
  whoever calls it. Source: [#734](https://github.com/dividedby/skills/issues/734)
  (goal: "no user-only skill invoked by another"); the focused-audit-suite plan §5.3.
- **Shared files are authored once and bundled per module.**
  [`shared/audit/`](../../shared/audit/) is the source. `scripts/build-audit-bundles.py`
  copies it into each `<module>/shared/`; the copies are committed and
  `--check` (run by `gate.yml`) fails on drift. A module reaches the files through
  `${CLAUDE_SKILL_DIR}/shared/`, never a sibling or plugin-root path, because
  `skills add` and symlinked installs expose only the skill folder, and one path
  serves plugin and per-skill installs. `repo-audit` was excluded until it became
  the orchestrator and is bundled since
  [#839](https://github.com/dividedby/skills/issues/839). Source:
  [#724 Q05-1](https://github.com/dividedby/skills/issues/724#issuecomment-7366939131).
- **A module never reads another skill's folder.** The fleet-standards procedure
  moved to `shared/audit/fleet-standards.md` so `hygiene-audit` no longer reads
  `repo-audit`'s copy ([#790](https://github.com/dividedby/skills/issues/790)).
  The one exception is the orchestrator, which finds its modules as sibling
  folders of its own. When a module is missing, its results are Not assessed with
  a reason; the run never fails silently. Source:
  [#794](https://github.com/dividedby/skills/issues/794#issuecomment-7398933858).
- **One contract for every module.** The findings schema is
  `shared/audit/findings.v2.schema.json` with `schema_version: 2`, so a domain
  skill does not depend on the orchestrator's folder; v1 stays frozen in
  `repo-audit/evals/` to read earlier runs in `diff` until Step 14 retires it.
  The migrator (`migrate_findings.py`), the check-status and run-state validators
  (`status.py`) and the publish scrub (`scrub.py`) are shared the same way, as files in [`shared/audit/`](../../shared/audit/). The
  area owners, and the function owners for what is not an area, are in
  [`migration-matrix.md`](../../shared/audit/migration-matrix.md). Source:
  [#724 Q05-2 and Q05-3](https://github.com/dividedby/skills/issues/724#issuecomment-7366939131).
- **External sources are read fresh.** A run reads each source at run time and
  records the revision it read; [`sources.md`](../../shared/audit/sources.md) records
  the last review only and is never a pin or a substitute for reading. A source
  that cannot be read is reported as not checked or Not assessed with the reason,
  and the rest of the audit goes on. Source: [ADR 0045](./0045-repo-audit-checks-fleet-standards-read-fresh.md)
  (the fetch-fresh pattern) and `sources.md`.
- **`test-audit` is a module only.** `skills/engineering/test-audit/` is a
  playbook folder with no `SKILL.md`, no command and no registration, called only
  by the orchestrator, and it reads its own bundle at `test-audit/shared/`. It
  runs the documented gates and the focused one-test command once. `hygiene-audit`
  reads its gate table; run alone, hygiene marks the gate rows Not assessed with
  the reason "Needs test-audit gate results". Sources:
  [#732 Q06-1](https://github.com/dividedby/skills/issues/732#issuecomment-7368958617),
  [#753 Q13-1](https://github.com/dividedby/skills/issues/753#issuecomment-7394588227),
  [#794](https://github.com/dividedby/skills/issues/794#issuecomment-7398933858).
- **Orchestrator entry.** With no arguments, `/repo-audit` profiles the repo once,
  shows which domains apply with a cost class for each and asks in one popup
  which to run; nothing expensive starts until the user answers. `--plan-only`
  stops after the plan. The market lens becomes an opt-in research module, selected
  with `--research`; `--all` also runs it, but only on a public repo that passes
  the market test (its docs name users other than the owner, [ADR 0049](./0049-repo-audit-lens-roster-depth-levels-and-budgets.md)).
  It is the only module that uses the network and owns no area; its evidence feeds
  `data` (`external-facts`) and `tech-stack`. Source:
  [#733 Q14-1 and Q14-2](https://github.com/dividedby/skills/issues/733#issuecomment-7419869206)
  (2026-12-04).
- **Unchanged.** ADR 0042's read-only rule, and the scrub and read-only proof the
  orchestrator keeps (migration matrix, `scrub` and `read-only-proof` rows).
  `repo-audit` stays live until the orchestrator replaces it.

## Consequences

- A module installed on its own works: its helpers are in its own folder. The cost
  is one committed copy of `shared/audit/` per module folder, kept in step by
  `build-audit-bundles.py --check`.
- A change to a shared file is a change to every module's copy; the drift check
  fails until the bundles are rebuilt.
- `shared/audit/packaging.test.py` covers a module folder with no `SKILL.md`
  (#794).
- The orchestrator's dispatch depends on the sibling-folder layout, and a module
  moved out of its place shows as Not assessed, not as an error.
- Until the orchestrator exists, `hygiene-audit` run alone never has gate results.

## Open

- **Research module.** Building it is
  [#825](https://github.com/dividedby/skills/issues/825), still in triage: its name
  and folder, whether it gets its own entry point, and its budget are open. Until
  it lands, the migration-matrix row for `market` reads `deferred`.
- **Orchestrator mechanics.** The profile, selectors, timeouts and partial output,
  dedupe, independent verification and the v1/v2 diff are not decided here; they
  belong to #736, #738, #754, #755 and #763 (which also carries ADR 0052).
- **`test-audit` entry point.** Whether it gets one is decided at the Step 15 pilot
  (#753 Q13-1).
- **v1 retirement.** Retiring the v1 schema is Step 14 (#724 Q05-2).
