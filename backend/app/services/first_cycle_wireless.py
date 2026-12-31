"""Recover an unambiguous pre-unified companion for a first formal submission only."""

import json
import tarfile

from app.services import frozen_wireless, inspection, wireless_protocol
from app.services.archive_files import path_for
from app.services.business_db import digest, many


def _candidate(conn, cycle, robot, model, cutoff):
    # Do not search by SN alone. A pre-unified result must be active, unique,
    # fully evidenced, inside this cycle and never attached to a submission.
    rows = many(
        conn,
        """SELECT a.id,a.submitted_at,a.trace_sha256,e.id AS evidence_id,e.manifest,e.storage_path
        FROM mfg_result_archives a
        JOIN mfg_evidence e ON e.archive_id=a.id AND e.state='READY'
        WHERE a.serial_number=:sn AND a.source_kind='real' AND a.robot_id=:robot AND a.model=:model
        AND a.status IN ('PENDING','APPROVED') AND a.trace_sha256 IS NOT NULL
        AND a.submitted_at BETWEEN :start AND :end AND e.completed_at BETWEEN a.submitted_at AND :end
        AND NOT EXISTS (SELECT 1 FROM mfg_ledger_submissions s
                        WHERE s.cycle_id=:cid OR s.archive_id=a.id)
        AND EXISTS (SELECT 1 FROM mfg_result_rows r WHERE r.archive_id=a.id
                    AND r.row_key='SYS-001/RP002' AND r.notes LIKE '%RP1-INSPECTION/1 %')
        LIMIT 2""",
        sn=cycle["sn"],
        cid=cycle["cycle_id"],
        start=cycle["opened_at"],
        end=cutoff,
        robot=robot,
        model=model,
    )
    return rows[0] if len(rows) == 1 else None


def _shared_originals(candidate, tables, sn, robot):
    # The original READY bundle includes the original serialized manifests.
    # Match *every* archived segment to byte-identical pinned evidence. Imported
    # timestamps, descriptions, station names and "pass" labels are not identifiers.
    files = [f for f in candidate["manifest"]["files"] if f["kind"] == "segment_manifest"]
    if not files or any(f["source_kind"] != "real" for f in files):
        return []
    pinned = set()
    for table in tables:
        for row in table["segments"]:
            raw = row["manifest"]
            segment = json.loads(raw)
            if (
                row["sn"] == segment["sn"] == sn
                and row["segment_id"] == segment["segment_id"]
                and segment["robot_id"] == robot
                and segment["source_kind"] == "ros2"
                and segment["state"] == "sealed"
                and segment["ended_at"]
            ):
                pinned.add(digest(raw.encode()))
    shared = {f["sha256"] for f in files}
    if len(shared) != len(files) or not shared.issubset(pinned):
        return []
    with tarfile.open(path_for(candidate["storage_path"]), "r:") as bundle:
        for f in files:
            member = bundle.getmember(f["path"])
            if not member.isfile() or member.size != f["bytes"] or not 0 < member.size <= 65536:
                raise ValueError("旧归档动作清单无效")
            if digest(bundle.extractfile(member).read()) != f["sha256"]:
                raise ValueError("旧归档动作清单校验失败")
    return sorted(shared)


def rows(item, sn, robot):
    """Same checked projection for both explicitly linked and recovered companions."""
    for measurement in item["measurements"]:
        row = {k: v for k, v in measurement.items() if k != "stages"}
        row.update(
            sn=sn,
            robot_id=robot,
            source_kind="ros2",
            report_id=item["report_id"],
            image=dict(uuid=item["uuid"], version=item["factory"], build=item["build"]),
        )
        row["sha256"] = wireless_protocol.digest(row)
        yield row


def recover(conn, cycle, model, robot, batch, tables, body, cutoff, facts):
    """Never change a revision, a follow-up cycle or an existing wireless selection."""
    if (
        cycle["n"] != 1
        or not cycle.get("opened_at")
        or not body.get("backup_fingerprint")
        or body.get("wireless_records")
        or facts["wireless_history"]
        or not facts["wireless_image"]
        or any(t["wifi_tests"] for t in tables)
    ):
        return facts
    old = _candidate(conn, cycle, robot, model, cutoff)
    if not old:
        return facts
    sn = cycle["sn"]
    matches = inspection.snapshots(conn, sn, uid=old["id"])
    if len(matches) != 1:
        return facts
    item = matches[0]
    if (
        item["state"] != "就绪"
        or item["applicability"] != "适用"
        or not item["measurements"]
        or item["serial_number"] != sn
        or item["robot_id"] != robot
        or item["model"] != model
        or item["source_kind"] != "real"
        or item["id"] != old["id"]
        or item["submitted_at"] != old["submitted_at"]
        or facts["wireless_image"]
        != dict(uuid=item["uuid"], version=item["factory"], build=item["build"])
    ):
        return facts
    archived = list(rows(item, sn, robot))
    if not all(
        frozen_wireless.instant(cycle["opened_at"])
        <= frozen_wireless.instant(m["saved"])
        <= frozen_wireless.instant(old["submitted_at"])
        for m in archived
    ):
        return facts
    try:
        shared = _shared_originals(old, tables, sn, robot)
    except (OSError, tarfile.TarError) as exc:
        raise ValueError("无法复核旧归档原件") from exc
    if not shared:
        return facts
    result = frozen_wireless.resolve(
        sn, robot, cycle, batch, tables, body, cutoff, archived=archived
    )
    # Retain the exact provenance in the private frozen facts, covered by the plan digest.
    result["wireless_source_archive"] = dict(
        archive_id=str(old["id"]),
        evidence_id=str(old["evidence_id"]),
        trace_sha256=old["trace_sha256"],
        segment_manifests=shared,
        measurement_ids=sorted(r["measurement_id"] for r in archived),
    )
    return result
