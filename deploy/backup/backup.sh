#!/usr/bin/env bash
source "$(dirname "$0")/../../scripts/ops-common.sh"
# The helper sees read-only business file volumes and a dedicated backup volume.
"${compose[@]}" run --rm --no-deps -T backup backup
if [[ -n ${MFG_BACKUP_NAS_DIR:-} ]]; then
    [[ -d "$MFG_BACKUP_NAS_DIR" && "$MFG_BACKUP_NAS_DIR" == /* ]] || { echo "异地备份必须指定已挂载的绝对目录" >&2; exit 2; }
    "${compose[@]}" run --rm --no-deps -T -v "$MFG_BACKUP_NAS_DIR:/nas" --entrypoint rsync backup -aH --checksum /backup/ /nas/
fi
