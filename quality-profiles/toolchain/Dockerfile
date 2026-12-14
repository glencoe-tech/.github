# The pinned toolchain for the GECQ-001 quality profiles.
#
# Every tool the profiles call, at the version profile.json pins, downloaded by exact URL and verified
# by SHA-256 (toolchain/assets.txt) for linux/arm64 and linux/amd64. This image is how the profiles
# are qualified: `qp.py qualify` inside it must report QUALIFIED with nothing missing and nothing
# skipped. It holds no credential and needs no network at run time.
#
# Build (context is quality-profiles/):
#   docker build -f quality-profiles/toolchain/Dockerfile -t gecq-qp-toolchain quality-profiles
# Qualify a checkout:
#   quality-profiles/toolchain/qualify.sh
FROM python@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ARG TARGETARCH
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git libatomic1 unzip xz-utils \
 && rm -rf /var/lib/apt/lists/*

# Python tools: exact versions, every wheel verified against the hashes in requirements.txt.
COPY toolchain/requirements.txt /opt/qp/requirements.txt
RUN pip install --require-hashes --only-binary :all: -r /opt/qp/requirements.txt

# Binary tools: fetch, verify, unpack.
COPY toolchain/assets.txt toolchain/install-assets.sh /opt/qp/
RUN sh /opt/qp/install-assets.sh "${TARGETARCH}"
ENV PATH=/usr/local/go/bin:/usr/local/node/bin:$PATH GOFLAGS=-buildvcs=false GOTOOLCHAIN=local

# Node toolchain from the committed lockfile, kept outside any mounted checkout.
COPY package.json package-lock.json /opt/qp/node/
RUN cd /opt/qp/node && npm ci --no-audit --no-fund && npm cache clean --force

# golangci-lint and tflint build and plugin caches must be writable by any user.
ENV HOME=/tmp/home GOCACHE=/tmp/home/go-build GOLANGCI_LINT_CACHE=/tmp/home/golangci XDG_CACHE_HOME=/tmp/home/cache
RUN mkdir -p /tmp/home && chmod 1777 /tmp/home
WORKDIR /work
