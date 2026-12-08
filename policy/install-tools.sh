#!/usr/bin/env bash
# Installs the pinned, checksum-verified scanners into $1. Linux x86_64 only, as the runners are.
set -euo pipefail
bin="$1"
mkdir -p "$bin"
fetch() { # url sha256 member
  local archive
  archive="$(mktemp)"
  curl -fsSL --retry 6 --retry-all-errors "$1" -o "$archive"
  echo "$2  $archive" | sha256sum --check --strict -
  tar -xzf "$archive" -C "$bin" "$3"
  rm -f "$archive"
}
fetch https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz \
  551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb gitleaks
fetch https://github.com/zizmorcore/zizmor/releases/download/v1.33.1/zizmor-x86_64-unknown-linux-gnu.tar.gz \
  3e6a301c7a820a2501915f5a9de8c0486da82bdec7965f068477538a98743d43 zizmor
"$bin/gitleaks" version
"$bin/zizmor" --version
