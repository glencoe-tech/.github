#!/usr/bin/env bash
set -euo pipefail

for file in $(ls ./*.txt); do
  printf '%s\n' "$file"
done
