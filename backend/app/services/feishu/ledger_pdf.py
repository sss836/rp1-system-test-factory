"""Only the authenticated worker can publish the public, illustrated report as a Feishu file."""

import json
import os
import re

from app.core.audit import audit
from app.core.errors import AppError
from app.services import robot_ledger as ledger
from app.services.archive_files import verified_file
from app.services.business_db import digest, need, one
from app.services.feishu.client import FeishuError
from app.services.illustrated_inputs import LAYOUT, supplement
from app.services.ledger_report_pdf import render


def check_chat(chat):
    pin = os.getenv("MFG_LEDGER_PDF_CHAT_SHA256", "")
    if not chat or digest(chat.encode()) != pin:
        raise AppError("report_chat_changed", "整机报告群与授权群不符", 409)


def file_delivery(kind, payload, recipients):
    if kind != "card.ledger_report" or payload.get("source_kind") != "real":
        return False
    if payload.get("edition") and (
        not os.getenv("MFG_LEDGER_PDF_CHAT_SHA256") or not recipients - {""}
    ):
        raise AppError("report_chat_changed", "原报告群配置不可用", 409)
    if not os.getenv("MFG_LEDGER_PDF_CHAT_SHA256"):
        return False
    # Verify ALL recipients before creating any delivery, even after a configuration change.
    for chat in recipients - {""}:
        check_chat(chat)
    return True


def booklet(conn, p):
    rid = p["report_id"]
    ctx = ledger.report_context(conn, rid)
    if (
        ctx.get("revises_id")
        or ctx["state"] != "RENDERED"
        or ctx["sn"] != p["sn"]
        or ctx["simulated"]
        or p.get("source_kind") != "real"
        or str(ctx["id"]) != str(rid)
    ):
        raise AppError("report_identity_mismatch", "报告状态或实机身份不符", 409)
    with verified_file(ctx["storage_path"], ctx["size_bytes"], ctx["sha256"]) as stored:
        pdf = stored.read()
    if p.get("edition"):
        if (
            p["edition"] != "software-v1"
            or not p.get("expected_pdf_sha256")
            or p.get("original_sha256") != ctx["sha256"]
        ):
            raise AppError("report_pdf_mismatch", "软件明细版与原件不匹配", 409)
        pdf = ledger.software_copy(conn, ctx)
    elif (
        not ctx.get("backup_fingerprint") and supplement(ctx["report_rows"]).get("layout") != LAYOUT
    ):
        # Same frozen inputs as the illustrated download. No write to the original.
        ctx.update(derived=True, archive_status=None)
        ctx = ledger.prepare_illustrated(conn, ctx)
        if ctx["simulated"]:
            raise AppError("report_simulated", "模拟数据不能作为实机报告发送", 409)
        pdf = render(ctx)
    sha = digest(pdf)
    if not pdf.startswith(b"%PDF-") or p.get("expected_pdf_sha256", sha) != sha:
        raise AppError("report_pdf_mismatch", "图文报告校验失败", 409)
    if not 0 < len(pdf) < 30 * 1024 * 1024:
        raise AppError("report_pdf_size", "文件超出飞书上传大小范围", 409)
    robot = ctx.get("device")
    if not robot:
        names = {ledger.summary_row(e).get("robot_id") for e in ledger.report_events(conn, ctx)}
        names.discard(None)
        names.discard("")
        robot = next(iter(names)) if len(names) == 1 else ""
    prefix = (
        robot + "_"
        if isinstance(robot, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", robot)
        else ""
    )
    sn = re.sub("[^a-zA-Z0-9_.-]", "_", ctx["sn"])[:64]
    filename = f"RP1_{prefix}{sn}_第{ctx['cycle_n']}轮_r{ctx['revision']}_整机出厂测试报告.pdf"
    if p.get("edition"):
        filename = filename.removesuffix(".pdf") + "_软件明细版.pdf"
    return pdf, filename, sha


def deliver(conn, api, delivery, rid):
    check_chat(delivery["chat_id"])
    source = need(
        one(conn, "SELECT kind,payload FROM mfg_outbox WHERE id=:id", id=delivery["source_event"])
    )
    p = source["payload"]
    if source["kind"] != "card.ledger_report" or p.get("report_id") != rid:
        raise AppError("report_source_mismatch", "飞书投递来源不符", 409)
    if p.get("edition") and not one(
        conn,
        """
            SELECT d.id FROM mfg_message_deliveries d JOIN mfg_outbox o ON o.id=d.source_event
            WHERE o.kind='card.ledger_report' AND o.payload->>'report_id'=:rid
              AND o.payload->>'edition' IS NULL AND d.chat_id=:chat AND d.sent_at IS NOT NULL
            LIMIT 1""",
        rid=str(rid),
        chat=delivery["chat_id"],
    ):
        raise AppError("report_chat_changed", "未找到原群签收记录", 409)
    pdf, filename, sha = booklet(conn, p)
    headers = {"Authorization": "Bearer " + api.tenant_token()}
    stage = "upload"
    try:
        uploaded = api.request(
            "POST",
            "/open-apis/im/v1/files",
            retry_attempts=1,
            timeout=20,
            headers=headers,
            data={"file_type": "pdf", "file_name": filename},
            files={"file": (filename, pdf, "application/pdf")},
        )
        key = (uploaded.get("data") or {}).get("file_key")
        if not isinstance(key, str) or not key.strip():
            raise AppError("feishu_pdf_missing_file_key", "飞书未返回文件标识", 502)
        stage = "send"
        sent = api.request(
            "POST",
            "/open-apis/im/v1/messages",
            retry_attempts=1,
            headers=headers,
            params={"receive_id_type": "chat_id"},
            json={
                "receive_id": delivery["chat_id"],
                "msg_type": "file",
                "uuid": str(delivery["id"]),
                "content": json.dumps({"file_key": key}),
            },
        )
    except FeishuError as exc:
        # Store only numeric status in the outbox. Never log tokens, file keys or body text.
        code = exc.feishu_code or exc.response_status or "unavailable"
        raise AppError(f"feishu_pdf_{stage}_{code}", "飞书文件投递未完成", 502) from None
    meta = sent.get("data") or {}
    mid = meta.get("message_id")
    if (
        not isinstance(mid, str)
        or not mid.strip()
        or meta.get("msg_type", "file") != "file"
        or meta.get("chat_id", delivery["chat_id"]) != delivery["chat_id"]
    ):
        raise AppError("feishu_pdf_receipt", "未能确认飞书文件回执", 502)
    audit(
        conn,
        "ledger.feishu_pdf_sent",
        rid,
        detail={
            "source_event": delivery["source_event"],
            "delivery": str(delivery["id"]),
            "sha256": sha,
            "size_bytes": len(pdf),
            "layout": LAYOUT,
            "edition": p.get("edition"),
            "msg_type": "file",
            "confirmed_type": meta.get("msg_type") == "file",
            "confirmed_chat": meta.get("chat_id") == delivery["chat_id"],
        },
    )
    return mid


def queue_edition(conn, sn, rid, body, user):
    """A single admin-confirmed supplement, unrelated to QA, retries and report revision."""
    from app.services.business_db import enqueue, lock

    rid = str(rid)
    key = "ledger-software-v1:" + rid
    lock(conn, key)
    ctx = ledger.report_context(conn, rid)
    if ctx["sn"] != sn or ctx["sha256"] != body.original_sha256:
        raise AppError("report_pdf_mismatch", "原件版本不一致", 409)
    if not one(
        conn,
        """SELECT 1 FROM mfg_audit WHERE target=:rid
        AND action='ledger.software_download' AND actor_user_id=:actor
        AND detail->>'original_sha256'=:original AND detail->>'sha256'=:preview LIMIT 1""",
        rid=rid,
        actor=user["id"],
        original=body.original_sha256,
        preview=body.preview_sha256,
    ):
        raise AppError("report_preview_required", "请先核对本次明细版 PDF", 409)
    if not one(
        conn,
        """SELECT 1 FROM mfg_audit WHERE target=:rid AND action='ledger.feishu_pdf_sent'
                     AND detail->>'sha256'=:original AND detail->>'confirmed_chat'='true'
                     AND detail->>'msg_type'='file' LIMIT 1""",
        rid=rid,
        original=body.original_sha256,
    ):
        raise AppError("report_scope", "原群尚未确认接收此 PDF", 409)
    prior = one(conn, "SELECT id,payload FROM mfg_outbox WHERE dedupe_key=:k", k=key)
    if prior:
        if prior["payload"].get("expected_pdf_sha256") != body.preview_sha256:
            raise AppError("report_pdf_mismatch", "已有另一份明细版投递记录", 409)
        return dict(source_event=prior["id"], reused=True)
    payload = ledger.report_card(ctx) | dict(
        edition="software-v1",
        original_sha256=body.original_sha256,
        expected_pdf_sha256=body.preview_sha256,
    )
    booklet(conn, payload)
    enqueue(conn, "card.ledger_report", key, payload)
    source = one(conn, "SELECT id FROM mfg_outbox WHERE dedupe_key=:k", k=key)["id"]
    audit(
        conn,
        "ledger.software_requested",
        rid,
        actor=user["id"],
        detail=dict(
            source_event=source,
            reason=body.reason,
            original_sha256=body.original_sha256,
            sha256=body.preview_sha256,
        ),
    )
    return dict(source_event=source, reused=False)
