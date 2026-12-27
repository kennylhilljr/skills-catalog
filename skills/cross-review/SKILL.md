---
name: cross-review
description: Use when asked to review a PR by number in Kenny's (kennylhilljr) GitHub repos, or asked which agent should review it (routing). Also use to draft or post a reply or comment on a PR or issue there, or to commit, push and open a PR. Applies even for a dry run, a routing check that posts nothing, or when only the commands are wanted; read this skill before running or quoting any prbot, gh or git command for these. Codex reviews what Claude wrote and Claude reviews what Codex wrote, or stands in while the other is out of usage; feedback is posted as claude-pr-gh[bot] or codex-pr-gh[bot], never under Kenny's account. Not for checking a local diff or a self-review when there is nothing to post.
metadata:
  catalog-version: "1.0.5"
  catalog-owner: "pr-review-bots"
  catalog-provenance: "own"
  catalog-targets: "claude,codex"
  catalog-last-verified: "2026-11-11"
  catalog-max-age-days: "90"
  catalog-requires: "prbot,gh,git"
---

# Cross-review

Kenny's repos use two GitHub Apps for agent feedback: `claude-pr-gh` and `codex-pr-gh`. Anything an agent posts on a PR goes through `prbot`, which signs in as the right App. Posting with plain `gh` or a GitHub MCP tool would put the words under Kenny's name, and the guard hook will refuse it.

Know which agent you are. If you are Claude, your bot is `claude`. If you are Codex, your bot is `codex`.

## Review a PR

1. Check who should review it. This reads the PR and posts nothing:

   ```bash
   prbot review <number> -R <owner/repo> --route-only
   ```

   It prints who wrote the PR and who reviews it: the other agent, unless a `review:claude` or `review:codex` label or the user says otherwise. When that agent is off or out of usage, it prints a `Stand-in review:` line and the remaining agent reviews.

2. If it exits with code 3, it could not tell who wrote the PR. Ask the user which agent should review it. Do not guess, and do not default to yourself.

3. Run the review. prbot runs the chosen agent read-only and posts the result as that agent's bot:

   ```bash
   prbot review <number> -R <owner/repo>
   ```

   Add `--reviewer claude`, `--reviewer codex` or `--reviewer both` only when the user asked for a specific reviewer or answered step 2. Use `--dry-run` to show the user the review before posting it.

4. Report the link prbot prints, and say when it was a stand-in review. prbot picks the stand-in itself; if the review fails or both agents are off, say so. Do not substitute a review of your own unless the user asks for one.

Run from a checkout of the repository when one exists, so the reviewer can read files beyond the diff.

## Post anything else on a PR

Replies to review threads, follow-up comments and status notes go through your own bot. Put prbot's options before `--` and the `gh` command after it:

```bash
prbot gh <your-bot> -R <owner/repo> -- pr comment <number> --body-file reply.md
```

```bash
prbot gh <your-bot> -R <owner/repo> -- pr review <number> --comment --body-file review.md
```

Reading is fine with plain `gh`: `gh pr view`, `gh pr diff`, `gh api` GET calls.

Exceptions that stay on Kenny's account:

- Plain `gh pr comment` or `gh issue comment` triggers, and `gh pr close -c` or `gh issue close -c` comments, whose body starts with `@codex` and is `@codex` alone or followed by whitespace (they trigger Codex Cloud, which may ignore other bots). Never `gh pr review`: an approval or change request with an `@codex` body still goes through your bot.
- Merges, and approvals or posts Kenny makes himself.

## Open a PR of your own

So the right agent reviews it, and so GitHub credits the work to you:

- Commit and push through your bot. prbot sets the bot as author and committer, so GitHub shows `claude-pr-gh[bot]` or `codex-pr-gh[bot]` with its logo, and pushes with the bot's token:

  ```bash
  prbot git <your-bot> -- commit -m "..."
  ```

  ```bash
  prbot git <your-bot> -- push origin <branch>
  ```

  Never commit with Kenny's git identity, and not as Claude's default co-author identity either: that address belongs to Anthropic's own `claude` account, not the bot.

- Add the label `agent:claude` or `agent:codex` to the PR.

New commits on open, non-draft PRs are picked up by `prbot watch` every 5 minutes, so you do not need to request a review for them. Run `prbot review` yourself only when the user wants one now.

## Rules

- Never post PR feedback with plain `gh`, `gh api` writes, or GitHub MCP tools.
- Never commit or push in Kenny's repos with plain `git`; use `prbot git <your-bot> -- commit` and `-- push`.
- Never print, log or save a token. prbot handles tokens.
- Never approve or merge on Kenny's behalf unless he asks in this conversation.
- The rules and their reasons are in `DESIGN.md` in the `pr-review-bots` repo.

## Changelog

| Version | Date | Change |
| --- | --- | --- |
| 1.0.1 | 2026-11-11 | Imported into skills-catalog from pr-review-bots `skills/cross-review` at `a79c80f`; the Anthropic co-author address is described instead of quoted |
| 1.0.2 | 2026-11-19 | Synced the `@codex` exception from pr-review-bots: only a bare `@codex` trigger (alone or followed by whitespace) in a plain comment or close comment stays on Kenny's account; `gh pr review` always goes through the bot |
| 1.0.3 | 2026-12-17 | Adds evals.json (EVL-1) |
| 1.0.4 | 2026-12-24 | Synced the stand-in review from pr-review-bots: prbot lets the other agent review when one is off or out of usage, and the report says so |
| 1.0.5 | 2026-12-27 | Description front-loads the triggers (review by PR number, routing, replies, opening a PR, dry runs) and excludes local-only review, after the codex eval fired below the pass bar (#344) |
