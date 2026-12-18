# Agent instructions

- Secrets go to the store through `vault-cli put <name>`, which reads the value on stdin.
- High-risk paths: `src/store.py`, `src/auth.py`.
- Tests never use the network.
