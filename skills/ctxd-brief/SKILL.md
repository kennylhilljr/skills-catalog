---
name: ctxd-brief
description: Pull the current project's context brief, open signals and sync state from ctxd and format them as a read-only session brief. Use when starting a work session in a ctxd-scoped project, or when asked for a ctxd brief, a project orientation, or the open blockers, flags or sync state ctxd has for this project. Not for creating, setting up or changing a ctxd scope, running a sync, or writing or reviewing ctxd entries; do not read this skill for those requests, it has no steps for them.
metadata:
  catalog-version: "1.0.2"
  catalog-owner: "kennylhilljr"
  catalog-provenance: "own"
  catalog-targets: "claude,codex"
  catalog-last-verified: "2026-11-11"
  catalog-max-age-days: "90"
  catalog-requires: "ctxd"
---

Report the ctxd state of the current working directory as a session brief. This skill is read-only. Run only the three ctxd commands below, and never one that changes state, such as `ctxd scope` or `ctxd sync`.

Steps:
1. Run `ctxd brief` for the project context.
2. Run `ctxd status` for the sync state, the scope and any pending review items.
3. Run `ctxd signals` for open blockers, flags and incidents.

Give the whole brief in the final message, even if parts of it were said earlier in the session. Keep these headings and this order:

```
## Session Brief: <project name>, <today's date>

### Needs review
<every pending review item from ctxd status>

### Context
<ctxd brief output, cleaned up>

### Open signals
<blockers, flags and incidents from ctxd signals>

### Scope status
<scope, sync state and last sync time from ctxd status>
```

`Needs review` is always the first section under the title when `ctxd status` prints a pending review item. Leave that section out only when nothing is pending. Keep the other three sections even when they are empty, and write "none" in them.

If `ctxd brief` returns nothing (a new project or an unscoped directory), say so and tell the user that `ctxd scope` manages scopes. Do not run it as part of this brief.

## Changelog

| Version | Date | Change |
| --- | --- | --- |
| 1.0.0 | 2026-11-11 | Imported from `~/.claude/skills/ctxd-brief` (local only, no repository; sha256 `f61c91430a3f`); description given a use clause, dashes replaced |
| 1.0.1 | 2026-12-17 | Adds evals.json (EVL-1) |
| 1.0.2 | 2026-12-28 | Description excludes scope setup, syncs and entry changes; the template holds Needs review as its first section, the whole brief goes in the final message, and only the three read commands run, after the codex eval flagged n2 and e1 (EVL-5) |
