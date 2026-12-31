"""The archive, API and renderer share one immutable measurement projection."""

import json

from app.core.errors import AppError
from app.services import board_versions, first_cycle_wireless, frozen_wireless, motor_receipts
from app.services import ledger_backup as backup
from app.services.business_db import digest, many, one, query
from app.services.report_trace import manifest_checked

PUBLIC = ("wireless", "wireless_links", "wireless_digest", "motor_checks", "board_versions")


def public(facts):
    return {k: facts[k] for k in PUBLIC if k in facts}


def persist(conn, submission_id, facts, generated=None):
    from app.services.archive_files import publish_generated

    raw = json.dumps(facts, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    path = f"ledger-reports/measurements/{submission_id}.json"
    query(
        conn,
        """INSERT INTO mfg_ledger_report_facts(submission_id,storage_path,size_bytes,sha256)
                  VALUES (:s,:p,:size,:sha)""",
        s=submission_id,
        p=path,
        size=len(raw),
        sha=digest(raw),
    )
    if generated is None:
        publish_generated({path: raw})
    else:
        generated[path] = raw


def read(conn, submission_id):
    from app.services.archive_files import verified_file

    entry = one(
        conn,
        "SELECT storage_path,size_bytes,sha256 FROM mfg_ledger_report_facts WHERE submission_id=:s",
        s=submission_id,
    )
    try:
        if not entry:
            raise ValueError
        with verified_file(entry["storage_path"], entry["size_bytes"], entry["sha256"]) as stream:
            return json.load(stream)
    except (ValueError, OSError):
        raise AppError("report_facts_invalid", "冻结实测数据缺失或摘要不符", 409) from None


def previous(conn, cid, robot, cutoff, sn, model):
    for r in many(
        conn,
        """SELECT s.id FROM mfg_ledger_submissions s
           JOIN mfg_ledger_report_facts f ON f.submission_id=s.id
           WHERE s.cycle_id=:c AND s.submitted_at<=:t AND s.revises_id IS NULL
           ORDER BY s.revision""",
        c=cid,
        t=cutoff,
    ):
        facts = read(conn, r["id"])
        if facts["wireless_robot"] == robot:
            for item in facts["wireless_history"]:
                yield item["record"]

    # Pre-unified companion archives have no cycle in the wireless record.
    # Only the explicit same-cycle submission and a verified READY bundle bind them.
    from app.services import inspection

    for r in many(
        conn,
        """SELECT DISTINCT s.archive_id FROM mfg_ledger_submissions s
        JOIN mfg_result_archives a ON a.id=s.archive_id
        JOIN mfg_evidence e ON e.archive_id=a.id AND e.state='READY'
        WHERE s.cycle_id=:c AND s.submitted_at<=:t AND s.backup_fingerprint IS NULL
        AND a.serial_number=:sn AND a.model=:model AND a.robot_id=:robot AND a.source_kind='real'
        AND a.submitted_at<=:t AND e.completed_at<=:t
        AND NOT EXISTS(SELECT 1 FROM mfg_evidence n WHERE n.archive_id=a.id AND n.state='READY' AND n.completed_at>:t)
        """,
        c=cid,
        t=cutoff,
        sn=sn,
        model=model,
        robot=robot,
    ):
        for item in inspection.snapshots(conn, sn, uid=r["archive_id"]):
            if item["state"] != "就绪" or item["applicability"] != "适用":
                continue
            yield from first_cycle_wireless.rows(item, sn, robot)


def collect(
    conn,
    cycle,
    model,
    robot,
    events,
    states,
    rows,
    snaps,
    body,
    cutoff,
    *,
    simulated=False,
    verified=None,
):
    sn, cid = cycle["sn"], cycle["cycle_id"]
    docs = []
    documents = []
    review_sources = []
    error = ("ledger_backup_invalid", "备份原件与台账不一致，请核对来源并同步")
    try:
        for snap in snaps:
            m = manifest_checked({"cycle_id": cid}, snap)
            if (
                (m["robot_id"], m["model"], m["source_kind"])
                != (robot, model, "simulated" if simulated else "ros2")
                or snap["recorded_at"] > cutoff
                or m["cycle_id"] != cid
            ):
                raise ValueError("备份范围不一致")
            for f in m["files"]:
                if f["kind"] != "facts":
                    continue
                # A digest alone is insufficient. Only reuse the very same checked manifest.
                cached = verified.get((snap["fingerprint"], f["sha256"])) if verified else None
                if cached is not None:
                    doc, tables = cached
                    # Only the confirmed snapshot may attest a review. Do not stitch
                    # together a source, edit and cache from different stations.
                    if not doc.get("sn_history") and snap["fingerprint"] == body.get(
                        "backup_fingerprint"
                    ):
                        review_sources.append((tables, snap))
                else:
                    doc = json.loads(backup.content(cid, f))
                    if doc["sn"] != sn or doc["cycle_id"] != cid:
                        raise ValueError("原件范围不一致")
                    tables = backup.verified_tables(conn, doc, m, sn, cid)
                documents.append(doc)
                docs.append((tables, m))
        if model == "28轴" and not simulated and states.get("SYS-013", {}).get("verdict") == "通过":
            from app.services import hand_charts

            error = ("hand_retest", "SYS-013 灵巧手原件与本次记录不一致，请核对左右手")
            hand_charts.verify_submission(rows, sn, cid, robot, [t for t, _ in docs], body)
        error = ("wireless_digest", "SYS-014/015 无线记录校验失败，请核对同次原件")
        facts = frozen_wireless.resolve(
            sn,
            robot,
            cycle,
            states.get("SYS-001", {}).get("board_batch"),
            [t for t, _ in docs],
            body,
            cutoff,
            simulated=simulated,
            archived=previous(conn, cid, robot, cutoff, sn, model),
        )
        if "backup_fingerprint" in body and not simulated:
            from app.services import motion_history_review, reimage

            facts = first_cycle_wireless.recover(
                conn,
                cycle,
                model,
                robot,
                states.get("SYS-001", {}).get("board_batch"),
                [t for t, _ in docs],
                body,
                cutoff,
                facts,
            )

            error = ("ledger_reimage_required", "请核对镜像升级后的 SYS-001/004 原件")
            change = reimage.enforce(cycle, robot, states, events, documents, cutoff)
            if change:
                facts["image_upgrade"] = change
            if len(review_sources) == 1:
                tables, pinned = review_sources[0]
                reviews = motion_history_review.verified(
                    events,
                    states,
                    tables,
                    sn,
                    cid,
                    robot,
                    model,
                    pinned["recorded_at"],
                    pinned.get("station"),
                )
                if reviews:
                    facts["motion_reviews"] = reviews
        error = ("ledger_motor_incomplete", "SYS-003/004 电机回执不匹配，请核对同次只读检查原件")
        texts, checks, originals = motor_receipts.inspect_motors(
            sn, cid, model, robot, events, states, rows, docs, cutoff
        )
        if "backup_fingerprint" in body:
            facts["board_versions"] = board_versions.observations(rows)
        return dict(facts, motor_texts=texts, motor_checks=checks, motor_originals=originals)
    except (
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        IndexError,
        OverflowError,
        RecursionError,
    ):
        raise AppError(*error, 409) from None


def projected(rows, facts):
    result = {k: dict(v) for k, v in rows.items()}
    for code, value in facts["motor_texts"].items():
        if code in result:
            result[code]["actual_result"] = value
    for code, proof in facts.get("motion_reviews", {}).items():
        if code in result:
            result[code]["actual_result"] = proof["reviewed_result"]
    if "SYS-001" in result:
        root = result["SYS-001"]
        lines = [root.get("notes", "")]
        for code, link in facts["wireless_links"].items():
            lines.append(
                code
                + " "
                + (
                    link.get("reason")
                    or " ".join(link[k] for k in ("verdict", "saved", "origin", "measurement_id"))
                )
            )
        root["notes"] = "\n".join(filter(None, lines))
    return result
