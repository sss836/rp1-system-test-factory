#!/usr/bin/env bash
set -euo pipefail
root_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
private_dir=${MFG_SECRETS_DIR:-$root_dir/deploy/secrets}
export MFG_ENV_FILE="$private_dir/.env.prod"
compose=(docker compose --project-directory "$root_dir/deploy" --env-file "$MFG_ENV_FILE" -f "$root_dir/deploy/compose.prod.yml")
project=${MFG_PROJECT:-rp1-mfg}
[[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || { echo "Compose 项目名无效" >&2; exit 2; }
if [[ -n ${MFG_BACKUP_NAS_DIR:-} ]]; then
    [[ -d "$MFG_BACKUP_NAS_DIR" && "$MFG_BACKUP_NAS_DIR" == /* ]] || { echo "异地备份路径需要已挂载的绝对目录" >&2; exit 2; }
    compose+=(-f "$root_dir/deploy/backup/compose.nas.yml")
fi
compose+=(-p "$project")
