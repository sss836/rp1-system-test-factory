"""Read-only diagnosis and explicit, idempotent report-only corrections."""

from uuid import uuid4

from app.core.audit import audit
from app.core.errors import AppError
from app.services import ledger_archive, ledger_backup, report_freeze
from app.services import robot_ledger as ledger
from app.services.business_db import digest, enqueue, json_value, lock, one, query
from app.services.illustrated_inputs import LAYOUT
from app.services.report_details import rows_at_submission


def inspect(conn, rid):
    c = ledger.report_context(conn, rid)
    if c["revises_id"] or not c["model"]:
        raise AppError("revision_scope", "请选择已确认机型的原始提交版本进行检查", 409)
    cid = c["cycle_id"]
    events = ledger.report_events(conn, c)
    states, rows = rows_at_submission(events, cid, c["effective_rows"])
    robots = {r["robot_id"] for r in rows.values() if r.get("robot_id")}
    if len(robots) != 1 or c["simulated"]:
        raise AppError("revision_scope", "未能确认唯一的实机身份", 409)
    robot = robots.pop()
    cutoff = c["submitted_at"]
    # Use the server's first receipt time as well as the original measurement time.
    snaps = [
        s
        for s in ledger_backup.inventory(conn, cid)
        if s["recorded_at"] <= cutoff
        and s["manifest"]["robot_id"] == robot
        and s["manifest"]["model"] == c["model"]
        and s["manifest"]["source_kind"] == "ros2"
    ]
    old = c.get("measurements")
    supplied = (
        {"wireless_records": old["submitted_wireless"], "wireless_digest": old["wireless_digest"]}
        if old
        else {}
    )
    facts = report_freeze.collect(
        conn,
        ledger.cycle_row(conn, cid),
        c["model"],
        robot,
        events,
        states,
        rows,
        snaps,
        supplied,
        cutoff,
    )
    # A report-only revision must carry the same frozen version fields as its source.
    # Do not introduce new keys into the fingerprint of a legacy replay.
    if old and "board_versions" in old:
        from app.services.board_versions import observations

        if observations(rows) != old["board_versions"]:
            raise AppError("report_facts_invalid", "原报告自检版本与冻结依据不符", 409)
        facts["board_versions"] = old["board_versions"]
    pins = [s["fingerprint"] for s in snaps]
    blocked = [
        v["reason"]
        for k, v in facts["motor_checks"].items()
        if not v["complete"] and states[k].get("verdict") == "通过"
    ]
    from app.services.motor_receipts import check_retests

    try:
        check_retests(events, states, motor_checks=facts["motor_checks"])
    except AppError as exc:
        blocked.append(exc.message)
    if c["overall"] == "通过":
        from app.services.ledger_core import board_issue

        issue = board_issue(states)
        if issue:
            blocked.append(issue)
    if not pins:
        blocked.append("截止原提交时间缺少可信备份")
    if (
        not states.get("SYS-001", {}).get("board_batch")
        and states.get("SYS-001", {}).get("verdict") == "通过"
    ):
        blocked.append("原自检缺少可核验批次")
    if c["state"] != "RENDERED":
        blocked.append("原报告尚未完成生成")
    fingerprint = digest(
        json_value([str(c["id"]), c["sha256"], c["basis_digest"], cutoff, pins, facts]).encode()
    )
    prior = one(
        conn,
        """SELECT r.id,s.revision FROM mfg_ledger_submissions s JOIN mfg_ledger_reports r
        ON r.submission_id=s.id WHERE s.revises_id=:s AND s.preview_digest=:p""",
        s=c["submission_id"],
        p=fingerprint,
    )
    preview = dict(
        report_id=str(c["id"]),
        sn=c["sn"],
        original_revision=c["revision"],
        cutoff=cutoff,
        preview_digest=fingerprint,
        blocked=blocked,
        can_revise=not blocked and not prior,
        existing=prior,
        backups=len(pins),
        **report_freeze.public(facts),
    )
    return preview, c, events, states, rows, facts, pins


def revise(conn, rid, body, user):
    source = ledger.report_context(conn, rid)
    lock(conn, "ledger:" + source["sn"])
    preview, c, events, states, rows, facts, pins = inspect(conn, rid)
    if body.confirmed is not True or body.preview_digest != preview["preview_digest"]:
        raise AppError("revision_stale", "预览依据变化，请重新核对", 409)
    if prev := preview["existing"]:
        return dict(report_id=str(prev["id"]), revision=prev["revision"], reused=True)
    if preview["blocked"]:
        raise AppError("revision_incomplete", "；".join(preview["blocked"]), 409)
    reason = body.reason.strip()
    if len(reason) < 2:
        raise AppError("revision_reason", "请填写修订原因", 422)
    sid, report = uuid4(), uuid4()
    n = one(
        conn,
        "SELECT max(revision)+1 AS n FROM mfg_ledger_submissions WHERE cycle_id=:cid",
        cid=c["cycle_id"],
    )["n"]
    lines = c["report_rows"]
    root = next(r for r in lines if r["row_key"] == "SYS-001")
    meta = root.setdefault("supplement", {})
    meta.pop("wireless_ref", None)
    meta.update(
        report_freeze.public(facts),
        layout=LAYOUT,
        event_ids=sorted(e["event_id"] for e in events),
        simulated=False,
    )
    data = dict(
        basis_digest=c["basis_digest"],
        tester_name=c["tester_name"] or "",
        report_uploader=c["report_uploader"] or "",
        source_report=str(rid),
        source_archive=c["archive_id"],
        source_cutoff=c["submitted_at"],
        **report_freeze.public(facts),
    )
    raw, trace = ledger_archive.export(
        c["sn"],
        c["model"],
        c["station_id"] or "",
        data,
        states,
        report_freeze.projected(rows, facts),
        events,
        pins,
        False,
        [],
    )
    facts["revision_files"] = {"results.csv": raw.decode(), "results.trace.json": trace.decode()}
    query(
        conn,
        """INSERT INTO mfg_ledger_submissions
        (id,cycle_id,sn,revision,basis_digest,event_count,effective_rows,report_rows,overall,
         acknowledged_rows,ack_note,model,executor_id,executor_name,station_id,client_version,
         revises_id,revision_reason,preview_digest,wireless_digest)
        SELECT :id,cycle_id,sn,:n,basis_digest,event_count,effective_rows,CAST(:lines AS jsonb),overall,
         acknowledged_rows,ack_note,model,:actor,:name,station_id,client_version,id,:reason,:p,:wd
        FROM mfg_ledger_submissions WHERE id=:old""",
        id=sid,
        n=n,
        lines=json_value(lines),
        actor=user["id"],
        name=user.get("name") or "",
        reason=reason,
        p=body.preview_digest,
        wd=facts["wireless_digest"],
        old=c["submission_id"],
    )
    query(conn, "INSERT INTO mfg_ledger_reports(id,submission_id) VALUES(:r,:s)", r=report, s=sid)
    query(
        conn,
        """INSERT INTO mfg_ledger_report_backups(report_id,cycle_id,fingerprint)
        SELECT :r,cycle_id,fingerprint FROM mfg_ledger_backups WHERE cycle_id=:cid
        AND fingerprint=ANY(CAST(:pins AS text[]))""",
        r=report,
        cid=c["cycle_id"],
        pins=pins,
    )
    enqueue(
        conn,
        "ledger.report.render",
        f"ledger-render:{report}",
        {"report_id": report, "sn": c["sn"]},
    )
    audit(
        conn,
        "ledger.report.revision",
        str(report),
        actor=user["id"],
        detail=dict(
            original=str(rid), reason=reason, preview_digest=body.preview_digest, revision=n
        ),
    )
    try:
        report_freeze.persist(conn, sid, facts)
    except OSError as exc:
        raise AppError("ledger_storage_failed", "修订归档写入失败，本次修订已取消", 503) from exc
    return dict(report_id=str(report), revision=n, reused=False)
