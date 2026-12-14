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
fetch_binary() { # url sha256 name
  local file
  file="$(mktemp)"
  curl -fsSL --retry 6 --retry-all-errors "$1" -o "$file"
  echo "$2  $file" | sha256sum --check --strict -
  install -m 0755 "$file" "$bin/$3"
  rm -f "$file"
}
fetch https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz \
  551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb gitleaks
fetch https://github.com/zizmorcore/zizmor/releases/download/v1.33.1/zizmor-x86_64-unknown-linux-gnu.tar.gz \
  3e6a301c7a820a2501915f5a9de8c0486da82bdec7965f068477538a98743d43 zizmor
# The release asset's digest, as GitHub records it and as the release's osv-scanner_SHA256SUMS lists it.
fetch_binary https://github.com/google/osv-scanner/releases/download/v2.7.1/osv-scanner_linux_amd64 \
  fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8 osv-scanner
"$bin/gitleaks" version
"$bin/zizmor" --version
"$bin/osv-scanner" --version
