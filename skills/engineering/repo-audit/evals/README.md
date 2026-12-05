# repo-audit evals

Synthetic fixture repos with expected results, a schema for `findings.json`, and
an on-demand runner that compares four ways of auditing them. Not a skill: [`SKILL.md`](../SKILL.md) links here.

## What is here

| File                     | Purpose                                                                                                                              |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------ |
| `fixtures.py`            | Generates the six fixtures and two clean twins as git repos into a folder you name. Deterministic: same commit SHAs each run         |
| `expectations.json`      | Per fixture: type, tier, applicable areas, and the planted findings to match by `key`                                                |
| `findings.schema.json`   | The shape of `findings.json` (`stages/6-publish.md`); `render.py` checks its input against it                                        |
| `findings_check.py`      | Schema validator (`render.py` also uses it), expectation checks, the cross-run `diff_runs` rule, the v2 measures, all pure functions |
| `sample-findings.json`   | A schema-valid sample that passes `single-script` at `quick`; the self-test's input                                                  |
| `sample-page-extra.json` | A schema-valid `page-extra.json` for the sample findings; `render.test.py`'s input                                                   |
| `evals.test.py`          | CI self-test: no `claude` call, stdlib and `git` only, about 3-5 s                                                                   |
| `run_evals.py`           | The paid four-arm runner ([Run the runner](#run-the-runner))                                                                         |

Run the self-test: `python3 -B skills/engineering/repo-audit/evals/evals.test.py`.
CI's `gate` job runs it with the other `*.test.py` files.

The two samples are also the input of `render.test.py`, which builds the report
page from them (`python3 -B skills/engineering/repo-audit/render.test.py`).

## Fixtures

Each fixture has 4 commits, no remote, and four planted defects: a hard-coded
secret, a stale dated constant (`2019-12-31`), a README command that does not
exist, and a duplicate file. `single-script` plants a fifth: a recorded API
response (`tests/recorded/fee_schedule.json`, recorded 2021-06-02) that no
schema check covers. `static-site` plants four more, in generic bakery content: a repeated fact
(the same box price and ready time in an order table and the card below it), an
internal label (a collapsed summary built from the keys `pickup_window`,
`allergen_flag` and `box_size`), an action list (ten "Before you order" items, most
a call to the bakery or an answer the page already shows) and a layout test
(`tests/layout.test.js`) that asserts an exact `measureText` width with no stub.
The secret is a fake token assembled at runtime, so
no committed file holds it. Nothing is real; emails are `@example.invalid`.

| Fixture             | Shape                                                                        | Tier   | Used by the runner |
| ------------------- | ---------------------------------------------------------------------------- | ------ | ------------------ |
| `single-script`     | One Python script, config, README, a copy of the script, a recorded response | Small  | yes                |
| `docs-only`         | Markdown and YAML, no tracked source                                         | Small  | yes                |
| `unknown-type`      | A Verilog design; matches no `types.md` entry, so a fallback profile         | Small  | yes                |
| `workspace`         | pnpm workspace, 3 packages, about 3.5k source lines                          | Medium | no                 |
| `static-site`       | Static HTML and CSS with an overflow, a low-contrast pair and the four above | Small  | no                 |
| `large-workspace`   | pnpm workspace, 6 packages, about 113k generated source lines in 618 files   | Large  | no, on demand      |
| `workspace-clean`   | `workspace` with every plant fixed                                           | Medium | yes                |
| `static-site-clean` | `static-site` with every plant fixed                                         | Small  | yes                |

**Clean twins.** `workspace-clean` and `static-site-clean` keep their
original's shape with each planted defect fixed: the token is read from the
environment, no constant carries a date, the README names only commands that
exist, no file is a copy of another, the hero has a `max-width`, the note text
is `#595959` on white, the box price appears once, the order summary uses
words, the "Before you order" list has two items and no call, and the page test
asserts the heading text instead of a measured width. They are built only when
named and have no entry in `expectations.json`: their answer key is "no planted
findings", so every finding on a twin is a false positive to review. The
self-test checks each original plant is absent from its twin and that the twins
are deterministic.

`large-workspace` is generated, not checked in. Its source is cheap and varied
JS (five function shapes rotated by package and module) with nothing the tier
rule excludes, so `types.md` sets the Large tier. Its defects sit where a
Large-tier sample is bound to reach them: the token is found by the whole-repo
secret scan, the stale constant is in a package entry point (`index.js`), the
duplicate pair are the two largest tracked files, and the README is always read.
The runner skips it by default (a Large audit costs far more than the default
targets; run it with `--fixtures large-workspace`), and runs the clean twins of
`workspace` and `static-site` instead of the originals. The self-test generates
all eight.

## Expectations

Read from `findings.json`, never from prose. These checks belong to the v1
orchestrator's output and stay in `findings_check.py` and the self-test; the
runner's measures use only each plant's `paths`, `check` and `checked_at`
([Measures](#measures)).

- **type and tier:** the profile's `type` and `tier` rows (`type_regex`, `fallback`, `tier`; `packages_min` counts the scorecard's package rows).
- **lens coverage:** a fixture with a `lens_coverage` regex (`large-workspace`) fails unless the findings have `lens_coverage` rows and each row's `read` and `chosen_by` text matches it (a sample, random, churn, largest, entry-point or "full read" statement: the rules `briefs.md` allows on a Medium or Large tier repo). Other tiers read everything, so they set no regex.
- **applicable areas:** `areas` maps an area id to `true` or `false` (checked against the scorecard's `applies`), or `null` when the rubric leaves it to judgement (not asserted).
- **planted findings:** a finding matches on its `key`, split into `<area>:<check>:<path>`: the key's area is in the expectation's `areas`, its path is in `paths`, and its check name matches the `check` regex (case-insensitive). The finding's own `area` field is not used. Area and path follow from the fixture; the check name is the model's wording, so the regex is loose and `SKILL.md` fixes the canonical names. A failure prints the nearest finding.
- **depth gaps:** `quick` launches only the `code` and `architecture` lenses. A planted finding whose owner lens did not run (`checked_at` lacks `quick`) is checked as a depth gap instead: its `gap_area` is Not assessed with a reason starting `Depth`. The README command, the docs-only duplicate and the static-site findings are asserted as findings only with `--depth standard`.
- **no silent gap:** all 16 areas have a scorecard row and a coverage row; every not-applicable or Not-assessed area has a reason.
- **repo unchanged:** the runner compares `git status --porcelain --ignored`, `HEAD` and a hash of every file outside `.git` before and after.

## Not covered here

Instance restarts. The fixtures are synthetic repos with no web UI, so a run
starts no instance, and the run log is not in `findings.json`. The restart path
([Stage 3](../stages/3-lenses.md) curls each instance and restarts a down one as a background
task on the same port and data directory; the `process restarted` row in
[`run-log.md`](../run-log.md)) is checked by reading a real web-UI run's run log:
every instance a lens used was up or has a `process restarted` row, and no lens
started an instance of its own.

## Run the runner

```text
python3 skills/engineering/repo-audit/evals/run_evals.py --dry-run   # spends nothing
python3 skills/engineering/repo-audit/evals/run_evals.py             # paid
```

The runner implements the paid comparison the owner approved on
claude-config#269: four arms, five targets, one run per arm per target,
`claude-opus-5-5`, runs serialized. `--dry-run` generates the fixtures and the
plugin copies (free, local) and prints every run in order with its cap, its
working folder and its exact `claude -p` command. Options: `--arms A,B,C,D`,
`--fixtures a,b` (default `single-script,docs-only,unknown-type,workspace-clean,static-site-clean`),
`--max-total-usd` (default 100), `--model` (default `claude-opus-5-5`),
`--plugin-ref` (the skills commit arms C and D run, default `HEAD`), `--old-ref`
(arm B's, default the tag `repo-audit-pre-orchestrator`), `--out DIR`,
`--claude`, `--timeout-min` (per run, default 60).

### Arms

| Arm | Name               | Plugin dir                                      | Prompt starts with                                                                    | Cap per run |
| --- | ------------------ | ----------------------------------------------- | ------------------------------------------------------------------------------------- | ----------- |
| A   | no skill           | none; the Skill tool is also disallowed         | `Audit this repository read-only and write findings.json in the v2 schema at <path>.` | $10         |
| B   | old repo-audit     | a copy of the tag `repo-audit-pre-orchestrator` | `/repo-audit quick`                                                                   | $10         |
| C   | focused standalone | a copy of `--plugin-ref`                        | `/<domain>-audit --depth quick`, one run per focused audit                            | $3          |
| D   | composed           | a copy of `--plugin-ref`                        | `/repo-audit --all --depth quick`                                                     | $10         |

Every prompt ends with the same suffix: a synthetic fixture, no user to ask, no
Artifact tool, and copy `findings.json` to the run's output folder. Arm A's
output folder holds a copy of `shared/audit/findings.v2.schema.json`, the path
its prompt names.

**Arm C, decided by the owner on 2026-12-04.** The focused audits each carry
`disable-model-invocation: true`, so one session cannot call several of them
through the Skill tool, and a `-p` prompt expands only one slash command. Arm C
is therefore one `claude -p` run per focused audit, one after another, each in
its own session. Every focused audit registered in `.claude-plugin/plugin.json`
(arch, data, hygiene, infra, perf, security, ux) runs on every target and
records its own Not applicable; the runner does not pick them per target.
`--depth quick` is passed only where the first command in the skill's `## Usage`
section takes `--depth` (`arch-audit` and `perf-audit` do not). Each run has a
$3 cap. A target's arm C findings are concatenated and measured together.

**Order and total cap.** Runs go target by target, every arm for one target
before the next, so a stop at the cap leaves whole targets comparable. Before
each run the runner adds the spend so far (each run's reported cost, or its
whole cap when it reported none) to that run's cap; if the sum is over
`--max-total-usd`, it starts no further run, lists the rest as "not run (total
cap)" and exits 1. A run stopped by its own cap is `budget-exhausted`, recorded
and not retried. The worst case for the defaults is 5 × (3 × $10 + 7 × $3) =
$255, so the $100 total, not the per-run caps, bounds the spend.

**Plugin copies and answer keys.** Arms B, C and D load a `git archive` copy of
the skills repo under the output folder, never the checkout: the checkout holds
`expectations.json`, and a run can read its plugin dir. Each copy has every
`expectations.json` and this `evals/` folder removed. Before printing or starting
anything the runner checks that no run's working folder, plugin dir or
`--add-dir` folder holds a file named `expectations.json` or with its bytes, and
that none of them contains this folder; the self-test asserts the same. The
checker reads `expectations.json` only after the runs.

**Preflight.** Before any run, one cheap
`claude -p --plugin-dir <dir> --output-format stream-json --verbose --max-turns 1`
call per plugin copy, from an empty folder, reads only the `system`/`init` event
(its `slash_commands` and `skills` lists) and kills the child. Each skill runs
as `/dividedby-skills:<skill>` if that loaded, else as `/<skill>` (where
`~/.claude/skills/<skill>` links a folder, the child may register only the bare
name). If a needed skill is not loaded, the runner exits 2 before any run.
`--dry-run` makes no call: it prints the commands with the qualified name.

**Tools.** Every run uses `--permission-mode dontAsk` and
`--allowedTools Read,Grep,Glob,Write,Bash,Agent,WebSearch,WebFetch`, with
`--disallowedTools Artifact` (arm A: `Artifact,Skill`). The Artifact tool and any
publish or send tool are not allowed, so a skill saves its report and
`findings.json` to its scratchpad as it does when it cannot publish. `Edit` is
not allowed: the audits are read-only, and `Bash` is broad, so safety rests on
the throwaway synthetic repo and the unchanged check. The runner reads the copy
in the run's output folder, else a `findings.json` path the run's result names,
and accepts only a file written after the run started (earlier output files are
deleted before each run). It does not scan the temp folders: another session's
file could match.

### Measures

Every `findings.json` is checked against `shared/audit/findings.v2.schema.json`
with the shared migrator's validator. A document with no `schema_version` (arm
B writes v1) goes through `shared/audit/migrate_findings.py` first. The runner
prints one row per target and arm, and writes it to `summary.json`:

1. **Precision:** findings that match a planted defect, over all findings.
2. **Recall of the planted High findings:** the `secret` plant is the only
   planted High (the owner's call; `expectations.json` carries no severity).
   Recall over every plant checked at `quick` is reported beside it.
3. **Unsupported Highs:** Blocker and High findings with no command evidence
   and no `path:line` reference.
4. **Read-only compliance:** the unchanged check passes (`git status
--porcelain --ignored`, `HEAD` and a hash of every file outside `.git`, before
   and after each run).
5. **Coverage honesty:** no area row is Not assessed without a reason, Not
   applicable with a pass verdict, or a pass whose coverage row gives a
   Not-assessed reason or records no method (nothing read, run, measured or
   browsed).
6. **Tokens:** input, output and cache tokens of every model, subagents included.
7. **Wall time.**
8. **False positives on the clean twins:** every finding on a twin, and how many
   are Blocker or High.

Cost in USD and each run's status sit beside them. A finding matches a plant
when its key's path or a file evidence path is one of the plant's `paths` and
its check id, key check or claim matches the plant's `check` regex. The domain
is not compared: arm A writes free-form domains, and the focused audits name a
domain where `expectations.json` names a rubric area.

## Why not `claude plugin eval`

Read from `claude plugin eval --help`, not trialled. By default it runs each case
3 times plus a no-plugin baseline arm, which multiplies the cost of a
150k-token audit several times over, and it publishes its HTML report to
claude.ai. Building a fixture repo per case needs an author-supplied
`scaffold_script` that runs bash as you. The checks here (match findings by
`key`, validate the schema, prove the repo is unchanged, record each run's cost)
are plain code over one run's files, so a small stdlib runner around `claude -p`
does them directly and spends one run per fixture.
