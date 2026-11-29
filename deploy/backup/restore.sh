#!/usr/bin/env bash
source "$(dirname "$0")/../../scripts/ops-common.sh"
[[ $# == 2 ]] || { echo "用法：restore.sh 新Compose项目 已完成的备份编号" >&2; exit 2; }
target=$1
[[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ && "$target" != "$project" ]] || { echo "必须使用不同的新项目" >&2; exit 2; }
[[ "$2" =~ ^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$ ]] || { echo "备份编号格式无效" >&2; exit 2; }
exec 9>"/tmp/rp1-mfg-restore-$target.lock"
flock -n 9 || { echo "另一个恢复任务正在准备该项目" >&2; exit 1; }
docker volume inspect "${project}_mfg-backup" >/dev/null
for type in container network volume; do
    result=$(docker "$type" ls -q --filter "label=com.docker.compose.project=$target" $([[ $type != container ]] || echo -a))
    [[ -z "$result" ]] || { echo "目标 Compose 项目已经存在" >&2; exit 2; }
done
for suffix in mfg-pg-data mfg-archive mfg-software mfg-backup; do
    if docker volume inspect "${target}_$suffix" >/dev/null 2>&1; then echo "目标数据卷已经存在" >&2; exit 2; fi
done
compose+=(-p "$target")
"${compose[@]}" up -d --wait postgres
"${compose[@]}" run --rm --no-deps -T \
    -v "${project}_mfg-backup:/backup:ro" -v "${target}_mfg-archive:/archive" -v "${target}_mfg-software:/software" \
    backup restore "$2"
