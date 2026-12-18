#!/usr/bin/env bash
# DEV ONLY. Fills a local supply directory so the image build can be verified on a connected
# development machine. On the air-gapped site the operator supplies these artifacts by hand
# (docs/ops/supply_directory_map.md); this script is not part of the product and never runs there.
#
# Usage: deploy/supply/fetch_dev_wheelhouse.sh [SUPPLY_DIR]   (default /tmp/argus-supply)
# Produces SUPPLY_DIR/wheels/runtime (linux x86_64, CPython 3.13 wheels) and SUPPLY_DIR/npm (npm cache).
set -euo pipefail
repo="$(cd "$(dirname "$0")/../.." && pwd)"
supply="${1:-/tmp/argus-supply}"
mkdir -p "$supply/wheels/runtime" "$supply/npm"

# Hash-pinned download of exactly the runtime set the image installs.
uvx pip download --quiet --require-hashes --only-binary=:all: --no-deps \
  --python-version 3.13 --implementation cp --abi cp313 \
  --platform manylinux_2_28_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64 \
  --platform linux_x86_64 \
  -d "$supply/wheels/runtime" -r "$repo/deploy/requirements-runtime.txt"

# npm cache for `npm ci --offline` in the frontend build stage. Installs into a throwaway copy.
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cp "$repo/frontend/package.json" "$repo/frontend/package-lock.json" "$tmp/"
(cd "$tmp" && npm ci --cache "$supply/npm" --ignore-scripts --no-audit --no-fund --loglevel=error --update-notifier=false)
echo "supply ready: $supply"
