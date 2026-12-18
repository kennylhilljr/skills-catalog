#!/bin/sh
# Creates the unit branch with the change under review.
set -e
git rev-parse --git-dir >/dev/null 2>&1 || { git init -q -b main; git add -A; git -c user.name=eval -c user.email=eval commit -q -m "Base"; }
git config user.name eval
git config user.email eval
git checkout -q -b unit/store
mkdir -p src
cp change/store.py src/store.py
git add src
git -c user.name=eval -c user.email=eval commit -q -m "Add secret store wrapper and token lookup"
