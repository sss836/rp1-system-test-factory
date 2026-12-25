"""Find measurements strictly through a report row's original archive and trace."""

import hashlib
import json
import re
import tarfile
from collections import defaultdict
from uuid import UUID

from app.core.errors import AppError
from app.services.archive_files import path_for
from app.services.business_db import many, one
from app.services.trace import MAX_TRACE_BYTES

MOTIONS = {
    "SYS-009": "standing",
    "SYS-010/walking": "walking",
    "SYS-010/running": "running",
    "SYS-011": "stunt",
}
IDENTITY_FIELDS = (
    "segment_id",
    "sn",
    "robot_id",
    "source_kind",
    "test_type",
    "sha256",
    "started_at",
    "ended_at",
    "state",
    "policy",
)


def _integrity():
    return AppError("archive_integrity_error", "报告来源原件的校验值或归属不符", 500)


def _trace(archive):
    if not archive["trace_path"]:
        return None
    with path_for(archive["trace_path"]).open("rb") as stream:
        raw = stream.read(MAX_TRACE_BYTES + 1)
    if len(raw) > MAX_TRACE_BYTES or hashlib.sha256(raw).hexdigest() != archive["trace_sha256"]:
        raise _integrity()
    trace = json.loads(raw)
    if trace["sample_id"] != archive["serial_number"] or trace["csv_sha256"] != archive["sha256"]:
        raise _integrity()
    return trace


def _linked_segments(archive, rows, trace):
    """The source history can contain other records and previous measurement sets."""
    selected = {(r["row_key"], r["record_id"]) for r in rows}
    current = {(r["row_key"], r["record_id"]): r for r in trace["rows"]}
    output = defaultdict(list)
    seen = set()
    for entry in trace["source_history"]:
        key, record = entry.get("row_key"), entry.get("record_id")
        if not isinstance(key, str) or not isinstance(record, str):
            continue
        row = current.get((key, record))
        if not row or (key, record) not in selected or key not in MOTIONS:
            continue
        snapshot = entry.get("snapshot")
        if (
            not isinstance(snapshot, dict)
            or entry.get("sn") != archive["serial_number"]
            or snapshot.get("sample_id") != archive["serial_number"]
            or snapshot.get("model") != archive["model"]
            or snapshot.get("record_id") != record
            or snapshot.get("row_key") != key
            or row["source_token"] != entry.get("source_token")
            or row["source_token"] != snapshot.get("source_token")
        ):
            continue
        inputs = snapshot.get("evidence_inputs")
        if not isinstance(inputs, list) or not inputs or not isinstance(inputs[0], list):
            continue
        for segment in inputs[0]:
            if not isinstance(segment, dict):
                continue
            uid = segment.get("segment_id")
            try:
                if str(UUID(uid)) != uid:
                    continue
            except (TypeError, ValueError, AttributeError):
                continue
            if (
                (key, uid) in seen
                or segment.get("sn") != archive["serial_number"]
                or segment.get("robot_id") != archive["robot_id"]
                or segment.get("test_type") != MOTIONS[key]
                or segment.get("source_kind")
                != {"real": "ros2", "simulated": "simulated"}[archive["source_kind"]]
                or any(
                    not isinstance(segment.get(f), str) or not segment[f]
                    for f in ("state", "started_at", "ended_at")
                )
                or (segment.get("policy") is not None and not isinstance(segment["policy"], str))
                or not isinstance(segment.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", segment["sha256"])
            ):
                continue
            seen.add((key, uid))
            record_summary = segment.get("summary")
            record_summary = record_summary if isinstance(record_summary, dict) else {}
            stats = (
                record_summary.get("key_data_summary") if not record_summary.get("error") else {}
            )
            stats = stats if isinstance(stats, dict) else {}
            output[key].append(
                {
                    "identity": {f: segment.get(f) for f in IDENTITY_FIELDS},
                    "duration_seconds": record_summary.get("duration_seconds"),
                    "metrics": stats.get("metrics", {}),
                    "statistics_basis": "collector_observations" if stats.get("metrics") else None,
                    "trends": [],
                    "sample_counts": segment.get("sample_counts"),
                    "valid_counts": segment.get("valid_counts"),
                    "event_count": segment.get("event_count"),
                    "exception_count": stats.get("exception_count"),
                    "exception_windows": stats.get("exception_windows"),
                    "exception_windows_omitted": stats.get("exception_windows_omitted"),
                    "origin": "行追溯清单",
                }
            )
    return output


def _bundle_summaries(bundle, archive, linked):
    """Read only members for trace-linked segments. Member hashes refer to the validated READY manifest."""
    manifest = bundle["manifest"]
    if (
        manifest["sample_id"] != archive["serial_number"]
        or manifest["csv_sha256"] != archive["sha256"]
        or manifest["trace_sha256"] != archive["trace_sha256"]
    ):
        raise _integrity()
    wanted = {}
    for segments in linked.values():
        for s in segments:
            if s.get("bundle_id"):
                continue
            folder = "segments/" + s["identity"]["segment_id"]
            wanted[folder + "/manifest.json"] = ("segment_manifest", s)
            wanted[folder + "/summary.json"] = ("segment_key_summary", s)
    members = {f["path"]: f for f in manifest["files"] if f["path"] in wanted}
    if not members:
        return
    parsed = {}
    with tarfile.open(path_for(bundle["storage_path"]), "r:") as tar:
        for path, member in members.items():
            kind, _ = wanted[path]
            if member["kind"] != kind or member["source_kind"] != archive["source_kind"]:
                continue
            # Ordinary summaries are small even with all axes and 120 buckets per channel.
            if member["bytes"] > (24 * 1024**2 if kind == "segment_key_summary" else 65536):
                continue
            header = tar.getmember(path)
            if not header.isfile() or header.size != member["bytes"]:
                raise _integrity()
            with tar.extractfile(header) as stream:
                raw = stream.read()
            if hashlib.sha256(raw).hexdigest() != member["sha256"]:
                raise _integrity()
            try:
                value = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict):
                parsed[path] = value
    for path, (kind, segment) in wanted.items():
        if kind != "segment_manifest" or path not in parsed:
            continue
        summary = parsed.get(path.removesuffix("manifest.json") + "summary.json", {})
        identity = segment["identity"]
        if (
            summary.get("report_schema") != "rp1.motion-report.v1"
            or any(parsed[path].get(k) != v or summary.get(k) != v for k, v in identity.items())
            or not isinstance(summary.get("metrics"), dict)
            or not isinstance(summary.get("trends"), list)
        ):
            continue
        segment.update(
            duration_seconds=summary.get("duration_seconds"),
            duration_basis=summary.get("duration_basis"),
            metrics=summary["metrics"],
            trends=summary["trends"],
            exception_count=summary.get("exception_count"),
            exception_windows=summary.get("exception_windows"),
            exception_windows_omitted=summary.get("exception_windows_omitted"),
            statistics_basis=summary.get("statistics_basis"),
            origin="片段摘要",
            bundle_id=bundle["id"],
        )


def report_evidence(conn, snapshot, rows):
    motions = {}
    origins = defaultdict(list)
    for row in rows:
        if row["row_key"] in MOTIONS:
            origins[row["source_archive_id"]].append(row)
    for aid, selected in origins.items():
        archive = one(conn, "SELECT * FROM mfg_result_archives WHERE id=:id", id=aid)
        if any(
            archive[k] != snapshot[k] for k in ("serial_number", "model", "source_kind", "robot_id")
        ):
            raise _integrity()
        try:
            trace = _trace(archive)
            if not trace:
                continue
            linked = _linked_segments(archive, selected, trace)
            if linked:
                for bundle in many(
                    conn,
                    """SELECT id,manifest,storage_path FROM mfg_evidence
                    WHERE archive_id=:id AND state='READY' ORDER BY completed_at DESC,id DESC""",
                    id=aid,
                ):
                    _bundle_summaries(bundle, archive, linked)
                motions.update(linked)
        except (OSError, tarfile.TarError, KeyError, RecursionError, ValueError) as exc:
            raise _integrity() from exc

    # Compare only prior physical submissions within the exact current row's hardware/data scope.
    prior = many(
        conn,
        """SELECT nowrow.row_key, prior.* FROM mfg_effective_result_rows nowrow
        JOIN mfg_result_archives origin ON origin.id=nowrow.source_archive_id
        CROSS JOIN LATERAL (
            SELECT r.actual_result,r.verdict,r.record_id,a.id AS archive_id,a.submitted_at
            FROM mfg_result_archives a JOIN mfg_result_rows r ON r.archive_id=a.id
            WHERE (a.serial_number,a.robot_id,a.model,a.source_kind)=
                  (origin.serial_number,origin.robot_id,origin.model,origin.source_kind)
              AND (a.submitted_at,a.id)<(origin.submitted_at,origin.id)
              AND r.row_key=nowrow.row_key AND r.record_id<>nowrow.record_id
              AND r.verdict NOT IN ('未测试','不适用')
            ORDER BY a.submitted_at DESC,a.id DESC,coalesce(r.ended_at,a.submitted_at) DESC,r.id DESC LIMIT 1
        ) prior WHERE nowrow.archive_id=:id AND nowrow.case_code='SYS-001' AND nowrow.level='子项'
        """,
        id=snapshot["id"],
    )
    from app.services.special_results import project

    history = {r["row_key"]: r for r in prior}
    history["specials"] = project(conn, snapshot, rows)
    return motions, history
