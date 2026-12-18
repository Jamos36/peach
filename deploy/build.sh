#!/usr/bin/env bash
# Build the ARGUS image from operator-supplied packages only. No public index is contacted.
# Usage: deploy/build.sh [SUPPLY_DIR]   (default /opt/argus-supply; see docs/ops/supply_directory_map.md)
# Extra docker build flags can be passed via ARGUS_BUILD_FLAGS (e.g. "--network none").
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
supply="${1:-/opt/argus-supply}"
version="$(python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' "$repo/backend/pyproject.toml")"
inventory="$(sha256sum "$repo/deploy/inventory/inventory.json" | cut -d' ' -f1)"
# shellcheck disable=SC2086
docker build ${ARGUS_BUILD_FLAGS:-} --pull=false \
  --build-context supply="$supply" \
  --build-arg ARGUS_VERSION="$version" --build-arg INVENTORY_SHA256="$inventory" \
  -t "argus:$version" "$repo"
echo "built argus:$version (inventory sha256 $inventory)"
