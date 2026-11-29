#!/usr/bin/env bash
source "$(dirname "$0")/../../scripts/ops-common.sh"
# The helper sees read-only business file volumes and a dedicated backup volume.
"${compose[@]}" run --rm --no-deps -T backup backup
