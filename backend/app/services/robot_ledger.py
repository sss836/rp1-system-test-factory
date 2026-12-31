"""Robot test ledger storage: shared events, cycles, robot identity, final submissions and reports.

Rules live in ``ledger_core``; this module only stores facts and projections. Events and
submissions are append-only (database triggers). Every write for one SN takes the same
advisory lock, so ingestion, identity changes, new cycles and final submissions of one SN are
serialized, while different SNs proceed in parallel.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError
from app.services import board_review, deploy_revision, ledger_decisions, reimage, sn_links
from app.services import ledger_core as core
from app.services.archive_files import publish, verified_file
from app.services.business_db import (
    digest,
    enqueue,
    json_value,
    lock,
    many,
    need,
    one,
    query,
)
from app.services.result_csv import CATALOG

PROJECT_ROWS = [(r["case_code"], r["test_name"]) for r in CATALOG["rows"] if r["level"] == "项目"]
MAX_EVENTS = 256
STATUS = {
    "ledger_invalid_event": 422,
    "ledger_summary_mismatch": 422,
    "ledger_invalid_cycle": 422,
    "ledger_integrity": 409,
    "ledger_basis_stale": 409,
    "ledger_conflict": 422,
    "ledger_ack_mismatch": 422,
}
EVENT_COLUMNS = """event_id,sn,cycle_id,row_key,kind,verdict,parents,hlc_wall,hlc_counter,hlc_origin,
origin,operator,summary_sha256,summary,evidence,legacy_record_id,received_at,received_station"""
APPROVAL_NOTE = "待审核（以飞书审批结果为准）"


def app_error(exc: core.LedgerError):
    return AppError(exc.code, exc.message, STATUS.get(exc.code, 422))


def valid_sn(sn):
    if not isinstance(sn, str) or not core.SN.fullmatch(sn):
        raise AppError("ledger_invalid_sn", "SN 格式无效", 422)
    return sn


def wire(row):
    """Database row -> the event format shared with desktops and robots."""
    return {
        "event_id": row["event_id"],
        "sn": row["sn"],
        "cycle_id": row["cycle_id"],
        "row_key": row["row_key"],
        "kind": row["kind"],
        "verdict": row["verdict"],
        "parents": list(row["parents"]),
        "hlc": [row["hlc_wall"], row["hlc_counter"], row["hlc_origin"]],
        "origin": row["origin"],
        "operator": row["operator"],
        "summary_sha256": row["summary_sha256"],
        # Stored as canonical JSON text: jsonb would renormalise numbers and break summary_sha256.
        "summary": None if row["summary"] is None else json.loads(row["summary"]),
        "evidence": list(row["evidence"]),
        "legacy_record_id": row["legacy_record_id"],
    }


def events_for(conn, cycle_id):
    events = [
        wire(row)
        for row in many(
            conn,
            f"SELECT {EVENT_COLUMNS} FROM mfg_ledger_events WHERE cycle_id=:c ORDER BY hlc_wall,hlc_counter,hlc_origin,event_id",
            c=cycle_id,
        )
    ]

    missing = {e["event_id"]: e for e in events if e["summary_sha256"] and e["summary"] is None}
    if missing:
        for row in many(
            conn,
            "SELECT event_id,summary FROM mfg_ledger_summary_recovery WHERE event_id=ANY(:ids)",
            ids=list(missing),
        ):
            missing[row["event_id"]]["summary"] = json.loads(row["summary"])
    return events


def reviewed_ids(conn, cycle, events, robot):
    """Only open original facts for an unresolved schema-1 pair in the current batch."""
    from app.services import ledger_backup

    if not robot or sum(e["row_key"] == "SYS-001" for e in events) < 2:
        return []
    cid = cycle["cycle_id"]
    group = [e for e in events if e["row_key"] in core.BOARD_GROUP]
    states = core.project(group, cid, robot=robot)
    decision = board_review.candidate(group, states)
    if not decision:
        return []
    for item in reversed(ledger_backup.inventory(conn, cid)):
        manifest = item["manifest"]
        if manifest.get("robot_id") != robot or manifest.get("cycle_id") != cid:
            continue
        for f in manifest["files"]:
            if f["kind"] != "facts":
                continue
            try:
                doc = json.loads(ledger_backup.content(cid, f))
                if (
                    doc["sn"] == cycle["sn"]
                    and doc["cycle_id"] == cid
                    and board_review.verified(
                        core,
                        decision,
                        states,
                        ledger_backup.verified_tables(conn, doc, manifest, cycle["sn"], cid)
                        if doc.get("sn_history")
                        else doc["tables"],
                        robot,
                    )
                ):
                    return [decision["event_id"]]
            except (AppError, KeyError, ValueError, TypeError, OSError):
                continue
    return []


def projection_context(conn, cycle, events):
    robot = (identity(conn, cycle["sn"]) or {}).get("robot_id")
    return dict(robot=robot, strict=True, reviewed=reviewed_ids(conn, cycle, events, robot))


def cycle_row(conn, cycle_id, *, for_update=False):
    return one(
        conn,
        "SELECT * FROM mfg_ledger_cycles WHERE cycle_id=:c" + (" FOR UPDATE" if for_update else ""),
        c=cycle_id,
    )


def latest_cycle(conn, sn):
    return one(conn, "SELECT * FROM mfg_ledger_cycles WHERE sn=:sn ORDER BY n DESC LIMIT 1", sn=sn)


def create_cycle(conn, sn, n, reason, user, model=None):
    sn_links.guard(conn, sn)
    query(
        conn,
        """INSERT INTO mfg_ledger_cycles(cycle_id,sn,n,opened_by,opened_reason,model)
        VALUES(:c,:sn,:n,:by,:reason,:model)""",
        c=core.cycle_id_for(sn, n),
        sn=sn,
        n=n,
        by=user["id"],
        reason=reason,
        model=model,
    )
    audit(
        conn,
        "ledger.cycle_open",
        core.cycle_id_for(sn, n),
        actor=user["id"],
        detail={"reason": reason},
    )
    return cycle_row(conn, core.cycle_id_for(sn, n))


def summary_row(event):
    """Desktops wrap their row result as ``{"entry": {"row": ...}}``; tests and tools may send ``{"row": ...}``."""
    summary = event.get("summary") or {}
    entry = summary.get("entry") if isinstance(summary.get("entry"), dict) else summary
    row = entry.get("row")
    return row if isinstance(row, dict) else {}


def model_of(conn, cycle, events):
    """Production plan first, then an unambiguous recorded axis count."""
    if cycle.get("model"):
        return cycle["model"]
    planned = one(conn, "SELECT model FROM mfg_plan_sns WHERE sn=:sn", sn=cycle["sn"])
    if planned and planned["model"] in ("24轴", "28轴"):
        return planned["model"]
    models = {
        summary_row(e).get("model_dof")
        for e in events
        if summary_row(e).get("model_dof") in (24, 28)
    }
    if len(models) == 1:
        return f"{models.pop()}轴"
    return None


def simulated(events):
    return any(summary_row(event).get("source_kind") == "simulated" for event in events)


def counts(catalog, states, ready):
    lines, overall = core.report_lines(catalog, states)
    return (
        {
            "applicable": sum(1 for item in catalog if item["applicable"]),
            "passed": sum(1 for line in lines if line["display"] == "通过"),
            "not_applicable": sum(1 for line in lines if line["display"] == "通过（不适用）"),
            "pending": len(ready["pending"]),
            "conflicts": len(ready["hard_blockers"]),
            "warnings": sum(1 for s in states.values() if s["status"] == "有效" and s["warning"]),
        },
        lines,
        overall,
    )


def project_progress(cycle, model, events, **context):
    catalog = core.catalog_for(PROJECT_ROWS, model)
    states = core.project(events, cycle["cycle_id"], **context)
    ready = core.readiness(catalog, states)
    numbers, lines, _ = counts(catalog, states, ready)
    rows = [
        {
            "row_key": line["row_key"],
            "name": line["name"],
            "applicable": line["applicable"],
            "display": "冲突" if line["original"] == "冲突" else line["display"],
            "original": line["original"],
            "warning": (states.get(line["row_key"]) or {}).get("warning", ""),
            "origin": (states.get(line["row_key"]) or {}).get("origin"),
        }
        for line in lines
    ]
    if rows:
        basic = next(r for r in rows if r["row_key"] == "SYS-001")
        if basic["original"] in core.PASSING:
            basic["warning"] = core.board_issue(states)
    return numbers, rows


def refresh_progress(conn, cycle, events=None):
    events = events_for(conn, cycle["cycle_id"]) if events is None else events
    model = model_of(conn, cycle, events)
    context = projection_context(conn, cycle, events)
    numbers, rows = project_progress(cycle, model, events, **context)
    last = one(
        conn,
        """SELECT received_at,received_station FROM mfg_ledger_events WHERE cycle_id=:c
        ORDER BY received_at DESC,event_id DESC LIMIT 1""",
        c=cycle["cycle_id"],
    )
    submitted = one(
        conn,
        "SELECT basis_digest FROM mfg_ledger_submissions WHERE cycle_id=:c AND revises_id IS NULL ORDER BY revision DESC LIMIT 1",
        c=cycle["cycle_id"],
    )
    query(
        conn,
        """INSERT INTO mfg_ledger_progress(cycle_id,sn,model,applicable,passed,not_applicable,pending,
        conflicts,warnings,event_count,basis_digest,submitted_basis,last_event_at,last_station,rows,updated_at,review_contract)
        VALUES(:c,:sn,:model,:applicable,:passed,:not_applicable,:pending,:conflicts,:warnings,:n,:basis,
        :submitted,:last_at,:last_station,CAST(:rows AS jsonb),now(),:version)
        ON CONFLICT(cycle_id) DO UPDATE SET model=excluded.model,applicable=excluded.applicable,
        passed=excluded.passed,not_applicable=excluded.not_applicable,pending=excluded.pending,
        conflicts=excluded.conflicts,warnings=excluded.warnings,event_count=excluded.event_count,
        basis_digest=excluded.basis_digest,submitted_basis=excluded.submitted_basis,
        last_event_at=excluded.last_event_at,last_station=excluded.last_station,rows=excluded.rows,review_contract=excluded.review_contract,
        updated_at=now()""",
        c=cycle["cycle_id"],
        sn=cycle["sn"],
        model=model,
        n=len(events),
        basis=core.basis_digest(events, cycle["cycle_id"]),
        submitted=submitted and submitted["basis_digest"],
        last_at=last and last["received_at"],
        last_station=last and last["received_station"],
        rows=json_value(rows),
        version=1 if context["reviewed"] or numbers["conflicts"] else 2,
        **numbers,
    )


def ingest(conn, sn, raw_events, user, station, identity_digest=None):
    """Store the events this end has not seen. Re-sending known events is a no-op."""
    valid_sn(sn)
    if not isinstance(raw_events, list) or not 1 <= len(raw_events) <= MAX_EVENTS:
        raise AppError("ledger_batch_size", f"每次上传 1 到 {MAX_EVENTS} 条事件", 422)
    try:
        events = list(core.merge(raw_events).values())
    except core.LedgerError as exc:
        raise app_error(exc) from None
    cycles = {event["cycle_id"] for event in events}
    if any(event["sn"] != sn for event in events) or len(cycles) != 1:
        raise AppError("ledger_scope_mismatch", "一次只能上传同一 SN、同一测试轮次的事件", 422)
    if simulated(events) and not settings().accept_simulated:
        raise AppError("simulated_not_accepted", "正式环境拒绝模拟来源", 422)
    cycle_id = cycles.pop()
    lock(conn, "ledger:" + sn)
    sn_links.guard(conn, sn)
    for robot in sorted(
        {
            row["robot_id"]
            for event in events
            if isinstance((row := summary_row(event)).get("robot_id"), str) and row["robot_id"]
        }
    ):
        sn_links.unique_robot(conn, sn, robot)
    if any((e.get("summary") or {}).get("sn_source") for e in events):
        approved = sn_links.sources(conn, sn, cycle_id)
        for event in events:
            proof = (event.get("summary") or {}).get("sn_source")
            if proof is not None and (
                not isinstance(proof, dict) or proof.get("sn") not in approved
            ):
                raise AppError("ledger_identity_stale", "缺少同机 SN 更正确认", 409)
    if identity_digest is not None and identity_digest != core.identity_digest(identity(conn, sn)):
        raise AppError("ledger_identity_stale", "机器人身份已改变，请重新同步", 409)
    cycle = cycle_row(conn, cycle_id, for_update=True)
    if cycle is None:
        _, n = core.parse_cycle(cycle_id)
        if n != 1 or latest_cycle(conn, sn) is not None:
            raise AppError(
                "ledger_cycle_unknown", "该测试轮次未在平台开启，请联网后由管理员开启新轮次", 409
            )
        cycle = create_cycle(conn, sn, 1, "首次测试（随事件自动开启）", user)
    if cycle["state"] == "CLOSED":
        raise AppError("ledger_cycle_closed", "该测试轮次已关闭，新测试须开启新轮次", 409)
    known = set(
        query(
            conn,
            "SELECT event_id FROM mfg_ledger_events WHERE event_id=ANY(:ids)",
            ids=[e["event_id"] for e in events],
        ).scalars()
    )
    fresh = [e for e in events if e["event_id"] not in known]
    for event in fresh:
        query(
            conn,
            """INSERT INTO mfg_ledger_events(event_id,sn,cycle_id,row_key,kind,verdict,parents,hlc_wall,
            hlc_counter,hlc_origin,origin,operator,summary_sha256,summary,evidence,legacy_record_id,
            received_by,received_station,received_identity_digest)
            VALUES(:event_id,:sn,:cycle_id,:row_key,:kind,:verdict,:parents,:wall,:counter,:hlc_origin,
            :origin,:operator,:summary_sha256,:summary,:evidence,:legacy,:by,:station,:identity)""",
            identity=identity_digest,
            **{k: event[k] for k in ("event_id", "sn", "cycle_id", "row_key", "kind", "verdict")},
            parents=event["parents"],
            wall=event["hlc"][0],
            counter=event["hlc"][1],
            hlc_origin=event["hlc"][2],
            origin=event["origin"],
            operator=event["operator"],
            summary_sha256=event["summary_sha256"],
            summary=None
            if event["summary"] is None
            else core.canonical(event["summary"]).decode("utf-8"),
            evidence=event["evidence"],
            legacy=event["legacy_record_id"],
            by=user["id"],
            station=station,
        )
    # A full resend must match the immutable summary and event digests (core.merge above).
    recovered = 0
    for event in events:
        if event["event_id"] in known and event["summary"] is not None:
            recovered += query(
                conn,
                """INSERT INTO mfg_ledger_summary_recovery(event_id,summary,recovered_by)
              SELECT event_id,:summary,:actor FROM mfg_ledger_events WHERE event_id=:eid AND summary IS NULL
              AND summary_sha256=:sha ON CONFLICT DO NOTHING""",
                summary=core.canonical(event["summary"]).decode(),
                actor=user["id"],
                eid=event["event_id"],
                sha=event["summary_sha256"],
            ).rowcount
    stored = events_for(conn, cycle_id)
    if fresh or recovered:
        refresh_progress(conn, cycle, stored)
        audit(
            conn,
            "ledger.events",
            cycle_id,
            actor=user["id"],
            detail={"accepted": len(fresh), "station": station},
        )
    return {
        "cycle_id": cycle_id,
        "cycle_state": cycle["state"],
        "accepted": len(fresh),
        "duplicates": len(events) - len(fresh),
        "event_count": len(stored),
        "basis_digest": core.basis_digest(stored, cycle_id),
    }


def submissions(conn, cycle_id):
    items = many(
        conn,
        """SELECT s.id,s.revision,s.revises_id,s.revision_reason,s.basis_digest,s.event_count,s.overall,s.acknowledged_rows,
        s.executor_name,s.station_id,s.submitted_at,s.report_rows,r.id AS report_id,r.state AS report_state,
        s.id AS submission_id,s.cycle_id,s.tester_name,s.report_uploader,s.backup_fingerprint,
        u.release_state,s.archive_id,a.status AS archive_status,a.sha256 AS csv_sha256,a.trace_sha256,
        CASE WHEN s.backup_fingerprint IS NOT NULL THEN 'READY' END AS evidence_state,
        r.sha256 AS report_sha256 FROM mfg_ledger_submissions s
        JOIN mfg_ledger_reports r ON r.submission_id=s.id
        LEFT JOIN mfg_result_archives a ON a.id=s.archive_id
        LEFT JOIN mfg_units u ON u.sn=s.sn WHERE s.cycle_id=:c ORDER BY s.revision""",
        c=cycle_id,
    )

    from app.services import report_freeze
    from app.services.illustrated_inputs import supplement

    for item in items:
        item.update(report_freeze.public(supplement(item["report_rows"])))
    attach_notifications(conn, items)
    return items


def identity(conn, sn):
    return one(conn, "SELECT * FROM mfg_ledger_identity WHERE sn=:sn", sn=sn)


def read(conn, sn, cycle_id=None, after=None, *, summaries=True):
    """Everything a desktop needs to merge: cycle, events (optionally only those it lacks), projection."""
    valid_sn(sn)
    cycle = cycle_row(conn, cycle_id) if cycle_id else latest_cycle(conn, sn)
    if cycle_id and (cycle is None or cycle["sn"] != sn):
        raise AppError("not_found", "测试轮次不存在", 404)
    if cycle is None:
        return {
            "sn": sn,
            "cycle": {"cycle_id": core.cycle_id_for(sn, 1), "state": "NEW", "n": 1},
            "events": [],
            "event_count": 0,
            "basis_digest": core.basis_digest([], core.cycle_id_for(sn, 1)),
            "identity": identity(conn, sn),
            "submissions": [],
            "rows": [],
            "readiness": None,
        }
    events = events_for(conn, cycle["cycle_id"])
    after_ids = set(after or ())
    model = model_of(conn, cycle, events)
    catalog = core.catalog_for(PROJECT_ROWS, model)
    context = projection_context(conn, cycle, events)
    states = core.project(events, cycle["cycle_id"], **context)
    ready = core.readiness(catalog, states)
    lines, overall = core.report_lines(catalog, states)
    if model == "28轴":
        from app.services import dexhand_proof, hand_policy

        issues = dexhand_proof.stale_hands(hand_policy.current(conn, sn), states, events)
        if issues:
            for line in lines:
                if line["row_key"] == "SYS-013":
                    line.update(verdict="待复核", display="待复核")
                    ready["hard_blockers"].append(
                        dict(row_key="SYS-013", name=line["name"], reason="、".join(issues))
                    )
            overall = "部分功能待测试"
    children = core.effective_for_report(states)
    issue = core.board_issue(states)
    return {
        "sn": sn,
        "cycle": {k: cycle[k] for k in ("cycle_id", "state", "n", "opened_at", "opened_reason")},
        "model": model,
        # Older clients treat a non-empty reimage_instance as a mandatory Wi-Fi
        # retest. Expose installation history separately from the version policy.
        "reimage_instance": None,
        "installation_instance": reimage.current(conn, sn, identity(conn, sn)),
        "image_retest_contract": 1,
        "verified_reviews": context["reviewed"],
        "decision_review": ledger_decisions.offer(events, states, model, context["robot"]),
        "decided_heads": ledger_decisions.decided_heads(conn, cycle["cycle_id"], events, states),
        "selection_digest": core.selection_digest(states),
        "missing_summary_ids": [
            e["event_id"] for e in events if e["summary_sha256"] and e["summary"] is None
        ],
        "events": [
            e if summaries or e["row_key"] == deploy_revision.ROW else dict(e, summary=None)
            for e in events
            if e["event_id"] not in after_ids
        ],
        "event_count": len(events),
        "basis_digest": core.basis_digest(events, cycle["cycle_id"]),
        "identity": identity(conn, sn),
        "submissions": submissions(conn, cycle["cycle_id"]),
        "rows": [
            line
            | {
                "status": (states.get(line["row_key"]) or {}).get("status", "未测试"),
                "warning": issue
                if line["row_key"] == "SYS-001"
                else (states.get(line["row_key"]) or {}).get("warning", ""),
                **(
                    {
                        "children": [
                            {
                                "row_key": k,
                                "verdict": children.get(k, {}).get("verdict")
                                or children.get(k, {}).get("status", "未测试"),
                            }
                            for k in core.BOARD_ROWS
                        ]
                    }
                    if line["row_key"] == "SYS-001"
                    else {}
                ),
            }
            for line in lines
        ],
        "overall_if_submitted": overall,
        "readiness": ready,
    }


def lookup(conn, hw_fingerprint=None, robot_id=None):
    """Who was this hardware last? Used after a reimage wiped the robot's own archive."""
    if not hw_fingerprint and not robot_id:
        raise AppError("invalid_request", "需要硬件指纹或机器人编号", 422)
    column, value = ("hw_fingerprint", hw_fingerprint) if hw_fingerprint else ("robot_id", robot_id)
    rows = many(
        conn,
        f"""SELECT i.sn,i.robot_id,i.hw_fingerprint,i.os_instance_id,i.archive_id,i.updated_at,
        i.updated_station,p.cycle_id,p.last_event_at,p.last_station,p.event_count
        FROM mfg_ledger_identity i
        LEFT JOIN LATERAL (SELECT * FROM mfg_ledger_progress WHERE sn=i.sn ORDER BY updated_at DESC LIMIT 1) p ON true
        WHERE i.{column}=:value ORDER BY i.updated_at DESC LIMIT 10""",
        value=value,
    )
    return {"items": rows}


def bind_identity(conn, sn, body, user, station):
    """Compare-and-set the robot identity of an SN; every change keeps its history and reason."""
    valid_sn(sn)
    lock(conn, "ledger:" + sn)
    sn_links.guard(conn, sn)
    current = identity(conn, sn)
    wanted = {
        "robot_id": body["robot_id"],
        "hw_fingerprint": body.get("hw_fingerprint") or None,
        "os_instance_id": body.get("os_instance_id") or None,
        "archive_id": body.get("archive_id") or None,
    }
    reason = (body.get("reason") or "").strip()
    review = body.get("controller_check")
    if review or body.get("expected_identity_digest") or body.get("expected_cycle_id"):
        cycle = latest_cycle(conn, sn)
        if (
            not review
            or not current
            or body.get("expected_identity_digest") != core.identity_digest(current)
            or body.get("expected_cycle_id")
            != (cycle["cycle_id"] if cycle else core.cycle_id_for(sn, 1))
            or (cycle and cycle["state"] == "CLOSED")
            or current["robot_id"] != wanted["robot_id"]
            or not current["hw_fingerprint"]
            or not all(wanted.values())
            or current["hw_fingerprint"] == wanted["hw_fingerprint"]
        ):
            raise AppError("ledger_identity_stale", "身份或轮次变化，请重新核对铭牌和主控", 409)
        if len(reason) < 2:
            raise AppError("ledger_reason_required", "请填写主控核对依据", 422)
    if wanted["hw_fingerprint"]:
        lock(conn, "ledger-hw:" + wanted["hw_fingerprint"])
        other = one(
            conn,
            "SELECT sn FROM mfg_ledger_identity WHERE hw_fingerprint=:hw AND sn<>:sn LIMIT 1",
            hw=wanted["hw_fingerprint"],
            sn=sn,
        )
        if other and (review or not reason):
            raise AppError(
                "ledger_hw_bound_elsewhere",
                f"该主控硬件最后登记为 SN {other['sn']}，请按铭牌核对并填写原因",
                409,
            )
    sn_links.unique_robot(conn, sn, wanted["robot_id"])
    if current is None:
        change = "BIND"
    else:
        if body.get("expected_archive_id") != current["archive_id"]:
            raise AppError("ledger_identity_stale", "机器人身份已被其他上位机更新，请重新读取", 409)
        before = {k: current[k] for k in wanted}
        if before == wanted:
            return current
        if (
            current["hw_fingerprint"]
            and wanted["hw_fingerprint"]
            and current["hw_fingerprint"] != wanted["hw_fingerprint"]
        ):
            change = "BOARD_REPLACED"
        elif current["robot_id"] != wanted["robot_id"]:
            change = "ROBOT_ID_CHANGED"
        elif (
            current["os_instance_id"]
            and not wanted["os_instance_id"]
            or (current["hw_fingerprint"] and not wanted["hw_fingerprint"])
        ):
            raise AppError("ledger_identity_stale", "当前主控或系统身份缺失，请重新连接核对", 409)
        elif current["os_instance_id"] and wanted["os_instance_id"] != current["os_instance_id"]:
            if not reason and one(
                conn,
                """SELECT 1 FROM mfg_ledger_identity_history
                WHERE sn=:sn AND before->>'os_instance_id'=:os AND change='OS_REIMAGED' LIMIT 1""",
                sn=sn,
                os=wanted["os_instance_id"],
            ):
                raise AppError(
                    "ledger_identity_stale", "旧系统档案不能覆盖当前镜像，请重新连接核对", 409
                )
            change = "OS_REIMAGED"
        else:
            change = "ARCHIVE_RESET"
        if change in {"BOARD_REPLACED", "ROBOT_ID_CHANGED"} and len(reason) < 2:
            raise AppError("ledger_reason_required", "更换主控或机器人编号须填写原因", 422)
    reason = reason or {
        "BIND": "首次登记",
        "OS_REIMAGED": "机器人系统重装后重建档案",
        "ARCHIVE_RESET": "机器人档案缺失后重建",
    }.get(change, reason)
    query(
        conn,
        """INSERT INTO mfg_ledger_identity(sn,robot_id,hw_fingerprint,os_instance_id,archive_id,updated_by,updated_station,updated_at)
        VALUES(:sn,:robot_id,:hw_fingerprint,:os_instance_id,:archive_id,:by,:station,now())
        ON CONFLICT(sn) DO UPDATE SET robot_id=excluded.robot_id,hw_fingerprint=excluded.hw_fingerprint,
        os_instance_id=excluded.os_instance_id,archive_id=excluded.archive_id,updated_by=excluded.updated_by,
        updated_station=excluded.updated_station,updated_at=now()""",
        sn=sn,
        by=user["id"],
        station=station,
        **wanted,
    )
    query(
        conn,
        """INSERT INTO mfg_ledger_identity_history(sn,change,before,after,reason,actor,station)
        VALUES(:sn,:change,CAST(:before AS jsonb),CAST(:after AS jsonb),:reason,:actor,:station)""",
        sn=sn,
        change=change,
        before=None if current is None else json_value({k: current[k] for k in wanted}),
        after=json_value({**wanted, "controller_check": review} if review else wanted),
        reason=reason,
        actor=user["id"],
        station=station,
    )
    audit(conn, "ledger.identity", sn, actor=user["id"], detail={"change": change})
    return identity(conn, sn) | {"change": change}


def open_cycle(conn, sn, reason, user, model=None):
    """Start a retest cycle. Online only, so two offline desktops never open the same number twice."""
    valid_sn(sn)
    lock(conn, "ledger:" + sn)
    latest = latest_cycle(conn, sn)
    if latest is None:
        return create_cycle(conn, sn, 1, reason, user, model)
    if latest["state"] == "OPEN":
        raise AppError("ledger_cycle_open", "当前轮次尚未最终提交，不能开启新轮次", 409)
    if latest["state"] == "SUBMITTED":
        query(
            conn,
            "UPDATE mfg_ledger_cycles SET state='CLOSED',closed_at=now() WHERE cycle_id=:c",
            c=latest["cycle_id"],
        )
        refresh_progress(conn, latest)
    return create_cycle(conn, sn, latest["n"] + 1, reason, user, model)


def receipt(conn, submission_id):
    row = need(
        one(
            conn,
            """SELECT s.*,r.id AS report_id,r.state AS report_state FROM mfg_ledger_submissions s
            JOIN mfg_ledger_reports r ON r.submission_id=s.id WHERE s.id=:id""",
            id=submission_id,
        )
    )
    unified = row["backup_fingerprint"] is not None
    metadata = {}
    if unified:
        metadata = one(
            conn,
            """SELECT a.id AS archive_id,a.status AS archive_status,a.sha256 AS csv_sha256,
            a.trace_sha256,u.release_state FROM mfg_result_archives a
            LEFT JOIN mfg_units u ON u.sn=a.serial_number WHERE a.id=:a""",
            a=row["archive_id"],
        )
        metadata.update(
            tester_name=row["tester_name"],
            report_uploader=row["report_uploader"],
            backup_fingerprint=row["backup_fingerprint"],
            evidence_state="READY",
            notification=notification(conn, row["report_id"]),
        )
    from app.services import report_freeze
    from app.services.illustrated_inputs import supplement

    return {
        **report_freeze.public(supplement(row["report_rows"])),
        **metadata,
        "frozen_archive_id": str(row["archive_id"]) if row["archive_id"] else None,
        "report_reused": False,
        "submission_id": str(row["id"]),
        "cycle_id": row["cycle_id"],
        "revision": row["revision"],
        "basis_digest": row["basis_digest"],
        "overall": row["overall"],
        "report_id": str(row["report_id"]),
        "report_state": row["report_state"],
        "report_rows": [
            {
                k: line[k]
                for k in (
                    ("row_key", "name", "display", "original", "head", "applicable")
                    if unified
                    else ("row_key", "name", "display")
                )
            }
            for line in row["report_rows"]
        ],
        "acknowledged_rows": list(row["acknowledged_rows"]),
        "submitted_at": row["submitted_at"],
    }


def final_submit(conn, sn, cycle_id, body, user, station, version, *, origin=None, generated=None):
    """Freeze the effective results the client saw, then queue report rendering and Feishu."""
    return _submission(
        conn,
        sn,
        cycle_id,
        body,
        user,
        station,
        version,
        origin=origin,
        generated=generated,
        preview=False,
    )


def preflight(conn, sn, cycle_id, body, user, station, version):
    """No write scope, no idempotency row and no outbox. Never a commit capability."""
    if "backup_fingerprint" not in body:
        raise AppError("ledger_unified_required", "预检需要已同步的原件", 409)
    return _submission(
        conn, sn, cycle_id, body, user, station, version, origin=None, generated=None, preview=True
    )


def _submission(conn, sn, cycle_id, body, user, station, version, *, origin, generated, preview):
    valid_sn(sn)
    if not preview:
        lock(conn, "ledger:" + sn)
    cycle = cycle_row(conn, cycle_id, for_update=not preview)
    if cycle is None or cycle["sn"] != sn:
        raise AppError("not_found", "测试轮次不存在", 404)
    if cycle["state"] == "CLOSED":
        raise AppError("ledger_cycle_closed", "该测试轮次已关闭", 409)
    body = dict(body)
    expected_plan = body.pop("plan_digest", None)
    unified = "backup_fingerprint" in body
    if not unified:
        from app.services.results import guard_legacy_submission

        guard_legacy_submission(conn, sn, version)
        # The legacy final-report body cannot identify an original backup.
        # Keep its existing boundary without inferring a test from the OS tag.
        if reimage.current(conn, sn, identity(conn, sn)):
            raise AppError(
                "ledger_unified_required", "请用支持原件核对的上位机统一提交整机报告", 409
            )
    elif not preview and generated is None:
        raise ValueError("统一提交需要事务内归档")
    from app.services import frozen_wireless, report_freeze

    facts = None
    wireless = None
    if unified:
        given = body.get("wireless_records", [])
        try:
            wireless = frozen_wireless.checksum(given)
        except (TypeError, ValueError, RecursionError):
            raise AppError("wireless_digest", "无线记录格式异常", 422) from None
        if ("wireless_records" in body) != ("wireless_digest" in body) or body.get(
            "wireless_digest", wireless
        ) != wireless:
            raise AppError("wireless_digest", "无线记录与摘要不符", 422)
    same = one(
        conn,
        """SELECT * FROM mfg_ledger_submissions WHERE cycle_id=:c AND basis_digest=:b
        AND backup_fingerprint IS NOT DISTINCT FROM CAST(:fp AS text)
        AND revises_id IS NULL AND (COALESCE(wireless_digest,'')=COALESCE(:wireless,'')
        OR (wireless_digest IS NULL AND :legacy)) ORDER BY revision DESC LIMIT 1""",
        wireless=wireless,
        legacy="wireless_digest" not in body,
        fp=body.get("backup_fingerprint"),
        c=cycle_id,
        b=body["basis_digest"],
    )
    if same and not unified:
        return receipt(conn, same["id"]) | {
            "report_reused": True,
            "notice": "本轮提交依据未变化，沿用原冻结报告。补传的无线记录请查看最新整机报告。",
        }
    events = events_for(conn, cycle_id)
    if body["event_count"] != len(events):
        raise AppError(
            "ledger_basis_stale",
            f"平台有 {len(events)} 条记录，本机提交依据 {body['event_count']} 条，请先同步再提交",
            409,
        )
    model = model_of(conn, cycle, events)
    catalog = core.catalog_for(PROJECT_ROWS, model)
    if unified and body.get("identity_digest") != core.identity_digest(identity(conn, sn)):
        raise AppError("ledger_identity_stale", "机器人身份已改变，请重新同步", 409)
    if unified and (not model or body["catalog_digest"] != core.catalog_digest(model, catalog)):
        raise AppError("ledger_catalog_stale", "机型或项目目录已变化，请重新同步", 409)
    try:
        states, ready = core.check_final_submission(
            events,
            cycle_id,
            basis=body["basis_digest"],
            catalog=catalog,
            acknowledged=body["acknowledged_rows"],
            **projection_context(conn, cycle, events),
        )
    except core.LedgerError as exc:
        raise app_error(exc) from None
    if body.get("selection_digest") and body["selection_digest"] != core.selection_digest(states):
        raise AppError("ledger_basis_stale", "有效实测或复核证据已变化，请重新同步并确认", 409)
    from app.services import motor_receipts

    # Unified submissions check the same graph with verified original receipts
    # inside ledger_archive.prepare, before any archive or queue entry is created.
    if not unified:
        motor_receipts.check_retests(events, states)
    from app.services import hand_policy

    approved_hands = hand_policy.enforce(
        conn, sn, model, body, states, events, cycle_id, preview=preview
    )
    linked = None
    pins = None
    if unified:
        from app.services import ledger_archive

        ledger_archive.check_identity(conn, sn, body["identity_digest"])
        if same:
            if (
                any(
                    same[k] != body[k]
                    for k in (
                        "tester_name",
                        "report_uploader",
                        "identity_digest",
                        "catalog_digest",
                        "ack_note",
                    )
                )
                or str(same["executor_id"]) != str(user["id"])
                or same["station_id"] != station
            ):
                raise AppError(
                    "ledger_submission_conflict", "同一依据已经由其他信息提交，请核对历史报告", 409
                )
            if preview:
                return dict(
                    state="SUBMITTED",
                    cycle_id=cycle_id,
                    report_id=receipt(conn, same["id"])["report_id"],
                )
            return receipt(conn, same["id"]) | {"report_reused": True}
        plan = ledger_archive.prepare(
            conn, cycle, body, model, states, events, station, preview=preview
        )
        stamp = plan.fingerprint(user["id"], cycle_id)
        if expected_plan is not None and expected_plan != stamp:
            raise AppError("ledger_basis_stale", "预检后证据或提交内容已变，请重新核对", 409)
        if preview:
            return dict(
                state="READY",
                cycle_id=cycle_id,
                plan_digest=stamp,
                basis_digest=body["basis_digest"],
                backup_fingerprint=body["backup_fingerprint"],
                event_count=len(events),
                model=model,
                selection_digest=core.selection_digest(states),
                snapshots=len(plan.pins),
                board_versions=plan.facts["board_versions"],
                motor_checks={k: v["complete"] for k, v in plan.facts["motor_checks"].items()},
                wireless={k: v.get("verdict") for k, v in plan.facts["wireless_links"].items()},
                overall=core.report_lines(catalog, states)[1],
            )
        linked, pins, facts = ledger_archive.commit(
            conn, sn, body, plan, user, version, origin, generated
        )
    elif body.get("archive_id"):
        linked = one(
            conn,
            "SELECT id,serial_number,robot_id,model,source_kind FROM mfg_result_archives WHERE id=:id",
            id=body["archive_id"],
        )
        if not linked or linked["serial_number"] != sn:
            raise AppError("ledger_archive_mismatch", "关联的结果归档不属于该 SN", 422)
    if not unified and model:
        from app.services.ledger_backup import inventory
        from app.services.report_details import rows_at_submission

        visible, chosen = rows_at_submission(events, cycle_id, core.effective_for_report(states))
        active = {
            k: r
            for k, r in chosen.items()
            if k in ("SYS-003", "SYS-004") and visible[k].get("verdict") == "通过"
        }
        if active:
            robots = {r.get("robot_id") for r in chosen.values() if r.get("robot_id")}
            if len(robots) > 1:
                raise AppError("ledger_identity_stale", "旧台账机器人归属冲突", 409)
            robot = next(iter(robots), None)
            snaps = [
                snap for snap in inventory(conn, cycle_id) if snap["manifest"]["robot_id"] == robot
            ]
            partial = {k: visible[k] for k in active}
            cutoff = one(conn, "SELECT clock_timestamp() AS t")["t"]
            if robot and snaps:
                facts = report_freeze.collect(
                    conn,
                    cycle,
                    model,
                    robot,
                    events,
                    visible,
                    chosen,
                    snaps,
                    body,
                    cutoff,
                    simulated=simulated(events),
                )
                motor_receipts.enforce(facts["motor_checks"], visible)
                pins = [s["fingerprint"] for s in snaps]
            else:
                try:
                    _, checks, _ = motor_receipts.inspect_motors(
                        sn, cycle_id, model, robot, events, partial, active, [], cutoff
                    )
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise AppError("ledger_motor_invalid", "旧台账电机实测校验失败", 409) from None
                motor_receipts.enforce(checks, partial)
    lines, overall = core.report_lines(catalog, states)
    deploy_revision.freeze(lines, states, events)
    if model == "28轴":
        from app.services import dexhand_proof
        from app.services.report_details import rows_at_submission

        _, selected = rows_at_submission(events, cycle_id, core.effective_for_report(states))
        for line in lines:
            if line["row_key"] == "SYS-013":
                labels = []
                for side, label in (("left", "左"), ("right", "右")):
                    row = selected.get("SYS-013/" + side, {})
                    match = dexhand_proof.PATTERN.search(row.get("actual_result", ""))
                    if match:
                        labels.append(f"{label} V{match[2]}.{match[3]} · {row['verdict']}")
                if labels:
                    line["hand_versions"] = " / ".join(labels)
                if approved_hands.get("digest"):
                    line["hand_policy_digest"] = approved_hands["digest"]
    from app.services.illustrated_inputs import freeze

    freeze(
        conn,
        lines,
        events,
        cycle_id,
        model,
        linked,
        simulated(events),
        measurements=report_freeze.public(facts) if facts else None,
    )
    revision = one(
        conn,
        "SELECT coalesce(max(revision),0)+1 AS n FROM mfg_ledger_submissions WHERE cycle_id=:c",
        c=cycle_id,
    )["n"]
    submission_id, report_id = uuid4(), uuid4()
    effective = {
        key: {
            k: state.get(k)
            for k in ("status", "verdict", "head", "frontier", "warning", "board_batch")
        }
        for key, state in core.effective_for_report(states).items()
    }
    query(
        conn,
        """INSERT INTO mfg_ledger_submissions(id,cycle_id,sn,revision,basis_digest,event_count,effective_rows,
        report_rows,overall,acknowledged_rows,ack_note,model,executor_id,executor_name,station_id,archive_id,client_version,
        tester_name,report_uploader,backup_fingerprint,catalog_digest,identity_digest,wireless_digest)
        VALUES(:id,:c,:sn,:rev,:basis,:n,CAST(:effective AS jsonb),CAST(:lines AS jsonb),:overall,:ack,:note,
        :model,:executor,:name,:station,:archive,:version,:tester_name,:report_uploader,
        :backup_fingerprint,:catalog_digest,:identity_digest,:wireless_digest)""",
        wireless_digest=wireless,
        **{
            k: body.get(k)
            for k in (
                "tester_name",
                "report_uploader",
                "backup_fingerprint",
                "catalog_digest",
                "identity_digest",
            )
        },
        id=submission_id,
        c=cycle_id,
        sn=sn,
        rev=revision,
        basis=body["basis_digest"],
        n=len(events),
        effective=json_value(effective),
        lines=json_value(lines),
        overall=overall,
        ack=sorted(body["acknowledged_rows"]),
        note=body.get("ack_note") or "",
        model=model,
        executor=user["id"],
        name=user.get("name") or "",
        station=station,
        archive=linked["id"] if linked else None,
        version=version,
    )
    if facts:
        report_freeze.persist(conn, submission_id, facts, generated)
    query(
        conn,
        "INSERT INTO mfg_ledger_reports(id,submission_id) VALUES(:id,:s)",
        id=report_id,
        s=submission_id,
    )
    query(
        conn,
        """INSERT INTO mfg_ledger_report_backups(report_id,cycle_id,fingerprint)
        SELECT :r,cycle_id,fingerprint FROM mfg_ledger_backups WHERE cycle_id=:c AND
            (CAST(:pins AS text[]) IS NULL OR fingerprint=ANY(CAST(:pins AS text[])))""",
        r=report_id,
        c=cycle_id,
        pins=pins,
    )
    if cycle["state"] != "SUBMITTED":
        query(conn, "UPDATE mfg_ledger_cycles SET state='SUBMITTED' WHERE cycle_id=:c", c=cycle_id)
    enqueue(
        conn,
        "ledger.report.render",
        f"ledger-render:{report_id}",
        {"report_id": report_id, "sn": sn},
    )
    refresh_progress(conn, cycle | {"state": "SUBMITTED"}, events)
    audit(
        conn,
        "ledger.unified_submit" if unified else "ledger.final_submit",
        cycle_id,
        actor=user["id"],
        detail={
            "submission_id": str(submission_id),
            "report_id": str(report_id),
            "archive_id": str(linked["id"]) if linked else None,
            "backup_fingerprint": body.get("backup_fingerprint"),
            "basis_digest": body["basis_digest"],
            "revision": revision,
            "overall": overall,
            "acknowledged_rows": sorted(body["acknowledged_rows"]),
            "pending": ready["pending"],
            "station": station,
        },
    )
    return receipt(conn, submission_id)


def report_context(conn, report_id):
    row = need(
        one(
            conn,
            """SELECT r.*,s.revises_id,s.revision_reason,s.preview_digest,s.cycle_id,s.sn,s.revision,s.basis_digest,s.event_count,s.report_rows,s.overall,
            s.model,s.executor_name,s.station_id,s.submitted_at,s.archive_id,s.client_version,c.n AS cycle_n,
            coalesce(s.tester_name,src.tester_name) AS tester_name,coalesce(s.report_uploader,src.report_uploader) AS report_uploader,
            s.backup_fingerprint,s.catalog_digest,s.identity_digest,s.effective_rows,
            a.sha256 AS csv_sha256,a.trace_sha256,a.storage_path AS csv_path,a.trace_path,
            a.status AS archive_status,u.feishu_user_id AS executor_feishu_id FROM mfg_ledger_reports r
            JOIN mfg_ledger_submissions s ON s.id=r.submission_id
            JOIN mfg_ledger_cycles c ON c.cycle_id=s.cycle_id
            LEFT JOIN mfg_ledger_submissions src ON src.id=s.revises_id
            LEFT JOIN mfg_users u ON u.id=s.executor_id
            LEFT JOIN mfg_result_archives a ON a.id=s.archive_id WHERE r.id=:id""",
            id=report_id,
        )
    )
    from app.services.illustrated_inputs import supplement

    meta = supplement(row["report_rows"])
    if "wireless_links" in meta:
        from app.services import report_freeze

        row["measurements"] = report_freeze.read(conn, row["submission_id"])
        if report_freeze.public(row["measurements"]) != report_freeze.public(meta):
            raise AppError("report_facts_invalid", "报告冻结结果不符", 409)
    if "simulated" in meta:
        row["simulated"] = meta["simulated"]
    else:
        row["simulated"] = simulated(report_events(conn, row))
    return row


def report_events(conn, context):
    """Old submissions have a cutoff and digest. New ones also pin each event ID."""
    from app.services.illustrated_inputs import supplement
    from app.services.report_trace import verified_events

    cid = context["cycle_id"]
    events = events_for(conn, cid)
    if (
        "event_ids" not in supplement(context["report_rows"])
        and len(events) != context["event_count"]
    ):
        records = many(
            conn,
            f"""SELECT {EVENT_COLUMNS} FROM mfg_ledger_events
                WHERE cycle_id=:cid AND received_at<=:at ORDER BY hlc_wall,hlc_counter,hlc_origin,event_id""",
            cid=cid,
            at=context["submitted_at"],
        )
        events = [wire(row) for row in records]
    return verified_events(context, events)


def prepare_illustrated(conn, context):
    from app.services.illustrated_inputs import pinned
    from app.services.ledger_backup import inventory

    frozen = inventory(conn, context["cycle_id"], context["id"])
    events = report_events(conn, context)
    if context.get("backup_fingerprint"):
        if not any(s["fingerprint"] == context["backup_fingerprint"] for s in frozen):
            raise AppError("ledger_backup_stale", "报告缺少已核实的原件清单", 409)
        # Capture the submission-time review status. Live status is queried separately.
        context["archive_status"] = "PENDING"
    context["corrected_sources"] = sn_links.sources(conn, context["sn"], context["cycle_id"])
    result = pinned(context, frozen, events)
    if context.get("measurements"):
        from app.services.motor_receipts import enforce

        enforce(context["measurements"]["motor_checks"], context["effective_rows"])
    elif context.get("state") == "PENDING" and context.get("model"):
        # A queued pre-upgrade report must not bypass the new complete-pass check.
        from app.services.motor_receipts import enforce, inspect_motors
        from app.services.report_details import rows_at_submission

        states, rows = rows_at_submission(events, context["cycle_id"], context["effective_rows"])
        robot = next((r["robot_id"] for r in rows.values() if r.get("robot_id")), None)
        _, checks, _ = inspect_motors(
            context["sn"],
            context["cycle_id"],
            context["model"],
            robot,
            events,
            states,
            rows,
            [],
            context["submitted_at"],
        )
        enforce(checks, states)
    return result


def render_report(conn, report_id):
    """Worker step: write the PDF once, then queue the Feishu cards (deduplicated per report)."""
    from app.services.ledger_report_pdf import render

    report = one(conn, "SELECT * FROM mfg_ledger_reports WHERE id=:id FOR UPDATE", id=report_id)
    if report is None or report["state"] != "PENDING":
        return
    context = report_context(conn, report_id)
    prepare_illustrated(conn, context)
    data = render(context)
    if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
        raise AppError("ledger_pdf_invalid", "报告生成无效，请重试", 409)
    relative = f"ledger-reports/{context['sn']}/{context['cycle_n']}/r{context['revision']}-{report_id}-{digest(data)[:16]}.pdf"
    publish(relative, data)
    query(
        conn,
        """UPDATE mfg_ledger_reports SET state='RENDERED',storage_path=:path,size_bytes=:size,sha256=:sha,
        rendered_at=now(),error=NULL WHERE id=:id""",
        path=relative,
        size=len(data),
        sha=digest(data),
        id=report_id,
    )
    if context["revises_id"]:
        return
    enqueue(conn, "card.ledger_report", f"ledger-report:{report_id}", report_card(context))
    pending = [
        line
        for line in context["report_rows"]
        if line["display"] in (*core.OPEN_DISPLAYS, core.LEGACY_PENDING)
    ]
    if pending:
        enqueue(
            conn,
            "card.ledger_retest",
            f"ledger-retest:{report_id}",
            {
                "sn": context["sn"],
                "executor": context["executor_name"],
                # @mention the executor who chose to submit with items pending (Feishu login only;
                # an executor without a Feishu ID still sees the group card without a mention).
                "submitter_id": context["executor_feishu_id"],
                "revision": f"r{context['revision']}",
                # Internal reminder for the executor: original verdicts, never shown in the report.
                "items": "；".join(
                    f"{x['row_key']} {x['name']}（原结论：{x['original']}）" for x in pending
                ),
                "source_kind": "simulated" if context["simulated"] else "real",
            },
        )


def report_card(context):
    rows = context["report_rows"]
    from app.services.illustrated_inputs import wireless_view

    radio = wireless_view(rows)
    labels = ("通过", "通过（不适用）", *core.OPEN_DISPLAYS, core.LEGACY_PENDING)
    tally = {label: sum(x["display"] == label for x in rows) for label in labels}
    return {
        "sn": context["sn"],
        "report_id": str(context["id"]),
        "model": context["model"] or "未登记",
        "overall": context["overall"],
        "revision": f"r{context['revision']}"
        + ("（更新版，替代此前版本）" if context["revision"] > 1 else ""),
        "counts": "，".join(f"{label} {n} 项" for label, n in tally.items() if n),
        "hands": next((x["hand_versions"] for x in rows if x.get("hand_versions")), None),
        "wireless": "，".join(f"{k} {v['status']}" for k, v in radio.items()) or None,
        "pending_items": "、".join(
            f"{x['row_key']} {x['name']}（{x['display']}）"
            for x in rows
            if x["display"] in (*core.OPEN_DISPLAYS, core.LEGACY_PENDING)
        )
        or None,
        "executor": context.get("report_uploader") or context["executor_name"],
        "station": context["station_id"],
        "approval": APPROVAL_NOTE,
        "source_kind": "simulated" if context["simulated"] else "real",
    }


def software_copy(conn, ctx):
    """Read only the immutable event set and verified files of the chosen report."""
    from app.services.ledger_report_pdf import render

    if (
        ctx["state"] != "RENDERED"
        or not ctx.get("backup_fingerprint")
        or ctx.get("revises_id")
        or ctx.get("simulated")
    ):
        raise AppError("report_scope", "仅支持已生成且已核验原件的实机原报告", 409)
    ctx.update(derived=True, software_edition=True, archive_status=None)
    prepare_illustrated(conn, ctx)
    if ctx.get("simulated") or not ctx.get("software"):
        raise AppError("report_scope", "本次报告无可核验的 RP005 软件明细", 409)
    return render(ctx)


def report_file(conn, sn, report_id, user, *, illustrated=False, software=False):
    row = need(
        one(
            conn,
            """SELECT r.*,s.sn,s.revision FROM mfg_ledger_reports r JOIN mfg_ledger_submissions s ON s.id=r.submission_id
            WHERE r.id=:id""",
            id=report_id,
        )
    )
    if row["sn"] != sn:
        raise AppError("not_found", "记录不存在", 404)
    if row["state"] == "FAILED":
        raise AppError("ledger_report_failed", "报告生成失败，请联系质检人员重试", 409)
    if row["state"] != "RENDERED":
        raise AppError("ledger_report_pending", "报告尚在生成，请稍后再试", 409)
    try:
        with verified_file(row["storage_path"], row["size_bytes"], row["sha256"]) as f:
            data = f.read()
    except (OSError, ValueError) as exc:
        raise AppError("ledger_report_integrity", "报告文件缺失或校验不符", 409) from exc
    if software:
        data = software_copy(conn, report_context(conn, report_id))
        audit(
            conn,
            "ledger.software_download",
            str(report_id),
            actor=user["id"],
            detail={"original_sha256": row["sha256"], "sha256": digest(data)},
        )
        return data, f"RP1-{sn}-r{row['revision']}-software.pdf"
    if illustrated:
        from app.services.illustrated_inputs import LAYOUT, supplement
        from app.services.ledger_report_pdf import render

        ctx = report_context(conn, report_id)
        if (
            not ctx.get("backup_fingerprint")
            and supplement(ctx["report_rows"]).get("layout") != LAYOUT
        ):
            # A reviewable derivative. Never replace a previously issued PDF,
            # read the latest archive, re-run a decision, or enqueue notifications.
            ctx["derived"] = True
            ctx["archive_status"] = None
            ctx = prepare_illustrated(conn, ctx)
            data = render(ctx)
            audit(
                conn,
                "ledger.illustrated_download",
                str(report_id),
                actor=user["id"],
                detail={
                    "layout": LAYOUT,
                    "original_sha256": row["sha256"],
                    "sha256": digest(data),
                },
            )
            return data, f"RP1-{sn}-r{row['revision']}-illustrated.pdf"
    audit(conn, "ledger.report_download", str(report_id), actor=user["id"])
    return data, f"RP1-{sn}-r{row['revision']}.pdf"


def attach_notifications(conn, rows):
    """Read all latest report deliveries in a single snapshot for the screen and history."""
    ids = [str(row["report_id"]) for row in rows if row.get("report_id")]
    if not ids:
        return
    results = {}
    for report in many(
        conn,
        """
        SELECT r.id,r.state,c.id AS card,c.attempts,c.last_error,c.failed_at,c.done_at,
               count(d.id) AS recipients, count(d.sent_at) AS sent, max(d.sent_at) AS sent_at,
               max(coalesce(d.error,CASE WHEN job.failed_at IS NOT NULL THEN
                   coalesce(job.last_error,'delivery_failed') END)) AS delivery_error
        FROM mfg_ledger_reports r
        LEFT JOIN LATERAL (SELECT id,attempts,last_error,done_at,failed_at FROM mfg_outbox
            WHERE kind='card.ledger_report' AND payload->>'report_id'=r.id::text
            AND payload->>'edition' IS NULL
            ORDER BY id DESC LIMIT 1) c ON true
        LEFT JOIN mfg_message_deliveries d ON d.source_event=c.id
        LEFT JOIN mfg_outbox job ON job.dedupe_key='message:'||d.id::text
        WHERE r.id=ANY(CAST(:ids AS uuid[]))
        GROUP BY r.id,r.state,c.id,c.attempts,c.last_error,c.failed_at,c.done_at""",
        ids=ids,
    ):
        info = {"attempts": report["attempts"] or 0}
        if report["state"] != "RENDERED":
            info["state"] = "REPORT_FAILED" if report["state"] == "FAILED" else "WAITING_REPORT"
        elif report["failed_at"]:
            info.update(state="FAILED", error=report["last_error"])
        elif not report["done_at"]:
            info["state"] = "QUEUED"
            if report["card"]:
                info["error"] = report["last_error"]
        elif not report["recipients"]:
            info["state"] = "UNCONFIGURED"
        else:
            error = report["delivery_error"]
            state = (
                "FAILED"
                if error
                else "SENT"
                if report["sent"] == report["recipients"]
                else "SENDING"
            )
            info.update(state=state, error=error, sent_at=report["sent_at"])
        results[str(report["id"])] = info
    for row in rows:
        if row.get("report_id"):
            row["notification"] = (
                {"state": "SUPPRESSED"}
                if row.get("revises_id")
                else results.get(str(row["report_id"]))
            )


def notification(conn, report_id):
    item = {"report_id": report_id}
    attach_notifications(conn, [item])
    return item.get("notification")


def retry_render(conn, report_id, reason, user):
    row = need(
        one(
            conn,
            """SELECT r.state,s.sn FROM mfg_ledger_reports r
        JOIN mfg_ledger_submissions s ON s.id=r.submission_id WHERE r.id=:id FOR UPDATE OF r""",
            id=report_id,
        )
    )
    if row["state"] != "FAILED":
        raise AppError("ledger_report_not_failed", "仅允许重试生成失败的报告", 409)
    query(
        conn, "UPDATE mfg_ledger_reports SET state='PENDING',error=NULL WHERE id=:id", id=report_id
    )
    enqueue(
        conn,
        "ledger.report.render",
        f"ledger-render:{report_id}:retry:{uuid4()}",
        {"report_id": report_id, "sn": row["sn"]},
    )
    audit(conn, "ledger.render_retry", str(report_id), actor=user["id"], detail={"reason": reason})
    return {"report_id": str(report_id), "report_state": "PENDING"}


def resend(conn, report_id, reason, user):
    """A new card with a new Feishu uuid. Only for reports whose earlier message is not confirmed."""
    query(conn, "SELECT id FROM mfg_ledger_reports WHERE id=:id FOR UPDATE", id=report_id)
    context = report_context(conn, report_id)
    if context["state"] != "RENDERED":
        raise AppError("ledger_report_pending", "报告尚未生成", 409)
    if context["revises_id"]:
        raise AppError("revision_suppressed", "历史修订不推送飞书", 409)
    state = notification(conn, report_id)
    if state["state"] == "SENT":
        raise AppError("ledger_already_sent", "该报告的飞书消息已发送成功", 409)
    if state["state"] in {"QUEUED", "SENDING"}:
        raise AppError("ledger_send_in_progress", "飞书消息仍在发送，请稍后查看结果", 409)
    key = f"ledger-report:{report_id}:resend:{uuid4()}"
    enqueue(conn, "card.ledger_report", key, report_card(context))
    audit(conn, "ledger.report_resend", str(report_id), actor=user["id"], detail={"reason": reason})
    return {"report_id": str(report_id), "queued": True}


def progress(conn, limit=100, sn=None):
    """Site screen rows: open cycles and anything changed in the last 7 days."""
    rows = many(
        conn,
        """SELECT p.*,c.state AS cycle_state,c.n,s.report_rows,s.revision,s.overall,s.submitted_at,s.executor_name,s.tester_name,s.report_uploader,
        s.archive_id,a.status AS archive_status,u.release_state,
        CASE WHEN s.backup_fingerprint IS NOT NULL THEN 'READY' END AS evidence_state,
        r.id AS report_id,r.state AS report_state
        FROM mfg_ledger_progress p JOIN mfg_ledger_cycles c ON c.cycle_id=p.cycle_id
        LEFT JOIN LATERAL (SELECT * FROM mfg_ledger_submissions WHERE cycle_id=p.cycle_id AND revises_id IS NULL
          ORDER BY revision DESC LIMIT 1) s ON true
        LEFT JOIN mfg_ledger_reports r ON r.submission_id=s.id
        LEFT JOIN mfg_result_archives a ON a.id=s.archive_id
        LEFT JOIN mfg_units u ON u.sn=p.sn
        WHERE (CAST(:sn AS text) IS NULL OR p.sn=:sn)
          AND (c.state<>'CLOSED' OR p.updated_at>now()-interval '7 days')
        ORDER BY p.updated_at DESC LIMIT :limit""",
        sn=sn,
        limit=limit,
    )
    # Internal cache epoch 2. Re-read one cycle at a time, including complete motor summaries.
    # This GET never materializes a projection or changes a signed report.
    for row in rows:
        if row["review_contract"] != 2:
            events = events_for(conn, row["cycle_id"])
            values, row["rows"] = project_progress(
                row, row["model"], events, **projection_context(conn, row, events)
            )
            row.update(values)
        row["review_contract"] = 1
        if row["revision"] is None:
            row["submission_state"] = "NOT_SUBMITTED"
        elif row["submitted_basis"] != row["basis_digest"]:
            row["submission_state"] = "NEW_RECORDS_AFTER_SUBMISSION"
        else:
            row["submission_state"] = "SUBMITTED"
        from app.services import report_freeze
        from app.services.illustrated_inputs import supplement

        row.update(report_freeze.public(supplement(row.pop("report_rows", None) or [])))
        row["notification"] = None
        row["formal_statistics_eligible"] = False
    attach_notifications(conn, rows)
    return {"items": rows, "as_of": datetime.now(UTC)}
