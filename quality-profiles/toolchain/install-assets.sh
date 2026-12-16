#!/bin/sh
# Download each pinned binary for the build architecture, verify its SHA-256, and install it.
set -eu
arch="$1"
tmp=$(mktemp -d)
# The list is read on descriptor 3 so that no command in the loop can consume it.
while read -r name arm_url arm_sha amd_url amd_sha <&3; do
  case "$name" in '#'*|'') continue ;; esac
  case "$arch" in
    arm64) url=$arm_url; sha=$arm_sha ;;
    amd64) url=$amd_url; sha=$amd_sha ;;
    *) echo "unsupported architecture: $arch" >&2; exit 1 ;;
  esac
  file="$tmp/$name"
  curl -fsSL --retry 3 "$url" -o "$file"
  echo "$sha  $file" | sha256sum --check --strict -
  case "$name" in
    shellcheck) tar -xJf "$file" -C "$tmp" && install -m0755 "$tmp"/shellcheck-*/shellcheck /usr/local/bin/shellcheck ;;
    shfmt|squawk|hadolint) install -m0755 "$file" "/usr/local/bin/$name" ;;
    actionlint) tar -xzf "$file" -C "$tmp" actionlint && install -m0755 "$tmp/actionlint" /usr/local/bin/actionlint ;;
    tflint) unzip -q -o "$file" -d "$tmp" && install -m0755 "$tmp/tflint" /usr/local/bin/tflint ;;
    tofu) unzip -q -o "$file" tofu -d "$tmp" && install -m0755 "$tmp/tofu" /usr/local/bin/tofu ;;
    golangci) tar -xzf "$file" -C "$tmp" && install -m0755 "$tmp"/golangci-lint-*/golangci-lint /usr/local/bin/golangci-lint ;;
    go) tar -xzf "$file" -C /usr/local ;;
    node) mkdir -p /usr/local/node && tar -xJf "$file" -C /usr/local/node --strip-components=1 ;;
  esac
done 3< /opt/qp/assets.txt
rm -rf "$tmp"
# Fail the build if anything is missing: a tool that is absent must never look like a clean result.
for tool in shellcheck shfmt actionlint tflint tofu squawk golangci-lint hadolint /usr/local/go/bin/go /usr/local/node/bin/node /usr/local/node/bin/npm; do
  command -v "$tool" >/dev/null || { echo "missing after install: $tool" >&2; exit 1; }
done
