---
name: ctxd-brief
description: Pull the current project's context brief, open signals and sync state from ctxd and format them as a session brief, read-only. Use when starting a work session in a ctxd-scoped project, or when asked for a ctxd brief or project orientation. Not for setting up, changing or syncing ctxd scopes.
metadata:
  catalog-version: "1.0.2"
  catalog-owner: "kennylhilljr"
  catalog-provenance: "own"
  catalog-targets: "claude,codex"
  catalog-last-verified: "2026-11-11"
  catalog-max-age-days: "90"
  catalog-requires: "ctxd"
---

Run `ctxd brief` for the current working directory scope and format the output for immediate use.

If the user gives a path to `ctxd` or a directory to put on `PATH`, use it for every command below. Each shell command may start with a fresh `PATH`, so set it in the same command or call `ctxd` by that path.

Steps:
1. Run `ctxd brief` and capture output
2. Run `ctxd status` to get sync state, scope list, and any pending review items
3. Run `ctxd signals` to get open blockers, flags, and incidents

Format the combined output as a session brief:

```
## Session Brief: <project name>, <today's date>

### Needs review
<pending review items from ctxd status; omit this section when there are none>

### Context
<ctxd brief output, cleaned up>

### Open signals
<blockers, flags, incidents from ctxd signals>

### Scope status
<sync state, last sync time>
```

If `ctxd brief` returns nothing (new project or unscoped directory), say so and mention that `ctxd scope` can set one up. Do not run it as part of this skill.

If `ctxd status` shows pending review items, list every one under "Needs review", directly below the Session Brief heading and above Context, so they don't get missed. Leave the section out when nothing is pending.

This skill is read-only. It never modifies ctxd state.

## Changelog

| Version | Date | Change |
| --- | --- | --- |
| 1.0.0 | 2026-11-11 | Imported from `~/.claude/skills/ctxd-brief` (local only, no repository; sha256 `f61c91430a3f`); description given a use clause, dashes replaced |
| 1.0.1 | 2026-12-17 | Adds evals.json (EVL-1) |
| 1.0.2 | 2026-12-28 | Description says read-only and excludes scope changes; "Needs review" added to the output template; uses a `ctxd` path or `PATH` the user gives (#348) |
