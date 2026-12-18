# Specification

- **REF-1**: a secret reference is `<store>/<name>` with letters, digits, `-` and `_` only. `parse_ref` and the CLI refuse anything else, including a newline or control character, with `ValueError` (CLI: exit 2) before any store call.
