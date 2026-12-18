Shared rules (Execution boundary, run log, lenses, depth and budgets, failure conditions) are in [`SKILL.md`](../SKILL.md).

## Stage 3 — Domain workers (parallel)

This stage dispatches one worker per selected domain that the Stage 1 plan marks
as applying and having a module, plus the research worker when the plan's
research row says it runs, and nothing else. It states no domain's checks:
those are the module's `playbook.md`. An unselected domain, a domain that does not
apply and a missing module launch nothing and keep their Not-assessed reasons from
the plan. If no worker is left (for example `ux` alone on a repo with no UI), go to the closing step with the plan's reasons.

Before launching, curl each instance Stage 2 started (there are none unless `ux`
or `perf` is selected). Restart any that is down as a new background task on the
same port and data directory, and log it as `process restarted` in the run log. A
worker that finds an instance down reports it, and the methods that need it wait
for the restart: the worker marks them "blocked: instance down" and carries on with
the rest; the main session restarts the instance and continues that worker
(SendMessage to the same agent) to run them. A worker starts no instance of its own
unless its playbook says it does, and then only inside the [Execution
boundary](../SKILL.md#execution-boundary).

First write `<scratchpad>/briefs/shared-header.md` once, with one copy of what
every worker needs: the shared header's facts ([`briefs.md`](../briefs.md): the
pinned commit, the profile, the execute answer, the size facts, the paths of the
baseline digest and the fleet-standards results), the read-only rule, the
[Execution boundary](../SKILL.md#execution-boundary), the Severity section of
[`rubric.md`](../rubric.md) verbatim, and the parsed selection (depth, scope). A
worker is told the Stage 1 execute answer and never asks the user: an orchestrated
run cannot ask, so a module that asks once when run alone takes the answer given
here. The per-lens sections of `briefs.md` are not used; the playbook replaces
them.

Then launch the workers as background agents, at most four at a time and in the
plan's order, so they run concurrently and the harness notifies the main session as
each returns; the rest queue and start as a slot frees. A queued worker is never
dropped. A worker
is a `general-purpose` agent on `sonnet` (`ux` on `opus`, the model the design lens
had in [ADR 0049]) with Read, Grep, Glob, Bash and Write, and the web tools only
when its playbook reads external sources. Each prompt tells the worker to read
`shared-header.md` first, then its module's `playbook.md` by path
(`${CLAUDE_SKILL_DIR}/../<module>/playbook.md`), and to use that module's own
`shared/` folder as its findings contract; it does not read another module's
folder. The prompt adds only what is specific to the worker:

- the domain, its areas and their applicability facts, the type entries and the
  tier's reading rule, and the path of the `rules.md` rows for the areas it owns;
- the relevant captures (the baseline digest; for `ux` and `perf` the screenshots,
  the probe output paths and the running instances' addresses with their data
  directories, PIDs and background task ids);
- the path it writes to, `<scratchpad>/workers/<domain>/`: `findings.json` (the
  findings schema version 2 of its own bundle) and a short `report.md`;
- for `research` on a repo that is not public, the list of terms its query guard
  refuses (the repo's name, its owner and the values in `private-literals.txt`),
  passed by path and read by value field only;
- the output of `tests` when `hygiene` is selected too: launch `tests` first and
  `hygiene` when it returns, or pass its gate table's path. With no `tests` run,
  `hygiene`'s gate rows are Not assessed ("Needs test-audit gate results");
- the evidence of `research` for `data` and `security`: when the plan runs
  research, launch it first and hold `data` and `security` in the queue until it
  returns, is stopped or fails; other workers start meanwhile. Its prompt adds:
  redirect the output of `python3 checks.py run --input <request.json>` (it prints
  JSON to stdout) to `<scratchpad>/workers/research/result.json`. Then give `data`
  that path for its `external-facts` list and `security` for its `tech-stack` list.
  With no such file, or no research run, they check without it and their coverage
  lines say so.

Workers that take heavy measurements or instances (cost class `heavy`) take the
host's heavy-work lease where it has one; with none, launch one heavy worker at a
time after the others, so no two start instances or measurements together. The
workers' test runs keep the worker caps in each playbook.

With a previous run, each worker also gets that run's findings in the areas it
owns (key, area, title, evidence path). Its report ends with a "Previous keys"
line: each such key it re-raised, with its new finding, and each it did not
re-check, with why (sampled out, not read). A key it names there is never
`fixed`.

A worker has a wall-time and token ceiling only where its module states a budget:
1.5 times that budget ([Budgets](../SKILL.md#lenses-depth-and-budgets)). Log each
worker's wall time and tokens, and its budget where it has one.

- **Over its ceiling:** stop the worker. Use what it wrote so far and mark it
  partial (outcome `timeout`, with the checks it had not reported); if it wrote
  nothing, mark it failed. No retry.
- **Errors, hits a usage or rate limit, or returns without a report file:** if
  it wrote nothing, relaunch it once with the same brief. A second failure marks
  the areas it owns "Not assessed (module unavailable)"; the failure reason goes
  in the run log and the worker's `report.md`, and the run is `partial`.
- **Failed after writing something:** keep the partial output, marked partial,
  with the reason. No retry.
- **Thin report:** a report that has no result and no skip reason for a check in
  its playbook's catalog, or no rules-block entry for a `rules.md` row of its
  areas, is marked partial, reason "thin: <check or row>".
- **Not progressive:** the checkpoints are each worker-return notification and any
  other wake-up during Stage 3. At each, the main session records every running
  worker's report file size (`wc -c`, 0 when absent) in the run log's Checkpoints
  table with its own `TZ=America/Chicago date +%H:%M`, and a returning worker's
  final size. A worker is not progressive when, at every checkpoint inside its
  run, its file was no larger than its start-time line (`head -n 1 <file> |
wc -c`); the Agents row status says `done (not progressive)`. A worker with no checkpoint
  inside its run is not judged, and the Checkpoints table says "not judged" for
  it. The worker's own finding times are supporting evidence only.
- **Resume, same session only.** The rule is in [The run log](../SKILL.md#the-run-log).

Each worker that runs the repo's code checks the repo after each such command (the
shared header in [`briefs.md`](../briefs.md)). The main session runs the check at
each agent return, and copies the worker's checks into the proof as
`after gate: <domain>: <command>` rows.

Log each agent as [The run log](../SKILL.md#the-run-log) directs.

**Convert, combine and map for the page.** The workers' output is keyed by
domain; the page, Stage 4 and `render.py` are keyed by rubric area and lens. Do the
steps in this order, and log each fallback as a Guesses row:

1. **Area.** Give each worker finding its rubric area: the area its playbook names
   for the finding's `check_id`, else the domain's only area, else the first area
   the roster lists for the domain. Rewrite the key's area segment to it
   (`<area>:<check_id>:<path>`, so keys match earlier runs') and set `domain` to the
   selector name (the `tests` module writes `test`), which `aggregate()` requires.
2. **Combine.** Call [`aggregate.py`](../aggregate.py)'s `aggregate(selected,
results, owners)` in a short Python call that reads a scratchpad JSON file.
   `selected` is the launched domains among the parser's eight plus the selected
   ones whose module is missing: exactly the ones the run owes a result for. A selected
   domain that does not apply (`ux` on a repo with no UI, under `--all`) is left
   out of both `selected` and `results`: it is not unavailable, so it adds no row
   and does not make the run `partial`; its areas are reported Not applicable with
   the fact that decided it, in the scorecard and coverage rows below. `results` has one entry per domain in `selected` (`domain`, an `outcome` of `complete`, `timeout`
   or `unavailable`, its findings and, for a timeout, the checks it did not
   report); a missing module or a worker that failed twice is `unavailable`.
   `owners` is each area's owning domain from the roster. It gives the run state,
   the coverage rows and the merged findings: an unavailable domain is one
   Not-assessed row ("module unavailable") and the run is `partial`; a timeout
   keeps what it reported; findings from different domains that cite the same
   evidence become one, kept in the domain that owns the area. The rest of the
   merge is Stage 4's. An unselected domain is not in the input. `research` is never in `selected`,
   `results` or `owners`: it is not in `selector_parser.DOMAINS`, so `aggregate()`
   raises on it, and it writes no finding. It reaches the page only as step 3's
   `market` entry, its report and the Research section. When the plan ran research
   and it timed out, failed twice, had no module or reported a run state other than
   `complete`, set the record's run state to `partial` and log the reason; research
   that the gate kept out changes nothing. Write the record
   to `<scratchpad>/aggregate.json`, each merge with its `folded` (domain, area)
   pairs.
3. **Lens.** The lens of an area is its owner in `AREA_OWNER`
   ([`findings_core.py`](../findings_core.py)): `code` owns
   code-quality, tests and performance; `architecture` owns architecture,
   tech-stack, security, privacy, data-integrity and external-facts; `design` owns
   accessibility, content-branding and usability; `product` owns
   feature-completeness, repo-hygiene, ops-release and agent-readiness; the research
   module is `market`. So `hygiene` and `infra` map to `product`, `security` and
   `data` to `architecture`, `ux` to `design`, `perf` and `tests` to `code`, and
   `arch` to both `code` and `architecture`.
   - `lens_coverage`: one `{lens, read, chosen_by}` entry per lens that owns an area
     of a domain that ran (complete or partial), plus `market` when research ran, copied from the `lens_coverage` entry in its `findings.json`.
     Take each contributing worker's own entry for that lens, or build one from its
     coverage line, and join several with `; ` each prefixed by its domain. A domain
     that did not run adds no entry. Its areas, and any area whose domain ran
     without rating it, are `not_assessed` with the plan's reason ("Not selected",
     "module unavailable", "timeout", or the playbook's own). Stage 6's "Depth: quick
     run, `<lens>` lens not launched" reason does not apply: depth launches every
     selected domain, so an unlaunched domain's areas read "Not selected". This
     keeps `render.py`'s quick-depth check satisfied: an area of a lens with no entry
     never carries a verdict.
   - `also_reported_by`: the aggregate holds domain names; findings v2 and the page
     take lens names. In step 2's Python call, also call
     [`aggregate.py`](../aggregate.py)'s `lens_reporters(agg, owners, AREA_OWNER)`
     with the same `owners` and `AREA_OWNER` loaded from
     [`findings_core.py`](../findings_core.py); its findings, not the
     aggregate's, feed step 4, and `aggregate.json` keeps the domain names. It maps
     a folded finding's domain to the lens of the area that finding reported (the
     merge record's `folded` pairs), any other domain to the lens of its
     first-listed area, and keeps a lens name as it is; it drops the kept finding's
     own lens and repeats, and raises on a name or area with no lens. Log the error
     and stop the run there.
4. **Page findings.** Keep each kept finding in v2, as `lens_reporters()` returned
   it, in `<scratchpad>/page-findings.json`, and give it its page `id`,
   `<area>-<n>`. Never convert it to the page shape by hand: Stage 6's
   `aggregate.py write` builds `findings.json` from these findings, and
   `render.py` turns that into the page shape itself. The scorecard and coverage
   rows of an area are the worker's own rows where it rated the area, else the
   Not-assessed rows above; `overall` follows [`rubric.md`](../rubric.md). Copy a
   worker's coverage row with its `planned_methods`, `primary_methods` and
   `skipped_methods` as the worker printed them; Stage 6 says what the orchestrator
   adds. A row with no `planned_methods` or `primary_methods` means that module was
   installed before the field existed:
   stop, tell the user to update the `dividedby-skills` plugin, or to reinstall
   `repo-audit` and the audit skills they use together, and do not write the list
   by hand.

**Done when:** every launched worker has returned, been stopped or been marked
failed, each one's report file exists, or its areas are marked "Not assessed", the
aggregate record is written, and both instances are stopped (Stage 2, Lifetime).

[ADR 0049]: https://github.com/dividedby/skills/blob/main/docs/adr/0049-repo-audit-lens-roster-depth-levels-and-budgets.md
