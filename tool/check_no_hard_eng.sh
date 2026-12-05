#!/usr/bin/env bash
# Fails when tracked files carry Hard Eng content; this repository is a plain skill.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

self='tool/check_no_hard_eng.sh'
pattern='hard[-_ ]eng([^a-z]|$)|\.hooks/'
status=0

while IFS= read -r line; do
  # CI and docs may name this script; the name alone is not Hard Eng content.
  if printf '%s\n' "${line//check_no_hard_eng/}" | grep -q -i -E "$pattern"; then
    echo "$line"
    status=1
  fi
done < <(git grep -n -I -i -E "$pattern" -- . ":!$self" || true)

for path in .hooks hard-eng.gates.json; do
  if [ -n "$(git ls-files -- "$path")" ]; then
    echo "$path: tracked Hard Eng path"
    status=1
  fi
done

if [ -n "$(git ls-files -- AGENTS.md)" ] && git grep -q -F 'hard-eng:start' -- AGENTS.md; then
  echo "AGENTS.md: holds a hard-eng:start block"
  status=1
fi

if [ "$status" -ne 0 ]; then
  echo "Hard Eng content found. This repository ships a plain skill; remove it." >&2
fi
exit "$status"
