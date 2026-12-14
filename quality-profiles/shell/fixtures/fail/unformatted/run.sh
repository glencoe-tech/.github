#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -gt 0 ]; then
        printf '%s\n' "$1"
fi
