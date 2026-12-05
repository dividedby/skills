# Repo-audit orchestrates the focused audits

> **Status: Accepted** — maintainer decision (2026-12-04), [#733 Q14-1 and Q14-2](https://github.com/dividedby/skills/issues/733#issuecomment-7419869206); built by [#763](https://github.com/dividedby/skills/issues/763). **Amends [ADR 0042](./0042-repo-audit-becomes-a-read-only-report.md) and [ADR 0049](./0049-repo-audit-lens-roster-depth-levels-and-budgets.md).**

## Context

ADR 0049 fixed `repo-audit` as five lenses with a four-agent cap, each lens
carrying its own checklist in `briefs.md`. ADR 0051 then split the audit into
domain modules (`hygiene`, `infra`, `security`, `ux`, `perf`, `data`, `arch`,
`tests`, with the opt-in `research` module) that share one findings contract and
that an orchestrator dispatches. The modules, their playbooks, the selector parser
(`selector_parser.py`) and the aggregator (`aggregate.py`) now exist. `repo-audit`
itself still ran the old lens roster, so the same checks lived in two places.

## Decision

- **`repo-audit` becomes the orchestrator and keeps no domain checklist.** It
  parses the arguments, profiles the repo once, pins one commit, takes the baseline
  once, dispatches one worker per selected domain with that module's `playbook.md`
  and the shared contract, combines the results with `aggregate.py`, re-checks every
  High and Blocker (Stage 4) and renders one page. It invokes no module skill and
  preloads none, as ADR 0051 decided. Its `SKILL.md`, `stages/1-scope.md` and
  `stages/3-lenses.md` change; the other stages, `rubric.md` and `briefs.md` do not.
- **Arguments are data.** The parser is the only reader: tokens (the argument string split on whitespace only) go to it as a list
  from a file, never through a shell. An unknown token fails before anything
  executes. Domains are `hygiene`, `infra`, `security`, `ux`, `perf`, `data`,
  `arch` and `tests` (`uiux` and `architecture` are aliases), with `--research`,
  `--all`, `--plan-only`, `--depth quick|standard` and `--scope <path>`. Stage 1
  checks `--scope` is a relative path inside the pinned commit.
- **Entry modes** (#733 Q14-1). No arguments profiles, shows the domains that
  apply with a cost class (`light`, `runs code`, `heavy`, `web`, assigned by the roster table in `SKILL.md` from what each playbook says it runs; no playbook states one) and asks in one popup which to run (a large monorepo's package question is a separate, earlier decision); nothing is preselected and no
  answer runs nothing. `--plan-only` stops after the plan with no question. An
  explicit selector runs only those domains, and every unselected domain is Not
  assessed ("Not selected"). `--all` runs every domain, which covers every rubric
  area through the owners in the migration matrix, so it reproduces the coverage of
  the five lenses; it grants no repair, filing or live-production access.
- **Research** (#733 Q14-2). The market lens is the `research` module, opt-in
  through `--research`; `--all` also runs it, but only on a public repo that passes
  ADR 0049's market test. It owns no area. ADR 0049's four-agent cap is not
  carried over: a selected module is never skipped for a limit. At most four
  workers run at a time and the rest queue, so a larger selection takes longer and
  omits nothing. Maintainer decision (2026-12-04): an explicit `--research` runs at any depth, `quick` included, and `--all` adds research only at `standard` on a public repo that passes the market test. This amends ADR 0049's `quick` rule, which now applies only to research gated in by `--all`: at `quick` that research is Not assessed with the stated reason.
- **The page keeps its lens and area keys through a fixed mapping.** Module output
  is keyed by domain; `render.py`, Stages 4 to 6 and the findings schemas are keyed
  by rubric area and lens. Stage 3 converts, in order: each finding's area (the
  area its playbook names for the check, else the domain's only area, else the
  first listed, logged as a guess) into the key and the page's `area`; then
  `aggregate()` with area owners from the migration matrix; then the lens of each
  area from `AREA_OWNER` (`hygiene` and `infra` to `product`, `security` and `data`
  to `architecture`, `ux` to `design`, `perf` and `tests` to `code`, `arch` to
  `code` and `architecture`) for `lens_coverage` and for
  `also_reported_by`, which the aggregate holds as domain names; and the migrator's
  downgrade rule for the page's `findings.json`. `research` is outside this path: it is not a parser domain and writes no finding, so it never enters `aggregate()`. Its page record is the `market` `lens_coverage` entry alone, it runs ahead of `data` and `security`, which read its evidence, and the orchestrator sets the run `partial` when it fails. An area of a domain that did not
  run is Not assessed, so the quick-depth check in `render.py` holds with no change
  to the page pipeline.
- **Budgets follow the module.** The per-lens budget rows of ADR 0049 are retired
  with the lenses. A worker has a budget only where its playbook states one
  (research: 120k tokens and 3 minutes, from ADR 0049); the 1.5 times ceiling and
  the more-than-50% statement apply to that budget. Heavy workers share the host's
  heavy-work lease, else run one at a time.
- **Unchanged.** ADR 0042's read-only rule, the Execution boundary and the proof
  that a run changed nothing, the run log, and the Stage 6 scrub, all of which the
  migration matrix assigns to the orchestrator.
- **Rollback.** The annotated tag `repo-audit-pre-orchestrator` marks the last
  commit with the five-lens skill (`29f6263`). Check out
  `skills/engineering/repo-audit/` from that tag to restore it.

## Consequences

- A run costs what its selection costs: `/repo-audit infra security` no longer pays
  for design or market, and a bare `/repo-audit` costs a profile and one question.
- A module is changed in its own folder, once. The orchestrator finds modules as
  sibling folders; a missing one is Not assessed ("module unavailable") and the run
  is `partial`, never silent.
- Existing `/repo-audit` users get a different run: the default is a question, not a
  full audit, and the lens names no longer describe who ran what.
- The page and its eval fixtures keep the five lens names; the mapping above is the
  one place a domain becomes a lens.

## Open

- **`briefs.md` lens sections.** They are unused after this change; deleting them is a
  follow-up.
- **Per-domain budgets and the worker limit.** No budget rows exist for modules
  other than `research`, and the figure of four concurrent workers is carried over
  from the old cap, not measured; both need measured runs.
- **Independent verification.** Calling `require_verified` from Stage 4 is
  [#839](https://github.com/dividedby/skills/issues/839).
- **Eval files that assume the old quick roster.** `evals/run_evals.py`'s
  `build_prompt` sends `/repo-audit quick`, which the parser now rejects (the flag
  is `--depth quick`); `QUICK_LENSES` in `evals/findings_check.py` and
  `evals/README.md:68` assume `quick` launches only the `code` and `architecture`
  lenses. These files are outside this change; fixing them is a follow-up.
- **Out-of-scope text that assumes the old roster.** `stages/6-publish.md:155` and
  `run-log.md:167,175` give "standard four-agent cap" as a market skip reason;
  `stages/6-publish.md:34,86,144` and `rubric.md:503` word quick-depth and
  coverage rules by lens; `rubric.md:515` defines "Not selected" for packages only,
  and it now also covers unselected domains; `research-audit/playbook.md:196-203`
  still says the cap is hard and research is skipped for it. That playbook leaves
  the limit to the orchestrator, so this ADR's queue rule governs.
  `shared/audit/migration-matrix.md`'s `go-public` row cites `SKILL.md:207-209`
  for the quick-depth skip, a line this change moved. Aligning these files is a
  follow-up.
- **ADR banners.** ADRs 0042 and 0049 carry no "amended by 0052" note yet.
