Skills are organized into bucket folders under skills/:

    engineering/ — daily code work

Each skill is registered in `.claude-plugin/plugin.json` (`skills[]`) and linked from the top-level `README.md` with a one-line description — enforced by the `check-skill-registration` Stop hook.

`shared/audit/` holds files authored once for the audit skills (the findings schema v2, its migrator, the migration matrix and `sources.md`, the source registry); they are not skills and are not registered.

A bucket's own `README.md` is **not** required by default. Add one only when either: (a) the repo has ≥3 buckets and the top-level README is getting long, or (b) a single bucket holds ≥3 skills and a localized index aids navigation.

## Checks

- `pnpm format:check` (Prettier; `pnpm format` fixes) and `ruff format --check .` — both run in CI (`.github/workflows/format.yml`).
- Hook and script self-tests: `python3 .claude/hooks/check-skill-registration.test.py`, `python3 .claude/hooks/destructive-git-guard.test.py`, `python3 docs/agents/labels.test.py`, `python3 skills/engineering/mac-activity/scripts/snapshot.test.py`, `python3 skills/engineering/repo-audit/scrub.test.py` (the `repo-audit` publish scrub, `scrub.py`), `python3 skills/engineering/repo-audit/render.test.py` (the `repo-audit` page builder, `render.py`), `python3 skills/engineering/repo-audit/links.test.py` (every relative Markdown link and `#anchor` in the `repo-audit` folder resolves), `python3 skills/engineering/repo-audit/evals/evals.test.py` (the `repo-audit` fixture generator and `findings.json` schema check; `run_evals.py` in that folder is the paid on-demand runner, not run in CI), `python3 skills/engineering/hygiene-audit/evals/fixtures.test.py` (the `hygiene-audit` fixture generator, and its `expectations.json` checked against the v2 findings schema and the fixtures), `python3 skills/engineering/hygiene-audit/playbook.test.py` (the `hygiene-audit` deterministic checks in `checks.py`, run over those fixtures standalone and composed and over inline cases, and the playbook's catalog), `python3 skills/engineering/arch-audit/evals/fixtures.test.py` (the `arch-audit` fixture generator, and its `expectations.json` checked against the v2 findings schema and the fixtures), `python3 skills/engineering/data-audit/evals/fixtures.test.py` (the `data-audit` fixture generator, and its `expectations.json` checked against the v2 findings schema and the fixtures), `python3 skills/engineering/infra-audit/evals/fixtures.test.py` (the `infra-audit` fixture generator, and its `expectations.json` checked against the v2 findings schema, the CIS Docker version gating and the fixtures), `python3 shared/audit/migrate_findings.test.py` (the audit findings schema v2 and its v1 migrator), `python3 shared/audit/migration_matrix.test.py` (every `repo-audit` rubric area id has a destination in `shared/audit/migration-matrix.md`), `python3 shared/audit/status.test.py` (the audit check status and run state validators, and a failed scanner mapping to `error`), `python3 shared/audit/packaging.test.py` (the audit helper bundles resolve from a copied skill folder with the checkout absent, and `scripts/build-audit-bundles.py` builds and checks them), `python3 scripts/build-audit-bundles.py --check` (the committed `<skill>/shared/` bundles match `shared/audit/`; `gate.yml` runs it; run it without `--check` to rebuild). Plain `python3`, no pytest needed; CI's `gate` job runs every `*.test.py` under `.claude/hooks/`, `docs/agents/`, `skills/` and `shared/` as one step, and the Node tests below as another; lint and typecheck are separate jobs.
- Node helper tests: `node --test "skills/**/*.test.mjs"` (the `repo-audit` probe's pure helpers, no browser or install needed; the Node version `gate.yml` pins). CI's `gate` job runs it too.
- Python lint: `pipx run ruff==0.17.0 check .` (default rules plus `ruff.toml`, target `py39`); typecheck: `pipx run pyright==1.1.414` (basic mode, `pyrightconfig.json`). Both run in CI as the `lint-python` and `typecheck-python` jobs in `.github/workflows/gate.yml`; locally `uvx ruff@0.17.0 check .` and `uvx pyright@1.1.414` work too.

## Conventions

Cross-cutting rules that multiple skills follow. The rules themselves aren't
invokable — skills read them during their work (the Ideas bullet points at the
`idea-intake` skill, which is). See [`GLOSSARY.md`](./GLOSSARY.md) for vocabulary.

- **Issue tracker, labels, domain docs:** GitHub Issues via `gh` ([`docs/agents/issue-tracker.md`](./docs/agents/issue-tracker.md)); triage labels `needs-triage`, `ready-for-agent`, `ready-for-human`, `blocked`, `wontfix` ([`docs/agents/labels.md`](./docs/agents/labels.md)); single-context `GLOSSARY.md` + `docs/adr/` ([`docs/agents/domain.md`](./docs/agents/domain.md)).
- **Ideas:** Idea Inbox is issue #91 (label `idea-inbox`); protocol in [`docs/agents/idea-inbox.md`](./docs/agents/idea-inbox.md).
- **Skill editorial intent:** skills prescribe at the principle level; code examples are illustrative sketches, not literal rules. See [`docs/adr/0002-design-skills-prescribe-at-principle-level.md`](./docs/adr/0002-design-skills-prescribe-at-principle-level.md).
- **Invocation:** skills here are user-invoked orchestrators by default — each `SKILL.md` carries `disable-model-invocation: true`, so its description doesn't load into every session's context. A skill that must fire on a phrase (`idea-intake`) omits the flag.
- **Skill authoring:** composition patterns and worked editorial-judgement examples live in [`docs/agents/skill-authoring.md`](./docs/agents/skill-authoring.md). Read it when authoring a new skill or deciding whether to add a code example to an existing skill. Markdown style: [`CODING_STANDARDS.md`](./CODING_STANDARDS.md).
- **Changelog:** notable changes land in [`CHANGELOG.md`](./CHANGELOG.md) (Keep a Changelog; hand-maintained per [ADR 0034](./docs/adr/0034-fleet-changelogs-are-hand-maintained-and-llm-evaluated.md)). It tracks the published surface: the skills catalog (and, through 2.0.0, the `harness/` Python). Entry rubric: [`docs/agents/changelog-guideline.md`](./docs/agents/changelog-guideline.md).

## Code style

Formatting uses each tool's standard defaults; don't add style options or format by hand. Files format on edit through the post-edit hook. Check with `pnpm format:check`.
