# Coverage rows record planned methods, and a pass verdict cannot rest mostly on skipped ones

> **Status: Accepted** — maintainer decision (2026-12-08), [#872](https://github.com/dividedby/skills/issues/872). The shared gate and the schema field shipped first, then the modules emit the field, then `repo-audit`'s aggregator turned strict, in three changes under the same issue. **Extends [ADR 0051](./0051-focused-audits-share-a-contract-and-playbooks.md).**

## Context

The verdict gate (`status.py check-verdicts`) refuses a pass verdict that its own
coverage row contradicts: an area that does not apply, a Not-assessed reason, or no
method recorded. It does not look at how much of the area was skipped. A pilot
`ux-audit` run rated `accessibility` Ready with fixes while 15 of its 16 methods sat
under `skipped_methods` (Chromium probe missing, manual checks and real-device checks
not run). The row was honest; the verdict was not.

The coverage row lists what was skipped but not what was planned, so no one can say
what share of an area was skipped.

## Decision

- **`planned_methods` on a coverage row.** An array of method ids, optional in
  findings schema version 2 and additive: no version bump, and `migrate_findings.py`
  needs no change (v1 documents never carry it; a v2 document's field survives
  `downgrade` and `migrate`).
- **Counting rule.** Planned is every check of the area whose status is not
  `not-applicable`. Skipped is a planned check whose status is `not-assessed`,
  `error` or `blocked`, with no `pass` or `fail` row for the same id. An id counts
  once. There is no "listed but not counted" class, so `skipped ⊆ planned` holds for
  every document that carries the field. A not-applicable check is in neither list.
  `status.method_coverage` is the one implementation.
- **Majority rule.** A pass verdict (`ready`, `ready_with_fixes`) with more than half
  the planned methods skipped is refused (`MAX_SKIPPED_SHARE = 0.5`; a tie passes).
  The area reads `not_assessed` with the reason "`<n>` of `<m>` planned methods not
  run: `<first skipped reason>`" (`status.settle_verdict`). `not_ready` is never
  downgraded: a Blocker is not hidden by skipped methods.
- **A skipped method outside `planned_methods` is refused**, in both gate modes.
- **Lenient by default, strict on request.** `verdict_problems(doc)` checks the rules
  above only for a coverage row that carries `planned_methods`, so every document
  written before the field existed still passes. `verdict_problems(doc,
require_planned=True)` (CLI: `check-verdicts --require-planned <file>`, the flag
  before or after the path) also refuses a pass-verdict area with no `planned_methods`
  (field absent, empty list or no coverage row) and applies the overall rule below.
  Modules adopt the strict gate when they emit the field; `repo-audit`'s aggregator
  does so last, because it reads every module's output.
- **Overall rule (strict only).** `scorecard.overall` cannot be `ready` while a Med,
  High or Blocker finding is listed. Downgrading an area to `not_assessed` removes it
  from the overall verdict (the rubric rates the worst verdict among the areas that
  have one), so without this rule a Med finding in a downgraded area could leave the
  report Ready. The rule covers every listed finding, not only those in downgraded
  areas: the document cannot tell a downgraded area from any other `not_assessed`
  one, and the rubric already rules out Ready when a rated area holds a Med finding.
- **A Not-assessed area can have findings.** `repo-audit`'s `render.py` renders a
  section for a `not_assessed` area that has findings, and still refuses an intro for
  one with none. The scorecard row keeps showing the reason.
- **Code prints the lists.** A module's `checks.py` produces `planned_methods` and
  `skipped_methods` from a catalogue held in code, and a catalogue id with no result
  is planned and skipped, so the model copies the lists and does not author them.

- **Primary methods (amended 2026-12-17, [#879](https://github.com/dividedby/skills/issues/879)).**
  The majority rule's tie let a pass stand on an area whose one external check was
  skipped (`data-audit`'s `external-facts` planned two methods, skipped
  `external-facts-by-source` because the sandbox had no network, and read
  `ready_with_fixes`). A coverage row gains an optional `primary_methods`, a list of
  method ids that must be a subset of `planned_methods`. A pass verdict whose
  primaries were **all** skipped is refused and settles to `not_assessed` with the
  reason "primary method(s) not run: `<ids>`: `<first skipped reason>`", even at a tie
  (`status.primary_skipped`, `settle_verdict`); the majority reason wins when both
  apply, and `not_ready` is never downgraded. The gate also refuses a primary that is
  not planned and an empty `primary_methods`, in both modes; strict mode
  (`--require-planned`) refuses a pass area with `planned_methods` but no
  `primary_methods`, while lenient mode applies no primary rule when the field is
  absent, so older documents still pass.
- **Primaries are decided in code.** Each module holds a catalogue constant per area;
  the row's `primary_methods` is the catalogue primaries that are planned (a
  `not-applicable` primary is not planned, so never skipped), in catalogue order
  (`coverage.primary_methods`). When none is planned, every planned method is primary,
  so the field is empty only when nothing is planned. A `--judged` input never sets
  them. Areas with only judged or heuristic methods make every planned method primary
  (hygiene `agent-readiness` and `feature-completeness`, data `data-integrity`, ux
  `usability` and `content-branding`, and every planned perf lab and field run). The
  rest: hygiene `repo-hygiene` (`ci-tests-wired`, `workflow-parse`, `lockfile`,
  `duplicate-file`); infra `ops-release` (everything but `exposure` and
  `rollout-rollback`); security (`secrets-in-repo`, `dependency-advisories`); data
  `external-facts` (`external-facts-by-source`); ux `accessibility` (`contrast-minimum`,
  `no-keyboard-trap`); arch (`import-cycle`); test (`removed-behaviour-survives`,
  `mutation-run`).

## Options rejected

- **A skipped-share threshold as a field on the document.** Rejected: a threshold
  chosen by the writer is not a gate.
- **Derive planned from `CHECK_IDS` alone.** Rejected: it counts only the
  deterministic checks and misses the model-judged ones in several modules.
- **Exclude short-history, not-requested or no-live-data rows from planned.**
  Rejected: it needs a second class ("listed, not counted") that breaks
  `skipped ⊆ planned`, and the rows were the evidence that the area was not fully
  checked. A row that is truly not applicable (a perf field-data row with no field
  data source) is `not-applicable` instead.
- **Strict by default in this change.** Rejected: every existing module and eval
  document would fail until it emits the field.
- **A tie fails instead of passing (#879).** Rejected: it would move every area at
  exactly half (`ux` `usability` 2 of 4, `infra` `ops-release` 3 of 6) whether or not
  the skipped half mattered.
- **A minimum planned count, below which any skip blocks a pass (#879).** Rejected: it
  counts methods rather than asking which one was skipped, and blocks areas whose
  skipped method is incidental.
- **A data-audit-only rule (#879).** Rejected: the same shape exists in every module
  (an area's one decisive check skipped beside cheaper ones), so it belongs in the
  shared gate.
- **Downgrade in the gate.** Rejected: the gate refuses; the module that writes the
  verdict settles it, so the page and the gate agree.

## Consequences

- A document that carries `planned_methods` can no longer present a mostly-skipped
  pass. Documents without it pass the default gate unchanged.
- The threshold sits on small denominators (2 to 7 checks per area), so one row moves
  a verdict, and a tie at exactly half still passes. An area can read Not assessed on
  one run and Ready with fixes on the next when a tool is present.
- `status.py` is bundled into every audit skill folder; the committed copies are
  rebuilt with the shared change (`scripts/build-audit-bundles.py`).
- The modules build their coverage rows, and validate their `--judged` entries, through
  `shared/audit/coverage.py` (#875), which counts with `status.method_coverage`; it is
  bundled beside `status.py`. A change to the rule is made there once.

- A pass verdict can no longer rest on an area whose primary methods were all skipped.
  Where a module has a single primary, skipping it is Not assessed at any denominator:
  `arch-audit` with an unreadable file in `import-cycle` is now `not_assessed` rather
  than `ready_with_fixes`, and `test-audit` is `not_assessed` when neither
  `removed-behaviour-survives` nor `mutation-run` ran.
- `primary_methods` is bundled with the gate and the schema; `aggregate.py` carries it
  through whole and refuses a pass area with no `primary_methods`, telling the user to
  update the plugin or reinstall together.

## Open

- Done under #872: the modules emit and settle the field, and `repo-audit`'s
  aggregator calls the strict gate. A module folder installed before the field
  existed writes rows without it and the aggregator refuses them; the refusal tells
  the user to update the plugin, or to reinstall `repo-audit` and the audit skills
  they use together (`test-audit` and `research-audit` have no `SKILL.md`, so only
  the plugin carries them).
- Binding the written document to what `checks.py` printed (a check that each area's
  verdict and both lists equal the printed ones) is not decided here.

## Note, 2026-12-18: infra-audit's stricter module rule

`infra-audit` applies a rule on top of the shared one: an area with more than half
of its primary methods skipped (a tie passes) is Not assessed, with the reason "N of
M primary methods not run: ...". The shared gate only refuses a pass when every
primary was skipped. In `infra-audit` the primaries are the live collectors beside
the static checks, and a static-only run that cannot see most of them would
otherwise rate recovery and exposure as assessed. The rule lives in
`infra-audit/checks.py` (`primary_majority`); `status.py` and `coverage.py` are
unchanged and the strict gate still accepts its output.

When none of `infra-audit`'s seven primaries applies to a repo, the shared fallback
makes every planned check primary (`ci-cost` and the other added checks included),
and the shared majority rule then governs the area; `primary_majority` leaves that
row as the shared helper made it. The reason text of a row it rewrites changed from
"4 of 7 planned methods not run: ..." to "4 of 5 primary methods not run: ...".
