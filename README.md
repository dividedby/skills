# Skills

My personal Claude Code skills.

This repo is the public, versioned skill catalog and the decisions behind it. Fleet conventions that other repos follow (labels, issue tracker, changelog) live here too. My private runtime config, agents, hooks and fleet standards live in `dividedby/claude-config` (the home repo).

## Install

```bash
pnpm dlx skills@latest add dividedby/skills
```

Pick the skills you want when prompted. Re-run to update.

`repo-audit` reads the audit modules as sibling folders. Install and update it together with every audit skill you use (`arch-audit`, `data-audit`, `hygiene-audit`, `infra-audit`, `perf-audit`, `security-audit`, `ux-audit`): a module left at an older version writes coverage rows that `repo-audit`'s verdict gate refuses. `test-audit` and `research-audit` are modules with no `SKILL.md`, so this installer does not offer them; the plugin carries them, and without the plugin their domains are Not assessed ("module unavailable"). Updating the plugin updates everything at once.

## Skills

### Design

- **[stat-graphic](./skills/design/stat-graphic/SKILL.md)** — Build a shareable stat graphic (sports card, player splits, projection, award post) in HTML rendered to PNG: finds candidate photos and logos and asks which to use, cuts the subject out locally without retouching, and composes a full-bleed, layered card with every figure typed as live text, then judges and redoes it at phone size.

### Engineering

- **[arch-audit](./skills/engineering/arch-audit/SKILL.md)** — Read-only audit of where a repo's structure makes a change or a failure harder than it has to be: quality goals, boundaries, dependency direction, import cycles, change coupling, state ownership, failure isolation and test seams; a cycle or a co-change pair is a lead and never High until its consequence is shown, the diagram is inline SVG generated from the parsed imports and checked against them, and it writes a version 2 `findings.json` and a short report.
- **[council](./skills/engineering/council/SKILL.md)** — Convene a blind, diverse multi-persona panel (Falsifier, Minimalist, Pragmatist + conditional seats) that returns a synthesized second opinion plus the dissent the chair did not adopt; one blind parallel round plus a chair synthesis on the built-in Workflow tool.
- **[data-audit](./skills/engineering/data-audit/SKILL.md)** — Read-only audit of whether the data a repo ingests, scrapes, syncs and calculates stays true and says so when it cannot: schema drift, duplicates on retry, partial pages, time-zone and rounding boundaries, stale data stamped fresh, and a partial source that wipes valid data; external facts (program and tax values) are checked against their official source for the year they apply to, each with its source URL, effective year and revision read, and it writes a version 2 `findings.json` and a short report.
- **[hygiene-audit](./skills/engineering/hygiene-audit/SKILL.md)** — Read-only audit of whether a maintainer or an agent can understand, verify and maintain a repo against its own policies: onboarding, documented-command drift, agent readiness, CI wiring, lockfiles, leftover file copies and, for fleet repos, the fleet standards; never runs the repo's code, and writes a version 2 `findings.json` and a short report.
- **[idea-intake](./skills/engineering/idea-intake/SKILL.md)** — Where a new idea or issue lands in any repo: "file an idea" appends an enriched row (idea, context and links, why) to the top of the repo's Idea Inbox issue without scoping it; "file a tracked issue" or a plainly-scoped bug files a `needs-triage` issue. REST only.
- **[infra-audit](./skills/engineering/infra-audit/SKILL.md)** — Read-only audit of whether a repo's infrastructure can be run, recovered and changed safely: Compose service privileges, CIS Docker rows used only when the declared Docker version matches the benchmark edition, OpenTofu validation in scratch, ops readiness (health signals, failure notice, runbooks, documented configuration, update tool, version pinning), the CI cost review from a supplied run-history export (it never calls `gh`), and `hadolint` and `trivy config` results; drift, deployed TLS, backup history and restore evidence stay not assessed without an approved collector, and it writes a version 2 `findings.json` and a short report.
- **[mac-activity](./skills/engineering/mac-activity/SKILL.md)** — Find what's slowing a Mac or eating its memory: read-only inventory by app and Claude session, questions to the running sessions, a leak check that separates evidence from size, and a ranked list the owner approves item by item.
- **[perf-audit](./skills/engineering/perf-audit/SKILL.md)** — Read-only audit of whether a web page got slower than the noise of measuring: lab runs against local instances only, with workload, oracle and budget set before any tool runs and an A/A noise band, so a change inside noise is inconclusive and never a finding or a pass; every measurement records its tool, versions, runs and spread, and it writes a version 2 `findings.json` and a short report.
- **[repo-audit](./skills/engineering/repo-audit/SKILL.md)** — Read-only audit of a repo's code, design, repo hygiene and docs, fleet standards, and market: parallel lens agents, every high finding verified at its source, published as one private report page with screenshots, mockups (only when a design finding is High or worse) and a Now/Next/Later plan.
- **[security-audit](./skills/engineering/security-audit/SKILL.md)** — Read-only audit of where an attacker, or a user acting beyond their rights, can cross a trust boundary in a repo and whether a control stops them, built on OWASP ASVS 5.0.0 control-level verification: a threat model of entry points, identities, assets, data flows and trust boundaries, then authorization, committed secrets, dependency advisories, privacy, agent extensions and untrusted instructions; a secret is reported by file, line and type and never by value, every High carries evidence a second pass re-checks, and it writes a version 2 `findings.json` and a short report with the assessed control list and each exclusion.
- **[ux-audit](./skills/engineering/ux-audit/SKILL.md)** — Read-only audit of a UI's accessibility (WCAG 2.2 by success criterion), usability and visual design, with real-Safari checks on your iPhone when you are present; objective and heuristic findings kept apart, no conformance claim from automation alone, and a version 2 `findings.json` and a short report.

## Docs

- [CHANGELOG](./CHANGELOG.md) — notable changes by release
- [CODING_STANDARDS](./CODING_STANDARDS.md) — markdown skill conventions

## Upstream

These skills soft-depend on two upstream catalogs, expected to be installed
alongside this plugin: `mattpocock/skills` and the
`anthropics/claude-plugins-official` marketplace.

**From `mattpocock/skills`:**

**Workflow:** `grill-with-docs`, `to-spec` / `to-tickets` / `tdd`,
`improve-codebase-architecture`, `code-review`

**From `anthropics/claude-plugins-official`:** `typescript-lsp`, `pyright-lsp`

See [`GLOSSARY.md`](./GLOSSARY.md) and [ADR 0024](./docs/adr/0024-lean-on-upstream-skills-soft-depend-over-reinvent.md) for the authoritative contract (delete-and-soft-depend posture, thin-wrapper conditions, authoring standard).
