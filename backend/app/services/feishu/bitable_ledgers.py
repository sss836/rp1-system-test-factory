"""Read-model projections. Never import factual fields from Base into manufacturing."""

import json
import os
from datetime import UTC, datetime
from urllib.parse import urlencode
from uuid import NAMESPACE_URL, UUID, uuid5

from app.config import settings
from app.core.errors import AppError
from app.services import inspection, results
from app.services.business_db import digest, json_value, lock, one, query
from app.services.feishu.messages import page_url

STATUS = {"PENDING": "待审", "APPROVED": "已批准", "REJECTED": "已驳回", "SUPERSEDED": "已被替代"}
UNIT_STATE = {
    "TESTING": "测试中",
    "HAS_FAIL": "有不通过",
    "ALL_PASS": "全部通过",
    "PENDING_REVIEW": "待审核",
}


def iso_ms(value):
    return int(value.timestamp() * 1000) if value else None


def report_link(path, label):
    return {
        "text": label,
        "link": settings().public_base_url.rstrip("/") + "/api/v1/factory/outgoing/" + path,
    }


def archive_fields(conn, uid):
    a = one(
        conn,
        """SELECT a.*,u.name FROM mfg_result_archives a JOIN mfg_users u ON u.id=a.submitted_by
                     WHERE a.id=:id AND a.source_kind='real'""",
        id=uid,
    )
    if not a:
        return None
    frozen = inspection.frozen_report(conn, uid)
    e = (
        None
        if frozen
        else one(
            conn,
            """SELECT e.id,f->>'path' AS filename,f->>'sha256' AS sha FROM mfg_evidence e
                CROSS JOIN LATERAL jsonb_array_elements(e.manifest->'files') f
                WHERE e.archive_id=:id AND e.state='READY' AND f->>'kind'='report_pdf'
                ORDER BY e.completed_at DESC,e.id LIMIT 1""",
            id=uid,
        )
    )
    fields = {
        "归档号": str(uid),
        "SN": a["serial_number"],
        "工位": a["source_id"],
        "提交人": a["name"],
        "提交时间": iso_ms(a["submitted_at"]),
        "提交方式": "部分" if a["submission_mode"] == "partial" else "完整",
        "状态": STATUS[a["status"]],
        "软件版本": a["client_version"],
        "报告": report_link(
            "evidence/" + str(e["id"]) + "/file?" + urlencode({"name": e["filename"]}), "本版 PDF"
        )
        if e
        else None,
        "报告文件名": e["filename"] if e else None,
        "报告SHA256": e["sha"] if e else None,
    }
    if frozen:
        fields["提交人"] = frozen["report_uploader"]
        if frozen["state"] == "RENDERED":
            fields["报告"] = report_link(
                f"ledger/{frozen['sn']}/reports/{frozen['id']}.pdf", "本版 PDF"
            )
            fields["报告文件名"] = f"RP1-{frozen['sn']}-r{frozen['revision']}.pdf"
            fields["报告SHA256"] = frozen["sha256"]
    return fields


def unit_fields(conn, sn):
    u = one(
        conn,
        """SELECT u.*,o.order_no,a.id AS archive,a.source_id,a.status AS review_status,
               (SELECT max(decided_at) FROM mfg_releases WHERE sn=u.sn) AS released_at
               FROM mfg_units u LEFT JOIN mfg_work_orders o ON o.id=u.work_order_id
               CROSS JOIN LATERAL (SELECT id,source_id,status FROM mfg_result_archives WHERE serial_number=u.sn
                 AND source_kind='real' ORDER BY submitted_at DESC,id DESC LIMIT 1) a WHERE u.sn=:sn""",
        sn=sn,
    )
    if not u:
        return None
    counts = u["counts"]
    failed = [code for code, r in u["latest"].items() if r.get("verdict") == "不通过"]
    released = u["release_state"] == "RELEASED"
    fields = {
        "SN": sn,
        "机型": u["model"],
        "工单": u["order_no"],
        "当前状态": "已放行" if released else UNIT_STATE[u["summary_state"]],
        "通过项数": counts.get("通过", 0),
        "总项数": sum(counts.values()) - counts.get("不适用", 0),
        "不通过项摘要": "，".join(sorted(failed)) or "无",
        "最近工位": u["source_id"],
        "最近测试时间": iso_ms(u["last_tested_at"]),
        "最近审核结论": STATUS[u["review_status"]],
        "放行时间": iso_ms(u["released_at"]) if released else None,
        "最新报告": report_link("archives/" + str(u["archive"]) + "/latest-report.pdf", "最新 PDF"),
        "8443详情": {"text": "整机详情", "link": page_url("unit", sn)},
    }
    return u["archive"], fields


def upsert(conn, desk, table, primary, fields, *, on_create=None):
    if not table.isascii() or not table.isalnum():
        raise ValueError("Invalid ledger table identifier")
    value = fields[primary]
    key = "bitable.ledger." + digest(json_value([desk.base, table, primary, value]).encode())
    lock(conn, key)
    saved = one(conn, "SELECT detail,at FROM mfg_integration_state WHERE name=:key", key=key)
    prev = json.loads(saved["detail"]) if saved else {}
    sha = digest(json_value(fields).encode())
    now = datetime.now(UTC)
    if prev.get("sha") == sha and (now - saved["at"]).total_seconds() < 86400:
        return prev["record"]
    route = f"/open-apis/bitable/v1/apps/{desk.base}/tables/{table}/records"
    items = desk.request(
        "POST",
        route + "/search",
        params={"page_size": 2},
        json={
            "field_names": [primary],
            "filter": {
                "conjunction": "and",
                "conditions": [{"field_name": primary, "operator": "is", "value": [value]}],
            },
        },
    )["items"]
    if len(items) > 1:
        raise AppError("duplicate_bitable_key", "飞书台账中存在重复主键", 409)
    body = fields | {"同步时间": iso_ms(now)}
    if items:
        record = items[0]["record_id"]
        if prev.get("record", record) != record:
            raise AppError("bitable_record_changed", "飞书台账主键已被其他行占用", 409)
        desk.request("PUT", route + "/" + record, json={"fields": body})
    else:
        # A renamed primary key does not make a new machine. Restore the linked row when it exists.
        if prev.get("record"):
            from app.services.feishu.client import FeishuError

            try:
                desk.request("PUT", route + "/" + prev["record"], json={"fields": body})
                record = prev["record"]
            except FeishuError as exc:
                if exc.feishu_code != 1254043:
                    raise
                prev.pop("record")
        if not prev.get("record"):
            token = UUID(
                bytes=uuid5(NAMESPACE_URL, key + str(saved["at"] if saved else "")).bytes, version=4
            )
            record = desk.request(
                "POST",
                route,
                params={"client_token": str(token)},
                json={
                    "fields": (on_create or {}) | {k: v for k, v in body.items() if v is not None}
                },
            )["record"]["record_id"]
    query(
        conn,
        """INSERT INTO mfg_integration_state(name,detail) VALUES(:k,:v)
             ON CONFLICT(name) DO UPDATE SET detail=excluded.detail,at=now()""",
        k=key,
        v=json_value({"record": record, "sha": sha}),
    )
    return record


def sync_record(conn, desk, kind, key, *, facts_only=False):
    if kind == "archive":
        archive_id, fields = key, archive_fields(conn, key)
        table = os.environ["MFG_BITABLE_ARCHIVES_TABLE_ID"]
        primary = "归档号"
    else:
        unit = unit_fields(conn, key)
        if unit is None:
            return None
        archive_id, fields = unit
        table = os.environ["MFG_BITABLE_UNITS_TABLE_ID"]
        primary = "SN"
    if not fields:
        return None
    if not facts_only:
        return upsert(conn, desk, table, primary, fields)
    # Base owns the workflow. Keep an allowlist so a future field cannot overwrite a decision.
    if kind == "archive":
        owned = (
            "归档号",
            "SN",
            "工位",
            "提交人",
            "提交时间",
            "提交方式",
            "软件版本",
            "报告",
            "报告文件名",
            "报告SHA256",
        )
        initial = {"状态": "待审"}
    else:
        owned = (
            "SN",
            "机型",
            "工单",
            "通过项数",
            "总项数",
            "不通过项摘要",
            "最近工位",
            "最近测试时间",
            "最新报告",
            "8443详情",
        )
        initial = {"当前状态": "待审核"}
    payload = {k: fields[k] for k in owned}
    from app.services.inspection import ready

    if not ready(conn, archive_id):
        return None
    payload["PDF 附件"] = desk.report_attachment(conn, results.archive(conn, archive_id))
    return upsert(conn, desk, table, primary, payload, on_create=initial)
