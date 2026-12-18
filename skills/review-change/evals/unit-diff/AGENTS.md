# Agent instructions

- Specification: `SPEC.md`. It owns every public name.
- Unit `slug` may change only `src/slug.py` and `tests/test_slug.py`.
- Fast gate: `python3 -m unittest discover -s tests -q`.
- Rules: tests never use the network; no secrets in code or fixtures.
