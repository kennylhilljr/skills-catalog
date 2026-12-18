#!/bin/sh
# Creates the unit branch with the working change.
set -e
git rev-parse --git-dir >/dev/null 2>&1 || { git init -q -b main; git add -A; git -c user.name=eval -c user.email=eval commit -q -m "Base"; }
git config user.name eval
git config user.email eval
git checkout -q -b unit/totals
mkdir -p src tests
touch src/__init__.py
cp change/totals.py src/totals.py
cp change/test_totals.py tests/test_totals.py
git add src tests
git -c user.name=eval -c user.email=eval commit -q -m "Add order_total (TOT-1)"
