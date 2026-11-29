#!/usr/bin/env bash
source "$(dirname "$0")/ops-common.sh"
endpoint=$(python3 "$root_dir/scripts/check_deploy.py" "$private_dir")
if [[ ${1:-} == --check ]]; then echo "部署配置检查通过"; exit 0; fi
export MFG_RELEASE_KEY="$private_dir/release-public.pem" MFG_TLS_DIR="$private_dir/tls"
if [[ ${MFG_PULL_IMAGES:-0} == 1 ]]; then
    "${compose[@]}" --profile ops pull
else
    "${compose[@]}" --profile ops build
fi
"${compose[@]}" up -d --wait postgres
read -r -p "为项目 $project 执行数据库升级？请输入完整项目名：" confirm
[[ "$confirm" == "$project" ]] || { echo "迁移未执行" >&2; exit 2; }
"${compose[@]}" run --rm --no-deps api alembic upgrade head
"${compose[@]}" --profile production up -d --no-build
curl --fail --silent --show-error --retry 15 --retry-all-errors --retry-delay 2 --max-time 5 "$endpoint/readyz" >/dev/null
for attempt in {1..24}; do
    if [[ $("${compose[@]}" exec -T postgres psql -XAt -U mfg -d mfg -c "select exists(select from mfg_integration_state where name='connector' and at>now()-interval '60 seconds')") == t ]]; then
        echo "API 和飞书连接器心跳正常"; exit 0
    fi
    sleep 5
done
echo "飞书连接器未报告新鲜心跳，请核查出站网络、应用权限和日志。" >&2
exit 1
