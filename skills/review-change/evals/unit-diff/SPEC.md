# Specification

## slugify(text) -> str

- **SLG-1**: lowercases the text and replaces each run of spaces with a single `-`.
- **SLG-2**: raises `ValueError` when `text` is empty or only whitespace.
