# Audit migration matrix

Where each requirement of the `repo-audit` rubric lands when the audit splits
into eight domain audits and an orchestrator. Every area, and every function that
is not an area, has one destination, or is retired, or is deferred. A
destination is a domain owner: `hygiene`, `infra`, `security`, `ux`, `perf`,
`data`, `arch` or `tests`. Orchestrator-kept functions name `orchestrator`.

The area ids are checked against
[`rubric.md`](../../skills/engineering/repo-audit/rubric.md) by
`python3 shared/audit/migration_matrix.test.py`: an id added to or removed from
the rubric table fails it until this matrix follows.

A split-off check is a check from the area that a second domain runs instead of
the destination. Where an area names none, the whole area moves as one.

## Areas

Basis cites the rubric area table (`rubric.md:43-60`) and the section for the
area. Sources are #724 Q05-3 and the #727 decision record
(`dividedby/skills` issue #727, maintainer comment of 2026-12-02), which covers
the rows Q05-3 does not.

| Id                     | Destination | Split-off checks                                                                                                                                                                                                                                                                           | Basis                                   |
| ---------------------- | ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------- |
| `code-quality`         | `arch`      | Lint and format config presence, house tooling → `hygiene`                                                                                                                                                                                                                                 | `rubric.md:69`; #727 decision           |
| `architecture`         | `arch`      | None                                                                                                                                                                                                                                                                                       | `rubric.md:77`; #727 decision           |
| `tech-stack`           | `security`  | Runtime EOL, version currency, unused deps, lock drift → `hygiene`; IaC provider and image pinning → `infra`                                                                                                                                                                               | `rubric.md:105`; #727 decision          |
| `tests`                | `tests`     | None                                                                                                                                                                                                                                                                                       | `rubric.md:119`; #727 decision          |
| `security`             | `security`  | None                                                                                                                                                                                                                                                                                       | `rubric.md:149`; #727 decision          |
| `privacy`              | `security`  | None                                                                                                                                                                                                                                                                                       | `rubric.md:168`; #727 decision          |
| `data-integrity`       | `data`      | None                                                                                                                                                                                                                                                                                       | `rubric.md:183`; #727 decision          |
| `performance`          | `perf`      | None                                                                                                                                                                                                                                                                                       | `rubric.md:193`; #727 decision          |
| `accessibility`        | `ux`        | None                                                                                                                                                                                                                                                                                       | `rubric.md:202`; #727 decision          |
| `content-branding`     | `ux`        | Non-UI docs prose → `hygiene`                                                                                                                                                                                                                                                              | `rubric.md:215`; #724 Q05-3             |
| `usability`            | `ux`        | None                                                                                                                                                                                                                                                                                       | `rubric.md:235`; #727 decision          |
| `feature-completeness` | `hygiene`   | Run-the-feature behavioural checks → `tests`                                                                                                                                                                                                                                               | `rubric.md:269`; #724 Q05-3             |
| `repo-hygiene`         | `hygiene`   | None                                                                                                                                                                                                                                                                                       | `rubric.md:276`; #727 decision          |
| `ops-release`          | `infra`     | Release notes and changelog → `hygiene`                                                                                                                                                                                                                                                    | `rubric.md:386`; #724 Q05-3             |
| `external-facts`       | `data`      | None split off. Change: the 30-candidate cap becomes a per-source rule: candidates grouped by authoritative source, one read per source verifying every value drawn from it for its effective year; the cap stays only as the fallback for values with no identifiable source (#749 Q11-1) | `rubric.md:412`; #724 Q05-3; #749 Q11-1 |
| `agent-readiness`      | `hygiene`   | None                                                                                                                                                                                                                                                                                       | `rubric.md:444`; #724 Q05-3             |

Counts (areas): hygiene 3, infra 1, security 3, ux 3, perf 1, data 2, arch 2,
tests 1; retired 0; deferred 0.

## Functions that are not areas

| Id                  | Destination    | Notes                                                                                                                                                                     | Basis                                                                                                      |
| ------------------- | -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `market`            | `deferred`     | Opt-in research module on the orchestrator; keep or retire is decided at Step 14. Its evidence feeds `data` (`external-facts`) and `tech-stack`. It rates nothing itself. | `rubric.md:41`, `rubric.md:605-609`; #724 Q05-3; ADR 0049                                                  |
| `fleet-standards`   | `hygiene`      | `hygiene` runs the checklist. Each fail stays cross-filed to the domain that owns the requirement, as the rubric does today.                                              | `rubric.md:31-34`, `rubric.md:611-620`; #727 decision; ADR 0045                                            |
| `rules-conformance` | `hygiene`      | Rules whose subject is another domain are cross-filed to that domain.                                                                                                     | `rubric.md:281`, `rubric.md:316`, `rubric.md:545`; #727 decision                                           |
| `go-public`         | `security`     | Stays private-repo-only and is skipped at quick depth.                                                                                                                    | `rubric.md:153-166`; `SKILL.md:207-209` (quick depth skips it); #727 decision                              |
| `ui-probe`          | `ux`           | `ux` owns the probe. `perf` reads its Lighthouse lab numbers. The browser runner it uses is shared with `security` and `tests`.                                           | `rubric.md:209`, `rubric.md:253`; #727 decision (assignment); ADR 0048 (what the probe and Lighthouse are) |
| `scrub`             | `orchestrator` | The orchestrator keeps the scrub. Infra-audit outputs must pass `scrub.py --check` (#764 AC-07-5), and the privacy scrub fixture row carries over (#730).                 | #763; #727 decision; #764 AC-07-5; #730; ADR 0050                                                          |
| `read-only-proof`   | `orchestrator` | The orchestrator keeps the read-only rule, the Execution boundary, the run log and the proof that a run changed nothing.                                                  | #763; #727 decision; ADR 0042; ADR 0047                                                                    |
