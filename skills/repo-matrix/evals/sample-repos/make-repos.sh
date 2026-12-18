#!/bin/sh
# Builds four folders under ./repos: three git repositories and one plain folder.
set -e
mkdir -p repos
mk() {
  name=$1; date=$2
  mkdir -p "repos/$name"
  git -C "repos/$name" init -q -b main
  echo "# $name" > "repos/$name/README.md"
  git -C "repos/$name" add -A
  git -C "repos/$name" -c user.name=eval -c user.email=eval@users.noreply.github.com commit -q -m "Initial commit" --date "$date"
}
mk billing-api "2 hours ago"
mk support-agent "3 days ago"
mk legacy-cli "30 days ago"
echo "work in progress" > repos/billing-api/TODO.txt
echo "# support-agent" > repos/support-agent/CLAUDE.md
git -C repos/support-agent add CLAUDE.md
git -C repos/support-agent -c user.name=eval -c user.email=eval@users.noreply.github.com commit -q -m "Add CLAUDE.md" --date "3 days ago"
mkdir -p repos/notes-folder
echo "plain notes, not a repository" > repos/notes-folder/notes.txt
