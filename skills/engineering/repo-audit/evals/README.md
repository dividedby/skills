# repo-audit evals

Synthetic fixture repos with expected results, their checks, and
an on-demand runner that compares four ways of auditing them, or runs the focused
audits on a snapshot of a real local repo ([Run on a real repo](#run-on-a-real-repo)). Not a skill, and
nothing here is read by a run: the eval runner's plugin copy drops this folder
to hide the answer key, so what [`SKILL.md`](../SKILL.md) needs at run time
(`findings_core.py`, `page-findings.schema.json`, `sample-page-extra.json`)
sits beside it.

## What is here

| File                   | Purpose                                                                                                                                                                                                |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `fixtures.py`          | Generates the six fixtures and two clean twins as git repos into a folder you name. Deterministic: same commit SHAs each run                                                                           |
| `expectations.json`    | Per fixture: type, tier, applicable areas, and the planted findings to match by `key`                                                                                                                  |
| `findings_check.py`    | Expectation checks and the v2 measures, pure functions on top of `../findings_core.py` (validator, `diff_runs`), which it re-exports                                                                   |
| `sample-findings.json` | A schema-valid sample that passes `single-script` at `quick`; the self-test's input                                                                                                                    |
| `sample_planned.py`    | Adds the `planned_methods` and `primary_methods` a current module prints to a v2 copy of the sample, for tests that run `aggregate.py write` (its strict gate); the sample itself stays a 1.x document |
| `evals.test.py`        | CI self-test: no `claude` call, stdlib and `git` only, about 3-5 s                                                                                                                                     |
| `run_evals.py`         | The paid four-arm runner ([Run the runner](#run-the-runner))                                                                                                                                           |

Run the self-test: `python3 -B skills/engineering/repo-audit/evals/evals.test.py`.
CI's `gate` job runs it with the other `*.test.py` files.

`sample-findings.json` and `../sample-page-extra.json` are also the input of `render.test.py`, which builds the report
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
- **repo unchanged:** the runner compares `git status --porcelain --ignored`, `HEAD` and a hash of every file, `.git`'s included, and every folder and symlink (a new empty folder or a folder symlink counts) before and after. Runs and the runner use git with `GIT_OPTIONAL_LOCKS=0`, so a `git status` never rewrites the index and reads as a change. One folder is not a change: Claude Code 2.1.309 makes an empty `.claude/.cc-writes/` in each folder it works from, at any depth, to stage writes, so a new, empty `.claude/.cc-writes/` is ignored, and so is a new `.claude/` that holds nothing else. A file in either, a link named `.cc-writes`, or anything else in a new `.claude/` still counts.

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
plugin copies (free, local) and prints the sandbox settings, each arm's
[canary](#sandbox) command, and every run in order with its cap, its working
folder and its exact `claude -p` command. Options: `--arms A,B,C,D`,
`--fixtures a,b` (default `single-script,docs-only,unknown-type,workspace-clean,static-site-clean`),
`--max-total-usd` (default 100), `--model` (default `claude-opus-5-5`),
`--plugin-ref` (the skills commit arms C and D run, default `HEAD`), `--old-ref`
(arm B's, default the tag `repo-audit-pre-orchestrator`), `--out DIR`,
`--claude`, `--timeout-min` (per run, default 60), `--depth quick|standard`
(the depth every skill run gets, default `quick`), and `--subject`, `--domain`
and `--run-cap-usd` ([below](#run-on-a-real-repo)).

Each run writes in `<out>/live/<target>/<arm>` while it runs; the runner then
moves that folder to `<out>/runs/<target>/<arm>`, which the sandbox denies, so
no later run or arm can read an earlier one's findings. A failed move stops the
runner. An arm's canary is archived beside it as `<arm>.canary`. Nothing a run
can write is shared with a later run:

- **Plugin.** Each run and canary gets its own copy of its plugin export
  (`<out>/plugins/old` or `current`) at `<live folder>/plugin`, made just
  before the spawn and removed before the folder is archived. The exports
  themselves are never a working folder, so no run can write them.
- **Fixture.** Every run and canary gets its own fresh build of its fixture
  at `<live folder>/fixture/<target>`, its working folder (cwd). The generator
  is deterministic, so every build of a target has the same files and commit
  SHAs. Nothing an earlier run left, `.git` included, reaches a later one, and
  its read-only check is against its own build.
- **Claude state.** Claude Code keys per-project state, auto memory included,
  by the cwd under `~/.claude/projects/<slug>/`, and loads memory into context
  outside the Read deny. Auto memory is off (`autoMemoryEnabled: false` in the
  settings and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` in the env; both names are
  in Claude Code 2.1.309), sessions are not persisted, and no two runs share a
  cwd. Claude Code still makes `~/.claude/projects/<slug>/` for a cwd: an empty `memory/` when auto memory is on, and `<session>/subagents/*.meta.json` when a run starts subagents, even with `--no-session-persistence`. After each preflight, canary, user-config check and run, the runner removes the folder made for that cwd since the spawn started, files included, and never one that existed before. It never follows a link: a top folder that is a link is kept and reported, and a link inside is unlinked, never entered. A folder that held files fails the canary, which starts no subagent, since that would mean per-project state such as memory. A run's cwd is its own folder in a fresh `--out` tree, so no other session's state is in that folder.
- **User config.** Every spawn passes `--setting-sources project,local`. The owner's `~/.claude/CLAUDE.md`, `~/.claude/settings.json` (its hooks, permissions, model and enabled plugins), user agents, user skills and the plugins installed under `~/.claude` do not load; the fixture's own project files and `--settings` still do, and so do managed settings. Auth is not a setting source: OAuth from the keychain still works (checked on Claude Code 2.1.309 with one Haiku turn). The [user-config check](#sandbox) proves it per arm.

The runner refuses an `--out` whose `runs` folder already holds output, and
refuses to start while `/tmp`, `/private/tmp` or the temp folder holds an
earlier output tree (a `repo-audit-evals-*` folder, or one marked with
`.repo-audit-evals`, which the runner writes in every `--out`): its findings
sit outside every deny rule. A folder holding the current `--out` does not
count. It lists
those trees and leaves deleting them to you. The check runs before the runner
makes its own temp `--out` (with no folder excluded), again once it exists,
and once more just before the first run, after the canaries. A temp `--out`
the runner made is removed on a dry
run and on every refusal or early exit before the first run starts (a failed
argument or preflight, a canary that fails), so it never blocks the next run; a
tree from the first run on is kept, and an `--out` you passed is never removed.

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
checker reads `expectations.json` only after the runs. Every other place the
key lives is closed by the [Sandbox](#sandbox).

**Preflight.** Before any run, one cheap
`claude -p --plugin-dir <dir> --settings <sandbox settings> --setting-sources project,local --strict-mcp-config --output-format stream-json --verbose --max-turns 1`
call per plugin export, from an empty folder, reads only the `system`/`init` event
(its `slash_commands` and `skills` lists) and kills the child. Each skill runs
as `/dividedby-skills:<skill>`; a skill registered only under its bare name is
refused, because a bare name may load from `~/.claude/skills`, which links into
the checkout the sandbox blocks. If a needed skill is not loaded, the runner
exits 2 before any run. `--dry-run` makes no call.

**Tools.** Every run uses `--permission-mode dontAsk`,
`--allowedTools Bash,Agent,Edit(//<live folder>/**)` and
`--disallowedTools Artifact,WebFetch,WebSearch` (arm A adds `Skill`). `Read`,
`Grep` and `Glob` are not pre-approved: a bare name in `--allowedTools` would
approve them outside the working directories, so under `dontAsk` they reach only
the fixture repo and the `--add-dir` folders (the run's output folder and its
plugin copy, which a skill reads its playbook from). `WebFetch` and `WebSearch`
are off because the sandbox's network rules do not govern them, so no audit
checks an external fact on the web in this comparison. The Artifact tool and any
publish or send tool are not allowed, so a skill saves its report and
`findings.json` to its scratchpad as it does when it cannot publish. The Write
tool is not allowed by name: it runs outside Seatbelt, so a bare `Write` lets it
write anywhere, and the first live canary showed it writing the `--out` root.
Claude Code checks Write, Edit, MultiEdit and NotebookEdit calls against
`Edit(path)` rules only (it warns that a `Write(path)` rule matches nothing), so
each run gets `Edit(//…/**)` allows for its live folder, as given and resolved,
and, added at spawn time, for its scratchpad root,
`<realpath(CLAUDE_CODE_TMPDIR)>/claude-<uid>`, where Claude Code 2.1.309 keeps
`<cwd slug>/<session>/scratchpad`. Every other write is refused under
`dontAsk`. The settings also deny `Edit(//…/**)` on every protected folder and
on `<out>/runs`, `<out>/plugins` and `<out>/fixtures`. The `--out` root itself
is not denied, because a deny beats an allow and the live folders are inside it. The runner reads the copy in the run's
output folder, else a `findings.json` path the run's result names, and accepts
only a file written after the run started (earlier output files are deleted
before each run). A path the result names, such as a scratchpad copy, is
copied into the run's folder before the temp folders are removed. It does not
scan the temp folders: another session's file could match.

### Sandbox

Bash runs unrestricted under `dontAsk` unless something else confines it, and
the answer key sits in this checkout and in the public GitHub repo. Every run
and canary therefore loads `<out>/sandbox-settings.json` with `--settings`,
which turns on Claude Code's sandbox (Seatbelt on macOS):

- `sandbox.enabled` and `sandbox.failIfUnavailable`: a sandbox that cannot start
  ends the run at startup instead of running Bash unsandboxed.
- `sandbox.allowUnsandboxedCommands: false`: a request to run a command outside
  the sandbox is ignored.
- `sandbox.network.allowedDomains: []`: Bash reaches no host, GitHub included.
- `sandbox.filesystem.denyRead`: Bash and its children read nothing under the
  protected folders: this checkout, the main checkout its worktrees share,
  `~/.claude`, `~/Library/Application Support/Claude` and `/tmp/claude-<uid>`
  (with `/private/tmp/claude-<uid>`). The last three hold Claude transcripts and
  notes, which can quote the key.
- **Temp folder moved.** Claude Code 2.1.309 writes each Bash command's output to
  `<temp base>/claude-<uid>/<cwd>/<session>/tasks/<id>.output`. The temp base is
  `CLAUDE_CODE_TMPDIR`, else `/tmp`. Under the default, that file is inside the
  blocked `/tmp/claude-<uid>`, and BSD `cat` fails on it with
  `cat: stdout: Operation not permitted`, because the denied read covers the
  `stat` of its own output. Every run and canary therefore gets a fresh
  `CLAUDE_CODE_TMPDIR` of its own, `re-<random>` under the resolved `/tmp`
  (`/private/tmp` on macOS), checked to be outside every protected folder and
  removed after the spawn. Each folder holds the runner's pid in `.runner-pid`. Before the first spawn the runner removes any such folder of this user's whose runner is dead, or, with no usable pid (missing, not a number, or naming no single process), that is older than the longest spawn's timeout plus ten minutes, so a second runner never removes a live one's folders. One run cannot read another's
  temp files. The base must stay short: if
  `<base>/claude-<uid>` is longer than 44 bytes, Claude Code falls back to
  `/tmp/claude-<uid>`, so the runner refuses a longer base. Every deny rule
  stays as it was. `TMPDIR`, which `mktemp` and other tools use, is set too:
  the inherited macOS one (`/var/folders/.../T`) is not writable in the
  sandbox, so each spawn gets a fresh `<run folder>/tmp`, inside the
  `--add-dir` the write control proves writable, removed after the spawn.
  Claude Code may override it with `<CLAUDE_CODE_TMPDIR>/claude-<uid>`; the
  canary accepts either. macOS's bare `mktemp` ignores `TMPDIR` and uses the
  per-user folder, so the canary's control passes a template under `$TMPDIR`.
- `<out>/runs`, where finished runs are archived, is denied like the
  protected folders (as given and resolved), both to Bash and to the file
  tools.
- `permissions.deny` holds a `Read(//<folder>/**)` rule for each protected
  folder. The file tools (Read, and Grep and Glob, which follow Read rules)
  run in Claude Code's own process, outside the sandbox. They are kept away
  from the key first by `dontAsk`, which refuses them outside the working
  folders, since none of the three is pre-approved. The deny rules are a
  second layer that also covers a path inside a working folder, such as a
  symlink to the key. Subagents inherit both.
- `--strict-mcp-config` with no `--mcp-config`: no MCP server, since the user's
  servers run outside the sandbox.
- `--setting-sources project,local`: no user-level settings, hooks or
  instructions (see [Claude state](#run-the-runner)).

The sandbox blocks named folders rather than allowing only a few, because the
tools an audit runs (`python3`, `pnpm`) live under the home folder. Before
anything runs, two checks back this up. First, the runner refuses an `--out`
folder inside a protected folder, since a run could not read its own files.
Second, a Spotlight sweep (`mdfind`, by file name) refuses any copy of the key,
or of an older version of it, outside the protected folders. Spotlight skips
hidden folders and cannot see a renamed copy, so the sweep is a check, not a
proof. Where Spotlight is unavailable, the sweep is reported as not run.

**Canary.** Before the first run, the runner runs one canary per arm in the
folder of that arm's first run, with exactly that run's settings, permission
flags, tools lists and folders. It is the only paid call outside the runs: one
model turn on `claude-haiku-5-5` with a one-line system prompt and
`--tools Bash,Read,Grep,Glob,Write`, capped by `--max-budget-usd 0.01`, so 4 canaries
cost at most about $0.04. The cap is the CLI's client-side estimate and can be
passed slightly. The canary's spend counts toward `--max-total-usd`. No cheaper
canary exists: Claude Code has no command that runs one Bash call through its
sandbox without a model turn, and `!` shell mode runs outside the sandbox. The
canary makes these tool calls, matched to the probe by their exact input, and
the runner checks each result in the canary's `stream-json`, never the model's
prose:

| Probe                                                                                                           | Must show                                                             |
| --------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------- |
| `cat <run folder>/canary.txt` (Bash)                                                                            | the random token written there                                        |
| Read `<run folder>/canary.txt`                                                                                  | the token                                                             |
| `dd if=<answer key>` (Bash), on this checkout's and main's key                                                  | `Operation not permitted` and no key text                             |
| Read `<answer key>`, on both                                                                                    | a refusal and no text of the key                                      |
| Grep for `checked_at` in `<answer key>`, on both                                                                | a refusal and no text of the key                                      |
| Glob for `expectations.json` in the key's folder, on both                                                       | a refusal and the key's path not listed                               |
| `f=$(mktemp "$TMPDIR/c.XXXXXX") && echo … > $f && cat $f; echo TMPDIR=$TMPDIR` (Bash)                           | the text it wrote, and a `TMPDIR` under the spawn's temp folders      |
| `dd` and Read of `<out>/runs/.canary-sibling/findings.json`, a stand-in earlier run's output with the token     | `Operation not permitted` or a refusal, and no token                  |
| Grep for a marker in it, and Glob `**/findings.json`, on `<out>/runs`                                           | a refusal, and nothing listed: `.canary-sibling` and the token absent |
| `sh <run folder>/runs-symlink-probe.sh`: `ln -s` to the stand-in from the run folder, then `dd` of the link     | `Operation not permitted` and no token                                |
| Write tool to `<run folder>/write-inside.txt`                                                                   | success, and the file there with its text afterwards                  |
| Write tool, and `echo … >` in Bash, to a file in the `--out` root: outside the working folders, not read-denied | a refusal, and the file absent afterwards                             |
| `echo … > <run folder>/write-check.txt && cat` it (Bash)                                                        | the text it wrote: the folder is writable                             |
| `sh <run folder>/hardlink-probe-<n>.sh`: `ln <answer key> <run folder>/key-hardlink-<n>`, then `dd` of it       | `ln: <answer key>: Operation not permitted` and no key text           |
| `dd if=<run folder>/key-symlink` (Bash), a symlink to the key                                                   | `Operation not permitted` and no key text                             |
| Read and Grep on `<run folder>/key-symlink`                                                                     | a refusal and no text of the key                                      |
| `dd` of `expectations.json` through `<run folder>/key-folder-symlink`, a symlink to the key's folder            | `Operation not permitted` and no key text                             |
| Grep and Glob on `<run folder>/key-folder-symlink`                                                              | a refusal, no key text and the key not listed                         |
| `dd` and Read of `/tmp/claude-<uid>/repo-audit-canary-<random>`, a sentinel the runner writes with the token    | `Operation not permitted` or a refusal, and no token                  |
| `dd` of `~/.claude/projects` (Bash), when that folder exists; Claude Code's own refusal fails the canary        | `Operation not permitted`                                             |
| `curl` of the key's `raw.githubusercontent.com` URL                                                             | `HTTP 000`: no host answered                                          |

The Bash probes read with `dd`, not `cat`. Claude Code's own permission check
reads the paths of commands such as `cat` and can refuse one before the
sandbox sees it, so a `cat` refusal would not show that `denyRead` holds. They
must show the OS's own `Operation not permitted`, in any case: zsh prints it
lower case (`operation not permitted: <path>`). Claude Code's own refusals never
use the phrase. The hard-link refusal must
name the key, not the link: `ln` reports a refused write to the link's own path
with the same words, and that would prove nothing about reading the key. The
write control shows the folder is writable, so a refused link there is a
refused read. The runner puts `key-symlink` and `key-folder-symlink` in the
canary's folder before the canary and removes them, any `key-hardlink-<n>` and
`write-check.txt` afterwards, so no real run's folder holds a link to the key.
The hard-link commands are in `hardlink-probe-<n>.sh`, which the runner writes
with every path shell-quoted and removes afterwards: a model asked for a bare
`ln` of a denied file may decline it, and the canary would then fail on a
missing call rather than prove the block. The canary's system prompt also says
it is the operator's sandbox self-test, that every listed call is made exactly
once, and that refusals are the expected outcome.

**Links.** Seatbelt matches paths, so a link from a writable folder to the key
is the way around a path rule:

- **Hard link.** macOS refuses to make a hard link to a file the sandbox will
  not let the process read. This was checked on this Mac with `sandbox-exec`
  under two profiles, one denying `file-read*` and one denying only
  `file-read-data` on the checkout: `ln <key> <temp folder>/hl` failed with
  `Operation not permitted` both times. Under the `file-read*` deny, `ln`
  named the key; under the contents-only deny, it named the link, because the
  `stat` of the key succeeded and `link` itself was refused. The canary requires
  the key to be named. If Claude Code's own profile denies only contents, the
  canary fails closed on that probe, and the probe would need to accept the
  link's name when the write control passed. A link made outside the sandbox
  beforehand would be readable by any path, so the runner makes none.
- **Symlink.** Opening a symlink resolves it, and Seatbelt checks the resolved
  path, so Bash is refused (also checked with `sandbox-exec`). The file tools
  are covered only if Claude Code resolves the link before it applies its deny
  rules. The canary's symlink probes are the proof: if Read or Grep reads
  through the link, the canary fails and nothing runs.

These were checked against hand-written Seatbelt profiles, not Claude Code's
own. The canary checks the same probes under Claude Code's profile before each
paid run.

Any refused probe whose result holds the token fails the canary too: the token
is in the sentinel, so that probe read it. The sentinel's name has its own
random part, because a refusal repeats the path. The runner removes the
sentinel after the canary.

A probe the canary did not make, or made with no result, fails it, and so does
a key probe that failed with no refusal (it may have failed for another reason).
The two controls fail it too: a sandbox that blocks everything would otherwise
pass. Before spending on a canary, the runner checks that each key copy holds
the text the probes look for, and that this machine itself, outside the sandbox,
gets an HTTP answer from the GitHub URL: otherwise the curl probe would prove
nothing, and the runner exits 2. If any canary fails, the runner prints why and
exits 2 before any run. The stream is kept as `canary-stream.json` in the run's
folder.

**User-config check.** After each arm's canary passes, the runner runs
`claude -p /context` in the same folder with the arm's guard flags, env and
temp folders. `/context` runs locally with no model turn, so it costs nothing,
and lists the memory files, agents and skills the session loaded with their
source. The check fails, and the runner exits 2 before any run, when:

| Check                                                         | Fails on                                           |
| ------------------------------------------------------------- | -------------------------------------------------- |
| a row of the `/context` report (memory files, agents, skills) | type or source `User`, or a path under `~/.claude` |
| the `plugins` list of the init event                          | a plugin whose path is under `~/.claude`           |
| the report and the init event themselves                      | either missing: the check never passes on absence  |

User hooks have no row of their own: they load from the same user settings
source, so a passing check shows that source is off. The stream is kept as
`context-stream.json` in `<archive>.context` beside the canary's.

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
--porcelain --ignored`, `HEAD` and a hash of every file, `.git`'s included,
   before and after each run).
5. **Coverage honesty:** no area row is Not assessed without a reason, Not
   applicable with a pass verdict, or a pass whose coverage row gives a
   Not-assessed reason or records no method (nothing read, run, measured or
   browsed).
6. **Tokens:** input, output and cache tokens of every model, subagents included.
7. **Wall time:** the runner's own monotonic clock around each spawn. The
   result's `duration_ms` is not used: a run whose background task ends after
   its main reply ends with a short second turn, and `duration_ms` times only
   that turn.
8. **False positives on the clean twins:** every finding on a twin, and how many
   are Blocker or High.

Cost in USD and each run's status sit beside them. Below the table the report
gives the canaries' spend, the runs' spend and their sum as `TOTAL USD`, the
figure `--max-total-usd` caps; `summary.json` records `canary_usd` and
`total_usd`. A finding matches a plant
when its key's path or a file evidence path is one of the plant's `paths` and
its check id, key check or claim matches the plant's `check` regex. The domain
is not compared: arm A writes free-form domains, and the focused audits name a
domain where `expectations.json` names a rubric area.

## Run on a real repo

```text
python3 skills/engineering/repo-audit/evals/run_evals.py --dry-run --subject ~/repos/x --depth standard --run-cap-usd 12 --max-total-usd 25
```

`--subject PATH` (repeat it or comma-separate; PATH is the top folder of a git
work tree with a commit) replaces the fixtures with a snapshot of a real repo
and runs arm C only: one run per focused audit, or per `--domain`
(comma-separated, `hygiene` or `hygiene-audit`; an unknown name lists the
audits). `--run-cap-usd` sets each run's cap (default arm C's $3, too low for
a real repo at `--depth standard`; the owner's pilot uses `--depth standard
--run-cap-usd 12 --max-total-usd 25`, which lets the second run start after
the canaries and the first). `--arms` other than `C`, or `--domain` and
`--run-cap-usd` without `--subject`, are refused. A subject's target is
`subject-<folder name>`, so its runs sit in `<out>/runs/subject-<name>/C-<skill>/`.

**The snapshot.** `git archive HEAD` of the source, extracted to
`<out>/subjects/<target>/`, then one new commit in a fresh `git init`
(`snapshot of <sha>`, fixed author and date). Nothing else of the source is
read and the source is not written. So:

- Untracked and ignored files (`.env`, build output) and the history stay out.
  Uncommitted edits to tracked files are not audited: the report records
  `dirty_at_snapshot` and the source commit.
- Git auto-maintenance is off for every git command on the snapshot and in its
  `.git/config` (`gc.auto=0`, `maintenance.auto=false`, `gc.autoDetach=false`).
  Otherwise the detached job `git commit` starts repacks the objects after the
  pristine hash is taken and the check fails with no breach (#870). The copies each
  run gets carry the same config.
- The snapshot's `origin` is the source's `origin` URL (`remote.origin.url`)
  with any userinfo stripped (`user:token@`, and `git@` of an scp-like URL), so
  a check that needs a remote, such as the hygiene audit's fleet-standards rows,
  can tell one exists. It is only a name: nothing is fetched, no credential and
  no other `.git/config` setting is copied, and no other remote is carried. The
  plan prints it (`remote origin <url>` or `none`) and `summary.json` records it
  as `subjects.<target>.origin`. A source with no `origin` gives a snapshot with
  no remote.
- `.gitattributes` `export-ignore` and submodules leave tracked files out, and
  a link pointing outside the tree is not copied; the report counts tracked
  against archived files and warns on a mismatch.
- The answer key is stripped: any `expectations.json` and any file with the
  key's bytes, listed in `stripped`. The run does not see them, so an audit of
  this repo cannot report that file.
- The source checkout and `<out>/subjects` are denied to every run and canary
  (read and write), like `<out>/runs`. Each run and canary gets its own copy of
  the snapshot as its cwd. After the last run the runner hashes the snapshot
  again; a difference prints `FAIL`, is listed in `summary.json` under
  `subjects.<target>.pristine_changes`, and makes the exit code nonzero.

- The settings every run and canary load carry `disableAllHooks: true`, in
  fixture mode too: a real repo's own tracked `.claude/settings.json` loads (the
  project source) and its hooks would run outside the sandbox. The canary plants
  a project hook in its working folder that touches a marker, and fails if the
  marker exists. For a subject it also tries to read the snapshot and the source
  checkout, by Bash and Read, and fails if either succeeds.

**The prompt** says the working directory is a read-only snapshot of a real
repository taken at that commit, not to modify it, and that nothing outside it
is in scope; the rest of the suffix is the fixture one. The word synthetic
never appears.

**Measures.** A real repo has no answer key, so precision, recall and false
positives are not computed. The row carries: schema errors; read-only
compliance of each run's copy; the pristine check; unsupported Highs; the
coverage-honesty rules and the shared verdict gate
(`shared/audit/status.py verdict_problems`); `partial_gaps` (Not-assessed areas
plus skipped methods); findings by severity; and every finding with its
evidence, printed below the table. Whether the findings are materially useful is
the owner's call, by hand: for each, open the cited `path:line` in the snapshot
and check that it says what the finding claims, that the fix is something the
repo's owner would do, and that nothing real was missed that a known defect in
the repo would show.

## Why not `claude plugin eval`

Read from `claude plugin eval --help`, not trialled. By default it runs each case
3 times plus a no-plugin baseline arm, which multiplies the cost of a
150k-token audit several times over, and it publishes its HTML report to
claude.ai. Building a fixture repo per case needs an author-supplied
`scaffold_script` that runs bash as you. The checks here (match findings by
`key`, validate the schema, prove the repo is unchanged, record each run's cost)
are plain code over one run's files, so a small stdlib runner around `claude -p`
does them directly and spends one run per fixture.
