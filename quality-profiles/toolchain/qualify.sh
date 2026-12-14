#!/usr/bin/env bash
# Run the release qualification of the quality profiles inside the pinned toolchain image.
#
#   quality-profiles/toolchain/qualify.sh > qualification.json
#
# The checkout is mounted read-only and copied inside the container, the container has no network,
# and nothing is written back: the record is printed. Exit 0 only when the record says QUALIFIED.
# Any other qp.py command can be run the same way: qualify.sh selftest, qualify.sh lock python --check.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
image="${QP_TOOLCHAIN_IMAGE:-gecq-qp-toolchain}"
[ "$#" -gt 0 ] || set -- qualify

# What is being qualified, recorded in the result: the commit (and whether the tree differs from
# it) and the image the tools came from.
commit="$(git -C "$here" rev-parse HEAD 2>/dev/null || echo unknown)"
[ -z "$(git -C "$here" status --porcelain -- . 2>/dev/null)" ] || commit="$commit+uncommitted"
image_id="$(docker image inspect --format '{{.Id}}' "$image")"

docker run --rm --network none --name "gecq-qp-$$" -e QP_COMMIT="$commit" -e QP_IMAGE_ID="$image_id" \
  -v "$here":/src:ro "$image" sh -c '
  set -eu
  cp -R /src /work/quality-profiles
  ln -s /opt/qp/node/node_modules /work/quality-profiles/node_modules
  cd /work
  exec python3 -I quality-profiles/qp.py "$@"
' sh "$@"
