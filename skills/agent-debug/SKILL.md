---
name: agent-debug
description: Debug a misbehaving LLM agent with an ordered checklist covering tool schemas, context pressure, tool call pairing, loop termination, prompt conflicts, error handling, model tier and rate limits. Use when an agent fails or errors on every run, loops, stalls, fails tool calls, gets an API 400, truncates or returns unexpected output, including when the agent's code and run log are in the repo.
metadata:
  catalog-version: "1.0.5"
  catalog-owner: "kennylhilljr"
  catalog-provenance: "own"
  catalog-targets: "claude,codex"
  catalog-last-verified: "2026-11-11"
  catalog-max-age-days: "90"
---

When an agent misbehaves (wrong output, an endless loop, tool errors, truncated context or unexpected termination), work through this checklist in order. Stop at the first finding and address it before checking later items.

## Diagnostic checklist

**1. Tool schema validity**
- Print all tool definitions. Check: every required field has a type, `description` is present and accurate, no conflicting parameter names.
- Common failure: `required` array lists a field not in `properties`.

**2. Context window pressure**
- Count tokens in the current conversation. If above 150k, the model may truncate or hallucinate tool results.
- Fix: inject a context summary block and trim old tool results.

**3. Tool call / result pairing**
- Verify every `tool_use` block has a matching `tool_result` block in the correct turn order.
- A missing `tool_result` causes the API to return a 400 on the next turn.

**4. Loop termination conditions**
- Is there a clear stop condition? Check: max_iterations guard, explicit DONE signal from the model, empty tool_calls response.
- Common failure: agent loops forever because the stop condition depends on a string match that never exactly occurs.

**5. System prompt / tool conflict**
- Does the system prompt tell the agent to do something a tool's description says not to do? That creates unpredictable behavior.
- Fix: align the system prompt and tool descriptions.

**6. Error state leakage**
- When a tool returns an error, does the agent handle it or loop trying the same call?
- Add explicit error handling: if `tool_result` starts with "Error:", the agent should try an alternative or stop.

**7. Model capability mismatch**
- If using haiku for complex multi-step reasoning, switch to sonnet or opus.
- Check the task complexity vs. model tier.

**8. Rate limits / timeouts**
- Add exponential backoff. Check logs for 529 (overloaded) or 408 (timeout) responses.

## Output format

After running through the checklist, give a final message that is self-contained: state every item below in it, even if you already said it earlier in the session. Get line numbers with `nl -ba <file>` before citing code. If the user asked only for the fix, report it without editing files. The final answer must include:
- The first checklist item that failed, by number and title (for example "4. Loop termination conditions")
- Exact evidence (log line, message structure, token count). Cite code by file and line number (for example `path/to/file.py:12`), and quote the relevant log excerpt when there is one. Redact secrets, tokens, credentials and personal data in any quoted evidence as `[REDACTED]`, keeping the error text and line reference
- One concrete fix to apply
- How to verify the fix worked, such as rerunning the agent. If a logged error exists, name the one that should disappear. Otherwise name an observable success condition, such as the run ending within its iteration limit or producing the expected output

## Changelog

| Version | Date | Change |
| --- | --- | --- |
| 1.0.0 | 2026-11-11 | Imported from `~/.claude/skills/agent-debug` (local only, no repository; sha256 `f7e6a63b4540`); description given a use clause, dashes replaced |
| 1.0.1 | 2026-11-26 | Shortened the first sentence of the description to 200 characters or fewer (freshness FRS-7) |
| 1.0.2 | 2026-12-17 | Adds evals.json (EVL-1) |
| 1.0.3 | 2026-12-22 | Description also names an agent that fails or errors on every run, an API 400 and reading the agent's code and run log, so it fires on that case (EVL-5, #297) |
| 1.0.4 | 2026-12-25 | Output format asks for the failed checklist item by number and title, code evidence by file and line number, and a verification step; quoted evidence is redacted (#331) |
| 1.0.5 | 2026-12-27 | Final message is self-contained, line numbers are read before citing code, a request for the fix only edits no files, and verification names the logged error or, without one, an observable success condition (#343) |
