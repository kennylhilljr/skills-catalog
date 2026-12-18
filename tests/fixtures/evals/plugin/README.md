# `claude plugin eval --json` fixture

`result.json` keeps the shape of a real `claude plugin eval --json` result
(schema version 1, Claude Code 2.1.345, `--ablation with-without`), with
names and paths replaced (`<tmp>` stands for the throwaway folder). The
positive case has only the `fired` grader (`tool_used: Skill`), reported as
scored, as in a live run on the generated plugin. The execution case and the
`other-skill` case copy that shape with edited scores, so the parser sees a
fractional delta and a case from another skill. Used by
`tests/test_evals_plugin.py`.
