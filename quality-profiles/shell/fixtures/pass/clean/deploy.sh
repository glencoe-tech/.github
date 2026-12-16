#!/usr/bin/env bash
set -euo pipefail

target="${1:?usage: deploy.sh <target>}"

for file in ./*.txt; do
  [ -e "$file" ] || continue
  printf 'copy %s to %s\n' "$file" "$target"
done
