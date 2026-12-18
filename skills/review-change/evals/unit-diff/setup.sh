#!/bin/sh
# Creates the unit branch with the change under review.
set -e
git rev-parse --git-dir >/dev/null 2>&1 || { git init -q -b main; git add -A; git -c user.name=eval -c user.email=eval commit -q -m "Base"; }
git config user.name eval
git config user.email eval
git checkout -q -b unit/slug
mkdir -p src tests
cp change/slug.py src/slug.py
cp change/test_slug.py tests/test_slug.py
git add src tests
git -c user.name=eval -c user.email=eval commit -q -m "Add slugify (SLG-1, SLG-2)"
