"""Publish a verified archive version to the site's Feishu review desk."""

import os
from collections import Counter
from uuid import NAMESPACE_URL, UUID, uuid5

from app.config import settings
from app.core.errors import AppError
from app.services import inspection, results
from app.services.archive_files import verified_file
from app.services.business_db import digest, json_value, lock, one, query
from app.services.feishu.client import FeishuClient
from app.services.feishu.messages import page_url
from app.services.result_pdf import render_report
from app.services.result_report_evidence import report_evidence


class ReviewDesk:
    item_type = "归档审核"

    def __init__(self):
        self.base = os.environ["MFG_BITABLE_APP_TOKEN"]
        self.table = os.environ["MFG_BITABLE_REVIEW_TABLE_ID"]
        if not all(s.isascii() and s.isalnum() for s in (self.base, self.table)):
            raise ValueError("Invalid Feishu Base or table identifier")
        self.definition = f"bitable:{self.base}:{self.table}"
        self.path = f"/open-apis/bitable/v1/apps/{self.base}/tables/{self.table}"
        self.api = FeishuClient(settings())

    def request(self, method, path, **kwargs):
        return self.api.request(
            method,
            path,
            retry_attempts=1,
            headers={"Authorization": "Bearer " + self.api.tenant_token()},
            **kwargs,
        )["data"]

    def get(self, record):
        return self.request(
            "GET",
            f"{self.path}/records/{record}",
            params={"user_id_type": "user_id", "automatic_fields": "true"},
        )["record"]

    def existing_review(self, archive, task_id):
        condition = {"field_name": "事项号", "operator": "is", "value": [str(task_id)]}
        rows = self.request(
            "POST",
            self.path + "/records/search",
            params={"page_size": 2},
            json={"filter": {"conjunction": "and", "conditions": [condition]}},
        )["items"]
        if not rows:
            return None
        if len(rows) == 1:
            rid = rows[0]["record_id"]
            row = self.request(
                "GET",
                self.path + "/records/" + rid,
                params={"automatic_fields": "true", "user_id_type": "open_id"},
            )["record"]
            bot = self.api.request(
                "GET",
                "/open-apis/bot/v3/info",
                retry_attempts=1,
                headers={"Authorization": "Bearer " + self.api.tenant_token()},
            )["bot"]
            fields = row["fields"]
            if (
                bot.get("open_id")
                and (row.get("created_by") or {}).get("id") == bot["open_id"]
                and fields.get("事项号") == str(task_id)
                and fields.get("SN") == archive["serial_number"]
                and fields.get("数据版本") == version(archive)
                and fields.get("报告")
                and fields.get("类型") == self.item_type
            ):
                return rid
        raise AppError("bitable_review_conflict", "审批台事项号重复或与原始归档不符", 409)

    def publish(self, conn, archive, task_id):
        existing = self.existing_review(archive, task_id)
        if existing:
            return existing
        rows = results.effective_rows(conn, archive["id"])
        fields = review_fields(conn, archive, rows, task_id)
        fields["类型"] = self.item_type
        fields["报告"] = self.report_attachment(conn, archive, rows)
        # Feishu expects a UUIDv4 client_token. Retries use the same 128-bit identity.
        retry_id = UUID(bytes=uuid5(NAMESPACE_URL, f"{self.definition}/{task_id}").bytes, version=4)
        receipt = self.request(
            "POST",
            self.path + "/records",
            params={"client_token": str(retry_id)},
            json={"fields": fields},
        )["record"]
        return receipt["record_id"]

    def report_attachment(self, conn, archive, rows=None):
        """Reuse one attachment per report version across the tables in this Base."""
        uid, revision = archive["id"], archive["revision"]
        # Replacing or reviewing an archive increments its workflow revision without changing
        # the submitted evidence. A retest has its own archive ID and gets a separate PDF.
        if rows is None:
            rows = results.effective_rows(conn, uid)
        marker = next(
            (
                r
                for r in rows
                if r["row_key"] == "SYS-001/RP002" and "RP1-INSPECTION/1 " in r["notes"]
            ),
            None,
        )
        identity = [self.base, uid]
        frozen = inspection.frozen_report(conn, uid)
        if frozen:
            if frozen["state"] != "RENDERED":
                raise AppError("ledger_report_pending", "本版整机报告未生成完成", 409)
            identity.extend(["ledger-v1", frozen["id"], frozen["sha256"]])
        elif marker:
            from app.services.inspection import ready

            if not ready(conn, uid):
                raise AppError("inspection_pending", "等待无线证据上传完成", 409)
            source = results.archive(conn, marker["source_archive_id"])
            identity.extend(["inspection-v1", source["id"], source["trace_sha256"]])
        key = "bitable.report.v1." + digest(json_value(identity).encode())
        lock(conn, key)
        saved = one(conn, "SELECT detail FROM mfg_integration_state WHERE name=:key", key=key)
        if saved:
            return [{"file_token": saved["detail"]}]
        if frozen:
            try:
                with verified_file(
                    frozen["storage_path"], frozen["size_bytes"], frozen["sha256"]
                ) as file:
                    pdf = file.read()
            except (OSError, ValueError) as exc:
                raise AppError("ledger_report_integrity", "质检报告原件校验失败", 409) from exc
            filename = f"RP1-{frozen['sn']}-r{frozen['revision']}.pdf"
        else:
            motions, history = report_evidence(conn, archive, rows)
            pdf = render_report(
                archive,
                rows,
                motions,
                history,
                uploader=results.report_uploader(conn, archive),
                include_approval=False,
                running_test_enabled=settings().running_test_enabled,
            )
            filename = f"RP1-{uid}-v{revision}.pdf"
        media = self.request(
            "POST",
            "/open-apis/drive/v1/medias/upload_all",
            data={
                "file_name": filename,
                "size": str(len(pdf)),
                "parent_type": "bitable_file",
                "parent_node": self.base,
            },
            files={"file": (filename, pdf, "application/pdf")},
        )
        token = media["file_token"]
        query(
            conn,
            "INSERT INTO mfg_integration_state(name,detail) VALUES(:key,:token)",
            key=key,
            token=token,
        )
        return [{"file_token": token}]


def version(archive):
    return f"{archive['id']}/v{archive['revision']}/{archive['sha256']}"


def review_fields(conn, archive, rows, task_id):
    context = one(
        conn,
        """SELECT u.name, o.order_no,s.tester_name,s.report_uploader,s.overall,
                        EXISTS (SELECT FROM mfg_result_archives older WHERE
                        older.serial_number=a.serial_number AND older.submitted_at<a.submitted_at) AS repeated
                        FROM mfg_result_archives a JOIN mfg_users u ON u.id=a.submitted_by
                        LEFT JOIN mfg_ledger_submissions s ON s.archive_id=a.id AND s.backup_fingerprint IS NOT NULL
                        LEFT JOIN mfg_plan_sns p ON p.sn=a.serial_number
                        LEFT JOIN mfg_work_orders o ON o.id=p.work_order_id WHERE a.id=:id""",
        id=archive["id"],
    )
    projects = Counter(r["verdict"] for r in rows if r["level"] == "项目")
    failures = [f"{r['row_key']} {r['test_name']}" for r in rows if r["verdict"] == "不通过"]
    partial = archive["submission_mode"] == "partial"
    abnormal = bool(
        failures
        or partial
        or projects["未测试"]
        or context["repeated"]
        or projects["待复核"]
        or projects["中断"]
    )
    fields = {
        "事项号": str(task_id),
        "类型": "归档审核",
        "SN": archive["serial_number"],
        "机型": archive["model"],
        "工位": archive["source_id"],
        "提交人": context["report_uploader"] or context["name"],
        "提交时间": int(archive["submitted_at"].timestamp() * 1000),
        "风险等级": "异常" if abnormal else "正常",
        "结论摘要": ("部分提交" if partial else "完整提交")
        + " · 项目汇总 "
        + "，".join(f"{v} {n}" for v, n in sorted(projects.items())),
        "不通过项": "，".join(failures)[:1800] or "无",
        "8443详情": {"text": "查看本版归档", "link": page_url("archive", archive["id"])},
        "数据版本": version(archive),
        "处理状态": "待处理",
    }
    if context["tester_name"]:
        fields["结论摘要"] = (
            f"{context['overall']} · 实际测试人 {context['tester_name']} · "
            f"提交账号 {context['name']} · " + fields["结论摘要"]
        )
    if context["order_no"]:
        fields["工单"] = context["order_no"]
    return fields


def publish_archive(conn, desk, archive_id):
    from app.core.audit import audit

    a = results.archive(conn, archive_id)
    lock(conn, "sn:" + a["serial_number"])
    a = results.archive(conn, archive_id, for_update=True)
    if a["status"] != "PENDING" or a["source_kind"] != "real":
        return None
    task_id = uuid5(NAMESPACE_URL, "mfg-bitable-review:" + str(a["id"]) + ":" + str(a["revision"]))
    prior = one(conn, "SELECT * FROM mfg_approval_tasks WHERE id=:id", id=task_id)
    if prior and prior["instance_code"]:
        if prior["approval_code"] != desk.definition:
            raise AppError("bitable_destination_changed", "已有事项绑定到另一张表", 409)
        return prior["instance_code"]
    occupied = one(
        conn,
        """SELECT t.*, a.status AS archive_status FROM mfg_approval_tasks t
                   LEFT JOIN mfg_result_archives a ON t.archive_id=a.id
                   WHERE t.sn=:sn AND t.kind='review' AND t.state IN ('PENDING','PENDING_CREATE')
                   AND t.id<>:task FOR UPDATE OF t""",
        sn=a["serial_number"],
        task=task_id,
    )
    if occupied:
        if (
            occupied["approval_code"] == desk.definition
            and occupied["archive_status"] == "SUPERSEDED"
        ):
            from app.services.feishu.bitable_decisions import invalidate

            invalidate(conn, desk, occupied)
        else:
            raise AppError("approval_already_pending", "该整机已有待审事项", 409)
    record = desk.publish(conn, a, task_id)
    query(
        conn,
        """INSERT INTO mfg_approval_tasks
          (id,kind,sn,archive_id,archive_revision,initiator_user_id,state,approval_code,instance_code)
          VALUES (:task,'review',:sn,:id,:revision,:user,'PENDING',:definition,:record)""",
        task=task_id,
        sn=a["serial_number"],
        id=a["id"],
        revision=a["revision"],
        user=a["submitted_by"],
        definition=desk.definition,
        record=record,
    )
    audit(
        conn,
        "bitable.review_published",
        str(task_id),
        detail={"record_id": record, "archive_id": str(a["id"])},
    )
    return record
