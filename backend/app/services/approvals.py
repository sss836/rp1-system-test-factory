import os
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError
from app.services import approver_directory
from app.services.business_db import digest, enqueue, json_value, lock, many, need, one, query
from app.services.feishu.messages import page_url
from app.services.production import CATALOG_ROWS, applicable, archive_scope, blocked_in_production


def history(conn, uid, actor, change):
    query(
        conn,
        "INSERT INTO mfg_defect_history(defect_id,actor,change) VALUES(:id,:actor,CAST(:change AS jsonb))",
        id=uid,
        actor=actor,
        change=json_value(change),
    )


def auto_defect(conn, a, source, comment=""):
    rows = many(
        conn,
        "SELECT row_key,test_name,actual_result FROM mfg_result_rows WHERE archive_id=:id AND level='项目' AND verdict='不通过' ORDER BY id",
        id=a["id"],
    )
    keywords = os.getenv("MFG_REJECT_DEFECT_KEYWORDS", "不良,返工,报废").split(",")
    if not rows and not (
        source == "auto_reject" and any(k.strip() and k.strip() in comment for k in keywords)
    ):
        return
    uid = uuid4()
    row = one(
        conn,
        """INSERT INTO mfg_defects(id,sn,archive_id,row_keys,source,phenomenon)
        VALUES(:id,:sn,:archive,:keys,:source,:note) ON CONFLICT DO NOTHING RETURNING id""",
        id=uid,
        sn=a["serial_number"],
        archive=a["id"],
        keys=[x["row_key"] for x in rows],
        source=source,
        note=(comment or "；".join(x["test_name"] for x in rows))[:2000],
    )
    if row:
        history(conn, uid, None, {"source": source, "archive_id": str(a["id"])})
        if source == "auto_fail":
            enqueue(
                conn,
                "card.fail_items",
                "fail:" + str(a["id"]),
                {
                    "sn": a["serial_number"],
                    "archive_id": a["id"],
                    "fail_items": rows[:5],
                    "source_kind": a["source_kind"],
                },
            )


def on_archive(conn, a):
    auto_defect(conn, a, "auto_fail")
    for d in many(
        conn,
        "SELECT id FROM mfg_defects WHERE sn=:sn AND state<>'CLOSED' AND disposition IN ('REWORK','RETEST')",
        sn=a["serial_number"],
    ):
        history(conn, d["id"], a.get("submitted_by"), {"retest_archive_id": a["id"]})


def basis(conn, sn):
    unit = one(
        conn,
        "SELECT model,summary_state,binding_state,last_tested_at,latest FROM mfg_units WHERE sn=:sn",
        sn=sn,
    )
    if not unit or unit["summary_state"] != "ALL_PASS" or unit["binding_state"] != "OK":
        return None
    if one(conn, "SELECT id FROM mfg_defects WHERE sn=:sn AND state<>'CLOSED' LIMIT 1", sn=sn):
        return None
    scoped, model, conflict = archive_scope(conn, sn)
    if not scoped or conflict or unit["model"] != model:
        return None
    head = scoped[-1]
    if blocked_in_production(head["source_kind"]):
        return None
    if head["submitted_at"] != unit["last_tested_at"] or head["status"] != "APPROVED":
        return None
    # Older rejected attempts are historical once each applicable project has a newer approved pass.
    ids = {str(head["id"])}
    for project in CATALOG_ROWS:
        code = project["case_code"]
        if applicable(code, model):
            result = unit["latest"].get(code) or {}
            if (
                result.get("verdict") != "通过"
                or result.get("status") != "APPROVED"
                or not result.get("archive_id")
            ):
                return None
            ids.add(result["archive_id"])
    records = many(
        conn,
        "SELECT id,status,revision FROM mfg_result_archives WHERE serial_number=:sn AND model=:model AND source_kind=:source AND id=ANY(CAST(:ids AS uuid[])) ORDER BY id",
        ids=list(ids),
        sn=sn,
        model=model,
        source=head["source_kind"],
    )
    if len(records) != len(ids) or any(r["status"] != "APPROVED" for r in records):
        return None
    return [{"id": str(r["id"]), "revision": r["revision"]} for r in records]


def after_recompute(conn, sn):
    if not settings().native_approvals:
        # MFG_APPROVAL_CHANNEL=off: no release task; the unit keeps its release state.
        return
    unit = one(conn, "SELECT release_state FROM mfg_units WHERE sn=:sn", sn=sn)
    if not unit or unit["release_state"] not in {"NOT_RELEASED", "NEEDS_RERELEASE"}:
        return
    facts = basis(conn, sn)
    if not facts:
        return
    old = one(
        conn,
        "SELECT id FROM mfg_approval_tasks WHERE sn=:sn AND kind='release' AND release_basis=CAST(:basis AS jsonb) ORDER BY created_at DESC LIMIT 1",
        sn=sn,
        basis=json_value(facts),
    )
    if old:
        return
    last = one(
        conn,
        "SELECT submitted_by FROM mfg_result_archives WHERE id=ANY(CAST(:ids AS uuid[])) ORDER BY submitted_at DESC,id DESC LIMIT 1",
        ids=[f["id"] for f in facts],
    )
    uid = uuid4()
    row = one(
        conn,
        """INSERT INTO mfg_approval_tasks(id,kind,sn,release_basis,initiator_user_id,state)
        VALUES(:id,'release',:sn,CAST(:basis AS jsonb),:user,'PENDING_CREATE') ON CONFLICT DO NOTHING RETURNING id""",
        id=uid,
        sn=sn,
        basis=json_value(facts),
        user=last["submitted_by"],
    )
    if row:
        query(conn, "UPDATE mfg_units SET release_state='RELEASE_PENDING' WHERE sn=:sn", sn=sn)
        enqueue(conn, "approval.instance.create", "instance:" + str(uid), {"task_id": uid})


def submitter(conn, task):
    if task["kind"] == "release" and os.getenv("MFG_RELEASE_INITIATOR_USER_ID"):
        return os.environ["MFG_RELEASE_INITIATOR_USER_ID"]
    row = one(
        conn,
        "SELECT feishu_user_id FROM mfg_users WHERE id=:id AND active",
        id=task["initiator_user_id"],
    )
    return row and (row["feishu_user_id"] or os.getenv("MFG_APPROVAL_INITIATOR_USER_ID"))


def supersede(conn, service, archive_id):
    tasks = many(
        conn,
        "SELECT * FROM mfg_approval_tasks WHERE archive_id=:id AND state IN ('PENDING','PENDING_CREATE') FOR UPDATE",
        id=archive_id,
    )
    archive = need(
        one(conn, "SELECT source_kind FROM mfg_result_archives WHERE id=:id", id=archive_id)
    )
    for t in tasks:
        error = None
        if t["instance_code"] and not blocked_in_production(archive["source_kind"]):
            try:
                service.cancel_instance(t, submitter(conn, t))
            except AppError:
                error = "approval_cancel_failed"
        query(
            conn,
            "UPDATE mfg_approval_tasks SET state='SUPERSEDED',updated_at=now(),last_error=:err WHERE id=:id",
            id=t["id"],
            err=error,
        )


def queue_review(conn, service, event):
    uid = event["payload"]["archive_id"]
    a = need(one(conn, "SELECT * FROM mfg_result_archives WHERE id=:id", id=uid))
    lock(conn, "sn:" + a["serial_number"])
    a = need(one(conn, "SELECT * FROM mfg_result_archives WHERE id=:id", id=uid))
    if a["status"] != "PENDING" or blocked_in_production(a["source_kind"]):
        return
    current = one(
        conn,
        """SELECT t.* FROM mfg_approval_tasks t JOIN mfg_result_archives a ON a.id=t.archive_id
        WHERE t.sn=:serial_number AND t.kind='review' AND t.state IN ('PENDING','PENDING_CREATE')
        AND a.robot_id=:robot_id AND a.model=:model AND a.source_kind=:source_kind""",
        **a,
    )
    if current:
        if str(current["archive_id"]) == str(uid):
            return
        supersede(conn, service, current["archive_id"])
    stage_review(conn, a)


def stage_review(conn, a):
    """Durably reserve the review; only the worker can contact the approval provider."""
    uid = a["id"]
    tid = uuid5(NAMESPACE_URL, "mfg-review:" + str(uid))
    query(
        conn,
        """INSERT INTO mfg_approval_tasks(id,kind,sn,archive_id,archive_revision,initiator_user_id,state)
        VALUES(:id,'review',:sn,:uid,:revision,:user,'PENDING_CREATE') ON CONFLICT DO NOTHING""",
        id=tid,
        sn=a["serial_number"],
        uid=uid,
        revision=a["revision"],
        user=a["submitted_by"],
    )
    enqueue(conn, "approval.instance.create", "instance:" + str(tid), {"task_id": tid})


def take_slot(conn, name, maximum):
    lock(conn, "rate:" + name)
    row = one(
        conn,
        """INSERT INTO mfg_rate_windows(name,calls) VALUES(:name,ARRAY[clock_timestamp()])
        ON CONFLICT(name) DO UPDATE SET calls=ARRAY(SELECT stamp FROM unnest(mfg_rate_windows.calls) stamp
            WHERE stamp>clock_timestamp()-interval '60 seconds')||clock_timestamp()
        WHERE (SELECT count(*) FROM unnest(mfg_rate_windows.calls) stamp WHERE stamp>clock_timestamp()-interval '60 seconds')<:maximum
        RETURNING name""",
        name=name,
        maximum=maximum,
    )
    if not row:
        raise AppError("rate_window_full", "服务请求达到每分钟上限", 429)


def issue(conn, service, tid):
    identity = need(one(conn, "SELECT sn FROM mfg_approval_tasks WHERE id=:id", id=tid))
    lock(conn, "sn:" + identity["sn"])
    task = need(one(conn, "SELECT * FROM mfg_approval_tasks WHERE id=:id FOR UPDATE", id=tid))
    if task["state"] != "PENDING_CREATE":
        return
    sn = task["sn"]
    ids = (
        [entry["id"] for entry in task["release_basis"] or []]
        if task["kind"] == "release"
        else [str(task["archive_id"])]
    )
    a = one(
        conn,
        """SELECT a.*,u.name AS submitter,u.feishu_user_id,o.order_no FROM mfg_result_archives a
        JOIN mfg_users u ON u.id=a.submitted_by LEFT JOIN mfg_plan_sns p ON p.sn=a.serial_number
        LEFT JOIN mfg_work_orders o ON o.id=p.work_order_id WHERE a.serial_number=:sn AND
        a.id=ANY(CAST(:ids AS uuid[])) ORDER BY a.submitted_at DESC,a.id DESC LIMIT 1""",
        sn=sn,
        ids=ids,
    )
    stale = not a or blocked_in_production(a["source_kind"])
    if task["kind"] == "release":
        stale |= not task["release_basis"] or basis(conn, sn) != task["release_basis"]
    elif a:
        stale |= a["status"] != "PENDING" or a["revision"] != task["archive_revision"]
    if stale:
        query(
            conn,
            "UPDATE mfg_approval_tasks SET state='SUPERSEDED',last_error='approval_basis_ineligible',updated_at=now() WHERE id=:id",
            id=tid,
        )
        if task["kind"] == "release":
            query(
                conn,
                "UPDATE mfg_units SET release_state='NEEDS_RERELEASE' WHERE sn=:sn AND release_state='RELEASE_PENDING'",
                sn=sn,
            )
            enqueue(conn, "unit.recompute", "ineligible:" + str(tid), {"sn": sn})
        audit(conn, "approval.ineligible", str(tid), detail={"kind": task["kind"]})
        return
    initiator = submitter(conn, task)
    if not initiator:
        raise AppError("approval_initiator_missing", "发起人缺少飞书用户身份", 422)
    failures = many(
        conn,
        "SELECT row_key,test_name,actual_result FROM mfg_effective_result_rows WHERE archive_id=:id AND level='项目' AND verdict='不通过' ORDER BY id LIMIT 5",
        id=a["id"],
    )
    counts = many(
        conn,
        "SELECT verdict,count(*) AS n FROM mfg_effective_result_rows WHERE archive_id=:id AND level='项目' GROUP BY verdict ORDER BY verdict",
        id=a["id"],
    )
    ctx = {
        "source_kind": a["source_kind"],
        "sn": sn,
        "model": a["model"],
        "work_order": a["order_no"],
        "station": a["source_id"],
        "archive_no": str(a["id"]),
        "submitter": a["submitter"],
        "submitter_id": a["feishu_user_id"],
        "summary": "；".join(f"{r['verdict']} {r['n']}" for r in counts),
        "fail_items": "；".join(
            f"{f['row_key']} {f['test_name']} {f['actual_result']}" for f in failures
        ),
        "versions": a["client_version"],
        "basis": json_value(task["release_basis"]),
        "detail_url": (
            page_url("archive", a["id"]) if task["kind"] == "review" else page_url("unit", sn)
        ),
    }
    if task["kind"] == "review" and not a["feishu_user_id"]:
        ctx["summary"] = f"平台提交人 {a['submitter']} · " + ctx["summary"]
    if a["source_kind"] == "simulated":
        field = "summary" if task["kind"] == "review" else "basis"
        ctx[field] = "【模拟数据 simulated】" + ctx[field]
    take_slot(conn, "approval_create", 90)
    instance = service.create_instance(task["kind"], initiator, ctx, tid, conn=conn)
    query(
        conn,
        "UPDATE mfg_approval_tasks SET approval_code=:code,instance_code=:instance,state='PENDING',updated_at=now(),last_error=NULL WHERE id=:id",
        id=tid,
        code=service.code(task["kind"]),
        instance=instance,
    )
    if task["kind"] == "review":
        enqueue(
            conn,
            "card.review_pending",
            "review-pending:" + str(tid),
            ctx | {"archive_id": a["id"], "task_id": tid},
        )


def decided_time(detail):
    value = detail.get("end_time") or detail.get("update_time")
    if value:
        try:
            return datetime.fromtimestamp(int(value) / 1000, UTC)
        except (ValueError, OverflowError, OSError):
            pass
    return datetime.now(UTC)


def apply(conn, service, instance):
    task = one(
        conn, "SELECT sn FROM mfg_approval_tasks WHERE instance_code=:instance", instance=instance
    )
    if not task:
        raise AppError("approval_task_not_found", "审批实例尚未登记", 409)
    lock(conn, "sn:" + task["sn"])
    t = need(
        one(
            conn,
            "SELECT * FROM mfg_approval_tasks WHERE instance_code=:instance FOR UPDATE",
            instance=instance,
        )
    )
    detail = service.get_instance(instance)
    status = detail.get("status")
    if status == "PENDING":
        return
    if status not in {"APPROVED", "REJECTED", "CANCELED", "DELETED"}:
        raise AppError("unknown_instance_status", "审批实例状态未知", 502)
    sha = digest(json_value(detail).encode())
    if one(
        conn,
        "SELECT id FROM mfg_approval_decisions WHERE task_id=:id AND detail_sha256=:sha",
        id=t["id"],
        sha=sha,
    ):
        return
    tasks = [
        x
        for x in detail.get("task_list", [])
        if x.get("status") in {"APPROVED", "REJECTED", "DONE"}
    ]
    approvers = sorted({x.get("user_id") or "" for x in tasks})
    comments = [str(x["comment"])[:2000] for x in detail.get("timeline", []) if x.get("comment")]
    canceled = status in {"CANCELED", "DELETED"}
    why = None
    accounts = None
    if (
        t["state"] != "PENDING"
        or detail.get("instance_code", instance) != instance
        or detail.get("approval_code") != t["approval_code"]
    ):
        why = "task_or_definition_mismatch"
    elif not canceled:
        # Raises (nothing written yet) when the platform cannot answer; the event retries.
        why, accounts = approver_directory.check(conn, approvers, t["kind"])
    a = None
    if t["kind"] == "review":
        a = need(
            one(
                conn,
                "SELECT * FROM mfg_result_archives WHERE id=:id FOR UPDATE",
                id=t["archive_id"],
            )
        )
        if blocked_in_production(a["source_kind"]):
            why = why or "simulated_in_production"
        elif a["revision"] != t["archive_revision"] or a["status"] != "PENDING":
            why = why or "archive_revision_changed"
    elif not t["release_basis"] or basis(conn, t["sn"]) != t["release_basis"]:
        why = why or "release_basis_changed"
    when = decided_time(detail)
    query(
        conn,
        """INSERT INTO mfg_approval_decisions(task_id,status,approvers,comments,decided_at,detail_sha256,applied,apply_note)
        VALUES(:id,:state,CAST(:users AS jsonb),CAST(:comments AS jsonb),:at,:sha,:applied,:why)""",
        id=t["id"],
        state=status,
        users=json_value(approvers),
        comments=json_value(comments),
        at=when,
        sha=sha,
        applied=why is None,
        why=why,
    )
    release_ids = [entry["id"] for entry in t["release_basis"] or []]
    simulated = (
        a["source_kind"] == "simulated"
        if a
        else bool(
            one(
                conn,
                "SELECT 1 AS simulated FROM mfg_result_archives WHERE id=ANY(CAST(:ids AS uuid[])) AND source_kind='simulated' LIMIT 1",
                ids=release_ids,
            )
        )
    )
    ctx = {
        "source_kind": "simulated" if simulated else "real",
        "sn": t["sn"],
        "archive_id": t["archive_id"],
        "approvers": approvers,
        "comments": comments,
        "task_id": t["id"],
        "decided_at": when,
    }
    if why:
        enqueue(
            conn,
            "alert.approval_rejected_by_system",
            f"unapplied:{t['id']}:{sha}",
            ctx | {"reason": why},
        )
        if t["state"] == "PENDING":
            query(
                conn,
                "UPDATE mfg_approval_tasks SET state=:state,last_error=:why,updated_at=now() WHERE id=:id",
                state="SUPERSEDED" if why == "release_basis_changed" else "FAILED",
                why=why,
                id=t["id"],
            )
    else:
        query(
            conn,
            "UPDATE mfg_approval_tasks SET state=:state,updated_at=now() WHERE id=:id",
            state="CANCELED" if canceled else status,
            id=t["id"],
        )
        if canceled:
            enqueue(conn, "alert.approval_canceled", "canceled:" + str(t["id"]), ctx)
        elif a:
            query(
                conn,
                "UPDATE mfg_result_archives SET status=:state,revision=revision+1 WHERE id=:id",
                state=status,
                id=a["id"],
            )
            if status == "REJECTED":
                auto_defect(conn, a, "auto_reject", "；".join(comments))
                user = one(
                    conn,
                    "SELECT feishu_user_id,name FROM mfg_users WHERE id=:id",
                    id=a["submitted_by"],
                )
                enqueue(
                    conn,
                    "card.review_rejected",
                    "reject:" + str(t["id"]),
                    ctx | {"submitter_id": user["feishu_user_id"], "submitter": user["name"]},
                )
        elif status == "APPROVED":
            query(
                conn,
                "INSERT INTO mfg_releases VALUES(:id,:sn,:task,CAST(:basis AS jsonb),:at,CAST(:users AS jsonb))",
                id=uuid4(),
                sn=t["sn"],
                task=t["id"],
                basis=json_value(t["release_basis"]),
                at=when,
                users=json_value(approvers),
            )
            query(conn, "UPDATE mfg_units SET release_state='RELEASED' WHERE sn=:sn", sn=t["sn"])
            enqueue(conn, "card.released", "released:" + str(t["id"]), ctx)
    if (
        t["kind"] == "release"
        and t["state"] == "PENDING"
        and (why or canceled or status == "REJECTED")
    ):
        query(conn, "UPDATE mfg_units SET release_state='NEEDS_RERELEASE' WHERE sn=:sn", sn=t["sn"])
    enqueue(conn, "unit.recompute", f"decision:{t['id']}:{sha}", {"sn": t["sn"]})
    outcome = {"status": status, "applied": why is None, "reason": why}
    if accounts is not None:
        # Platform accounts the approvers' Feishu user_ids were bound to when this was applied.
        outcome["approver_accounts"] = accounts
    audit(conn, "approval.decision", str(t["id"]), detail=outcome)


def review_details(conn, archive_id):
    return one(
        conn,
        """SELECT t.id,t.state,t.created_at,d.status,d.approvers,d.comments,d.decided_at,d.applied,d.apply_note,NULL::text AS approval_url
        FROM mfg_approval_tasks t LEFT JOIN LATERAL(SELECT * FROM mfg_approval_decisions d WHERE d.task_id=t.id ORDER BY id DESC LIMIT 1) d ON true
        WHERE t.archive_id=:id ORDER BY t.created_at DESC LIMIT 1""",
        id=archive_id,
    )
