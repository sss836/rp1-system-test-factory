"""Apply edits witnessed by Feishu, always binding to the stored record ID."""

import json

from app.core.audit import audit
from app.services import approvals, approver_directory, results
from app.services.business_db import enqueue, lock, one, query
from app.services.feishu.bitable_reviews import version

CHOICES = {"批准": "APPROVED", "驳回": "REJECTED"}


def option_value(raw):
    if not isinstance(raw, str) or not raw:
        return ""
    try:
        raw = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(raw, list):
        raw = raw[0] if len(raw) == 1 else None
    if isinstance(raw, dict):
        raw = raw.get("id") or raw.get("name") or raw.get("text")
    return raw if isinstance(raw, str) else ""


def capture(conn, desk, header, event, decision_field, options):
    if (
        header.app_id != desk.api.cfg.feishu_app_id
        or event.file_token != desk.base
        or event.table_id != desk.table
        or event.file_type != "bitable"
        or not header.event_id
    ):
        return
    actor = getattr(event.operator_id, "user_id", None)
    for action in event.action_list or ():
        if action.action != "record_edited" or not action.record_id:
            continue
        old = {x.field_id: option_value(x.field_value) for x in action.before_value or ()}
        new = {x.field_id: option_value(x.field_value) for x in action.after_value or ()}
        value = new.get(decision_field)
        if not value or value == old.get(decision_field):
            continue
        choice = options.get(value, value)
        if choice not in CHOICES:
            continue
        enqueue(
            conn,
            "bitable.review.edit",
            f"desk-edit:{header.event_id}:{action.record_id}",
            {
                "event": header.event_id,
                "record": action.record_id,
                "choice": choice,
                "actor": actor,
                "at": event.update_time * 1000
                if event.update_time and event.update_time < 10**11
                else event.update_time,
                "definition": desk.definition,
            },
        )


def locked_task(conn, desk, record):
    key = one(
        conn,
        "SELECT sn FROM mfg_approval_tasks WHERE instance_code=:r AND approval_code=:c",
        r=record,
        c=desk.definition,
    )
    if not key:
        return None
    lock(conn, "sn:" + key["sn"])
    return one(conn, "SELECT * FROM mfg_approval_tasks WHERE instance_code=:r FOR UPDATE", r=record)


def same_edit(remote_ms, event_ms):
    if not remote_ms or not event_ms:
        return False
    # The drive event may supply whole seconds; the records API returns milliseconds.
    return int(remote_ms) // 1000 == int(event_ms) // 1000


def decide(conn, desk, edit):
    if desk.definition != edit["definition"]:
        return
    task = locked_task(conn, desk, edit["record"])
    if not task or task["state"] != "PENDING":
        return
    archive = results.archive(conn, task["archive_id"], for_update=True)
    if archive["revision"] != task["archive_revision"] or archive["status"] != "PENDING":
        invalidate(conn, desk, task)
        return
    record = desk.get(task["instance_code"])
    fields = record["fields"]
    if fields.get("审核结论") != edit["choice"]:
        return  # A newer edit already replaced or cleared this decision.
    actor = edit.get("actor")
    comment = (fields.get("审核意见") or "").strip()
    reason = None
    accounts = []
    if not actor:
        reason = "飞书未返回本次审核人的租户 user_id"
    elif (record.get("last_modified_by") or {}).get("id") != actor or not same_edit(
        record.get("last_modified_time"), edit["at"]
    ):
        reason = "记录在此次审核后又被修改，请重新核对并选择结论"
    elif (
        fields.get("事项号"),
        fields.get("类型"),
        fields.get("SN"),
        fields.get("机型"),
        fields.get("数据版本"),
    ) != (
        str(task["id"]),
        "归档审核",
        archive["serial_number"],
        archive["model"],
        version(archive),
    ):
        reason = "事项身份或归档版本有变化"
    elif edit["choice"] == "驳回" and not comment:
        reason = "驳回需要填写审核意见"
    else:
        why, accounts = approver_directory.check(conn, [actor], "review")
        if why:
            reason = {
                "approver_unbound": "审核人未绑定平台账号",
                "approver_disabled": "审核人平台账号已停用",
                "approver_role_invalid": "该账号没有归档审核权限",
            }.get(why, why)
    if reason:
        audit(
            conn,
            "bitable.decision_declined",
            str(task["id"]),
            detail={"event": edit["event"], "actor": actor, "reason": reason},
        )
        enqueue(
            conn,
            "bitable.review.feedback",
            "desk-error:" + edit["event"] + ":" + edit["record"],
            {
                "record": edit["record"],
                "event": edit["event"],
                "choice": edit["choice"],
                "reason": reason,
                "modified_at": record.get("last_modified_time"),
            },
        )
        return
    detail = {
        "source": "bitable",
        "event_id": edit["event"],
        "instance_code": edit["record"],
        "approval_code": desk.definition,
        "update_time": edit["at"],
        "actor": actor,
        "choice": edit["choice"],
        "comment": comment,
        "version": version(archive),
    }
    approvals.apply_verified_decision(
        conn,
        task,
        edit["record"],
        detail,
        CHOICES[edit["choice"]],
        [actor],
        [comment] if comment else [],
        actor_accounts=accounts,
    )
    audit(
        conn,
        "bitable.decision_applied",
        str(task["id"]),
        detail=detail | {"platform_accounts": accounts},
    )
    enqueue(
        conn,
        "bitable.review.feedback",
        "desk-applied:" + edit["event"] + ":" + edit["record"],
        {"record": edit["record"]},
    )


def invalidate(conn, desk, task):
    query(
        conn,
        """UPDATE mfg_approval_tasks SET state='SUPERSEDED',updated_at=now()
                   WHERE id=:id AND state='PENDING'""",
        id=task["id"],
    )
    enqueue(
        conn,
        "bitable.review.feedback",
        "desk-stale:" + str(task["id"]),
        {"record": task["instance_code"]},
    )


def feedback(conn, desk, payload):
    t = locked_task(conn, desk, payload["record"])
    if not t:
        return
    record = desk.get(payload["record"])
    if t["state"] == "SUPERSEDED":
        values = {"处理状态": "已失效", "处理说明": "归档已有新版本或审核依据已变更"}
    elif t["state"] in {"APPROVED", "REJECTED"}:
        d = one(
            conn,
            """SELECT status,approvers,comments,decided_at FROM mfg_approval_decisions
                 WHERE task_id=:id AND applied ORDER BY id DESC LIMIT 1""",
            id=t["id"],
        )
        values = {
            "处理状态": "已生效",
            "处理说明": "8443 已登记审核结论",
            "类型": "归档审核",
            "SN": t["sn"],
            "审核结论": "批准" if d["status"] == "APPROVED" else "驳回",
            "审核意见": "、".join(d["comments"]) or None,
            "生效审核人": "、".join(d["approvers"]),
            "生效时间": int(d["decided_at"].timestamp() * 1000),
        }
    elif t["state"] == "PENDING" and payload.get("reason"):
        if record.get("last_modified_time") != payload.get("modified_at"):
            return
        values = {
            "处理状态": "被拒绝",
            "处理说明": payload["reason"] + "。更正后重新选择审核结论。",
        }
    else:
        return
    changes = {k: v for k, v in values.items() if record["fields"].get(k) != v}
    if changes:
        desk.request("PUT", f"{desk.path}/records/{payload['record']}", json={"fields": changes})
