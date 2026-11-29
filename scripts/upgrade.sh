#!/usr/bin/env bash
source "$(dirname "$0")/ops-common.sh"
previous_api=$("${compose[@]}" images -q api)
previous_web=$("${compose[@]}" images -q web)
[[ -n "$previous_api" && -n "$previous_web" ]] || { echo "未找到已部署的镜像"; exit 1; }
"$root_dir/deploy/backup/backup.sh"
if ! "$root_dir/scripts/deploy.sh"; then
    echo "升级失败。核对新库与旧版本兼容性，再将后端镜像 $previous_api 和网页镜像 $previous_web 标为旧发布标签，按运维手册恢复服务。数据库恢复使用新项目。" >&2
    exit 1
fi
