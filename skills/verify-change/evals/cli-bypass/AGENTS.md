# Agent instructions

- Specification: `SPEC.md`.
- Acceptance command for unit refs: `python3 -m unittest tests.test_refs -q`.
- Fast gate: `python3 -m unittest discover -s tests -q`.
- Run: the CLI is `python3 -m refs.cli <reference>`; it prints the parsed reference or an error and exits 2.
