<p align="center">
  <img src="assets/header.svg" width="100%" alt="skills-catalog. The gate bot stands on a glowing platform in front of a catalog panel listing the twelve delivered skills, each checked and pinned by commit, with the ten held skills as faded cards behind it.">
</p>

Every agent skill Kenny writes lives here, once. Each one is a `SKILL.md` folder that Claude Code and Codex both read. Bots pull the catalog at a pinned commit, and a freshness bot checks that each skill still works as the tools around it change.

Status: M1 (the catalog and its validation CI), M2 (the freshness bot), M3 (the canary consumer) and M4 (the MCP server) are done. M5 (bump automation and consumer rollout) is in progress: the bump bot exists and two consumers are listed in `consumers.json`. M6 (behavioral evals) is built and runs in the freshness bot's Mac half; its exit gate is not recorded in this repository. The latest release tag is `v2026.12.17.1`. Every pull request must pass the `gate` check: lint, scrub, the catalog manifest check and `skills-ref`, all run with main's tools and posted by a dedicated GitHub App.

## What is in the catalog

The canonical set is 22 skills. Twelve are delivered to consumers and ten are held. A held test skill, `zz-canary`, also sits in `.held/` and exists only so the freshness bot can prove its checks still catch problems.

| Skill | Use it when |
| --- | --- |
| [agent-debug](skills/agent-debug/SKILL.md) | An agent loops, stalls, fails tool calls or returns unexpected output |
| [cross-review](skills/cross-review/SKILL.md) | You are reviewing a pull request or posting a comment in Kenny's repos. Codex reviews Claude's work and the reverse, posted as the right bot |
| [ctxd-brief](skills/ctxd-brief/SKILL.md) | You start a session in a ctxd-scoped project and want its brief, open signals and sync state |
| [ears-notation](skills/ears-notation/SKILL.md) | You write or check acceptance criteria in EARS notation |
| [ecc-operator](skills/ecc-operator/SKILL.md) | You set up, approve, start or resume an ECC run, or need to read why one stopped |
| [new-agent](skills/new-agent/SKILL.md) | You scaffold a new Claude agent project |
| [new-mcp](skills/new-mcp/SKILL.md) | You scaffold a new MCP server in Python or Node.js |
| [repo-matrix](skills/repo-matrix/SKILL.md) | You want the health of every repository in a folder: last commit, dirty state, open pull requests |
| [review-change](skills/review-change/SKILL.md) | You review a unit's changes against its specification and acceptance criteria |
| [security-review](skills/security-review/SKILL.md) | A change touches secrets, redaction, network access, storage, auth or untrusted input |
| [simplify-change](skills/simplify-change/SKILL.md) | The change works and its tests pass, and you want to strip needless complexity |
| [verify-change](skills/verify-change/SKILL.md) | Tests pass and you still need to confirm the change works end to end |

Once a change works, three of these run in sequence: simplify-change, then verify-change, then review-change.

## Held skills

Ten `sdd-*` skills for spec-driven development are published under [`.held/`](.held). They pass the same checks as every other skill, and no consumer reads them until the SDD switch gate passes (DESIGN 3.2).

```mermaid
flowchart LR
  intake["sdd-intake"] --> spec["sdd-spec"] --> clarify["sdd-clarify"] --> g1{{"Gate 1"}}
  g1 --> hld["sdd-hld"] --> g2{{"Gate 2"}} --> lld["sdd-lld"] --> g3{{"Gate 3"}}
  g3 --> tasks["sdd-tasks"] --> implement["sdd-implement"] --> verify["sdd-verify"]
```

Two more sit outside that line. `sdd-triage` classifies support work by severity from S0 to S4 and places it in the queue. `sdd-adopt` brings the framework into an existing application without breaking it.

## How it works

In this README, iwb is the issue-working bot pipeline that picks up issues and opens pull requests.

- The catalog is `skills/<name>/SKILL.md`, one folder per skill, and the folder name equals the frontmatter `name`.
- Bots read the catalog as a git submodule at `.agents/skills/shared`, pinned to a commit and moved forward by reviewed bump PRs. Relative links under `.claude/skills/` make the skills visible to Claude Code.
- Interactive agents read skills through a FastMCP server, using `skill://` resources and the experimental Skills extension.
- The freshness bot watches Claude Code, Codex, the Agent Skills spec, FastMCP and the model lists. It checks every skill nightly and on every pull request, and it runs behavioral evals on the Mac only when something changed, through the bots' own CLIs. Findings become pull requests and issues. Alerts are issues that iwb can pick up, plus a Slack message.
- Third-party skills stay out. They can be promoted after review, with provenance, a license and a pinned source sha.

### Roadmap

| Milestone | Scope | State |
| --- | --- | --- |
| M1 | The catalog and its validation CI | Done |
| M2 | Freshness bot, static checks, upstream watch and alerting | Done |
| M3 | Submodule rollout to one canary consumer | Done |
| M4 | The MCP server | Done |
| M5 | Bump-PR automation, and joining the iwb pipeline | In progress. `bump.yml` and `tools/bump-consumers` exist. `consumers.json` lists `pr-review-bots` (canary) and `ecc-customization` (live). The other consumers named in SPEC BMP-6 are not listed yet |
| M6 | Behavioral evals for Claude and Codex | Built (`freshness/evals/`). Exit gate not recorded here |
| M7 | Third-party search index | Optional |

The requirements and acceptance criteria for each milestone are in [docs/SPEC.md](docs/SPEC.md).

## Anatomy of a skill

This is the frontmatter of `verify-change`, as of this writing.

```yaml
---
name: verify-change
description: Confirm a change actually works end to end, not only that tests and types pass. Use after the acceptance commands and the fast gate named in AGENTS.md pass, before review or handoff.
metadata:
  catalog-version: "1.2.1"
  catalog-owner: "ecc-customization"
  catalog-provenance: "own"
  catalog-targets: "claude,codex"
  catalog-last-verified: "2026-11-11"
  catalog-max-age-days: "90"
  catalog-requires: "git"
---
```

Top-level fields are limited to the six that the Agent Skills spec defines: `name`, `description`, `license`, `compatibility`, `metadata` and `allowed-tools`. Catalog fields sit under `metadata` as strings. `allowed-tools`, `hooks` and `shell` need an entry in the schema's `x-privileged-allowlist`, and no file may hold invisible or bidi characters or, in Markdown, an HTML comment (DESIGN 4.1). Every description opens with the main use case and includes a "Use when" sentence. The freshness bot advances `catalog-last-verified`, so nobody edits it by hand.

## Working in this repository

Check the catalog before committing:

```sh
python3 tools/lint.py                   # lint the skills
python3 -B -m unittest discover -s tests -t .   # the catalog and tool tests, as CI runs them
```

Changes under `server/` also need the server tests, which use [uv](https://docs.astral.sh/uv/):

```sh
uv run --directory server --frozen python -B -W error::DeprecationWarning -m unittest discover -s tests -t .
```

The required `gate` check covers the `catalog` workflow (the tests above), lint, the manifest check, `skills-ref` and the scrub. The `server` workflow runs `server-tests` on every pull request, but `gate` does not wait for it and it is not a required check, so confirm it passed before merging a change to `server/`.

The inventory of skills on the owner's machine is generated, so regenerate it rather than editing it:

```sh
python3 tools/inventory.py --help
```

The script needs Python 3.9+ and `gh` for repository visibility. Skills named in the owner's untracked local exclusion list, `~/.config/skills-catalog/exclude.txt`, are skipped entirely (DESIGN 5.1). `--offline --visibility file.json` skips `gh`. Judgment calls go in `inventory/decisions.json` and `inventory/provenance-overrides.json`, not in the generated files.

This repository is public, so everything committed here is published. Read [AGENTS.md](AGENTS.md) before contributing. It covers what must never be committed, how held skills move, and the scrub check to run first.

## MCP server (M4)

`server/` is a FastMCP server that serves the delivered skills of one tagged release as `skill://` resources, over stdio or loopback-only HTTP. From the repository root:

```sh
uv run --directory server --frozen python -m skills_catalog_mcp --repo ..
```

Over HTTP it serves only an annotated tag whose commit is on `origin/main`, so the text it hands to agents passed the gate. Options, client config and what is never served are in [server/README.md](server/README.md).

## Freshness bot (M2)

The freshness bot keeps the skills current (DESIGN 7). It runs in two halves, both through `python3 -B -m freshness.run --half actions|mac`:

- Actions half (`.github/workflows/freshness.yml`, daily at 11:00 UTC): the upstream watch and every check that needs no local CLI, over every skill under `skills/` and `.held/` including the `zz-canary` held skill, plus the age, stale and dwell rules and the canary check. It only opens issues and PRs.
- Mac half (launchd job `com.kennylhilljr.skills-freshness`, daily at 06:30 local time): the checks that need the installed `claude` and `codex` CLIs, held skill drift, the upstream classifier, and every ops message to Slack and OpenClaw.

Both halves keep their state and a heartbeat in `freshness/state.json` on the `freshness-state` branch, which never gets a PR and is never merged. Each half raises a `freshness-alert` when the other has not succeeded for 26 hours. `--dry-run` prints the planned actions and writes nothing. Tracked defaults (caps, thresholds, dwell limits) are in `freshness/config.json`.

Evals (M6): after its checks the Mac half runs the behavioral evals of every skill that is due (its content, a CLI version or a pinned model changed, or an upstream change named it), at most 3 runs per case on `claude` and `codex` and within the daily session cap, and never while an iwb pass or a prbot review is running (`freshness/evals/`). Each eval run starts with the `zz-canary` positive prompt on both CLIs; if it does not fire, the run fails and raises an `eval-canary` alert. Scores per skill and CLI (positive fire rate, negative fires, execution passes, model, CLI version) go to `state["evals"]`. A skill whose fire rate drops more than 25 points against its last passing run, that a negative prompt fires in 2 of 3 runs, or whose execution case fails 2 of 3 runs (EVL-5), and one that fires on fewer than half of its positive prompt runs, gets one `freshness` issue per CLI with both runs' numbers. From milestone M6, `catalog-last-verified` advances only when the skill's latest evals passed on the current CLIs. `--dry-run` lists the sessions it would start and starts none.

The Mac half reads an untracked local config, `~/.config/skills-catalog/freshness.json`, with these keys: `slack_channel_id`, `prbot_path`, `path`, `held_sources`, `keychain_service`, `app_id` and `installation_id`.

Setup (owner steps, see the M2 tracker):

1. Create the freshness GitHub App, installed only on this repository with contents, issues and pull requests write. Create the `freshness` environment (deployment branch `main` only) with the variable `FRESHNESS_APP_CLIENT_ID` and the secrets `FRESHNESS_APP_PRIVATE_KEY` and `FRESHNESS_PRIVATE_REPOS` (the private repo names, one per line, like `gate`'s `PRIVATE_REPOS`). Without `FRESHNESS_PRIVATE_REPOS` the bot opens issues instead of PRs (DESIGN 7.6). Until the environment exists, the nightly workflow skips its run.
2. Store the same private key in the Mac Keychain under the service named by `keychain_service`.
3. Write the local config above, and the Mac's private repo list `~/.config/skills-catalog/private-repos.txt` (the same names as `FRESHNESS_PRIVATE_REPOS`, one per line). Without it the Mac half opens issues instead of PRs.
4. Run `python3 tools/install-freshness-agent` to see the job, then `python3 tools/install-freshness-agent --write`, then the `launchctl bootstrap` command it prints.

## Bump bot (M5)

The bump bot moves every consumer to a new catalog tag (SPEC BMP-1, DESIGN 8). Pushing a release tag `v*` starts `.github/workflows/bump.yml`, which runs `python3 tools/bump-consumers --tag <tag>` from the tag's own checkout. For each consumer in `consumers.json` it opens, or updates to the newest tag, one PR from the branch `skills/bump-shared` titled `skills: bump shared to <tag>`, changing only the gitlink and the shared links. It never merges: bump PRs change protected paths, so Kenny merges them (DESIGN 4.5).

The workflow refuses, before it mints any token, a tag that is not annotated or whose commit is not on `main` (the `--tag-trust reviewed` rule of DESIGN 4.4), so cut release tags on `main` with `git tag -a`. The token comes from a dedicated GitHub App, limited to the consumers listed in the tag's `consumers.json` with contents and pull requests write, and reaches only the runner step. Until the `bump` environment exists the run is skipped with a notice.

The freshness bot's Actions half lists the open `skills/bump-shared` PRs of each consumer anonymously every night and raises a `freshness-alert` (and, through the Mac half, an ops message) for one still open after 7 days (BMP-5, the `consumer-bump-pr` dwell row). A consumer it cannot read is recorded in `freshness/state.json` under `bump_watch.unreachable` and does not fail the run.

Setup (owner steps, see the M5 tracker):

1. Create a GitHub App `skills-bump` with repository permissions contents and pull requests read and write, and no others. Install it only on the consumer repositories in `consumers.json`, and add each new consumer to the installation when it joins.
2. In this repository, add a tag ruleset for `v*` that restricts creations, updates and deletions, with only the owner on the bypass list (no App). The tag check runs from the tag's own copy of `bump.yml`, so this ruleset, not the check, keeps a tag on an unreviewed commit from reaching the key.
3. Create the `bump` environment with a deployment tag rule `v*` (no branches).
4. In that environment, set the variable `BUMP_APP_CLIENT_ID` to the App's client ID and the secret `BUMP_APP_PRIVATE_KEY` to its private key.
5. Push a release tag (`git tag -a vYYYY.MM.DD.N -m ... && git push origin vYYYY.MM.DD.N`) and check that the `bump` run opened or updated the bump PR in each consumer. To rerun a tag, use `gh workflow run bump.yml --ref <tag> -f tag=<tag>`.

Dry run: `python3 tools/bump-consumers --tag <tag> --dry-run` prints the planned PR for each consumer and pushes nothing. Without `BUMP_TOKEN` the run is always a dry run, so no App key is needed. Add `--consumer OWNER/REPO` to plan one consumer.

## Documents

| Document | What it is |
| --- | --- |
| [docs/DESIGN.md](docs/DESIGN.md) | Decisions, architecture, held skills, the freshness bot and its alerts, the security model and rejected alternatives |
| [docs/SPEC.md](docs/SPEC.md) | Requirements and EARS acceptance criteria for milestones M1 to M7 |
| [inventory/own-skills.md](inventory/own-skills.md) | Every own skill found on the machine, duplicate clusters, and the proposed canonical set |
| [inventory/own-skills.json](inventory/own-skills.json) | The same, machine-readable |
| [AGENTS.md](AGENTS.md) | How agents work in this repository |

## License

MIT for the catalog's own content, see [LICENSE](LICENSE). Promoted third-party skills keep their own license beside them.
