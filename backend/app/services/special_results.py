"""Evidence is resolved from the physical records pinned by a selected snapshot."""

import hashlib
import json
import math
import re
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from app.core.errors import AppError
from app.services import inspection
from app.services.business_db import one
from app.services.result_report_evidence import _trace
from app.services.special_catalog import SCOPE, ZERO, ZERO_NAME

ORIGINAL = {
    ("incomplete", "pending_review"): "待复核",
    ("pass", "human"): "通过",
    ("fail", "human"): "不通过",
}


def check(condition):
    if not condition:
        raise ValueError("归档证据归属或内容不符")


def valid_number(v):
    return type(v) in (float, int) and math.isfinite(v)


def stamp(value):
    check(isinstance(value, str) and len(value) <= 48)
    dt = datetime.fromisoformat(value)
    check(dt.tzinfo is not None)
    return dt


def current_row(trace, row):
    matches = [
        v
        for v in trace["rows"]
        if v["row_key"] == row["row_key"] and v["record_id"] == row["record_id"]
    ]
    check(len(matches) == 1)
    wire = matches[0]
    check(
        wire["source_id"] == row["source_id_col"]
        and wire["case_code"] == row["case_code"]
        and wire["verdict"] == row["verdict"]
    )
    return wire


def zero_attempt(outer, archive):
    z = outer["software_zero"]
    check(
        outer["sn"] == archive["serial_number"]
        and outer["item"] == 3
        and type(outer["item"]) is int
    )
    check(
        z["robot_id"] == archive["robot_id"]
        and type(z["dof"]) is int
        and z["dof"] in (24, 28)
        and archive["model"] == f"{z['dof']}轴"
    )
    for key in (outer["result_id"], z["run_id"]):
        check(isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", key))
    check(stamp(outer["created_at"]) >= stamp(z["observed_at"]))
    decision = ORIGINAL[outer["status"], outer["conclusion_source"]]
    angles = z["angles_deg"]
    reason = z.get("reason") or ""
    check(isinstance(reason, str))
    if angles is not None:
        check(
            isinstance(angles, list)
            and len(angles) == z["dof"]
            and all(valid_number(v) for v in angles)
        )
    attempt = dict(
        run_id=z["run_id"],
        result_id=outer["result_id"],
        observed_at=z["observed_at"],
        reviewed_at=outer["created_at"] if outer["conclusion_source"] == "human" else None,
        dof=z["dof"],
        target_deg=0,
        angles_deg=angles,
        reason=reason[:500],
        decision=decision,
        max_abs_deg=max(map(abs, angles)) if angles else None,
    )
    if z.get("tracking_peak") is not None:
        p = z["tracking_peak"]
        check(
            type(p["joint_index"]) is int
            and 0 <= p["joint_index"] < z["dof"]
            and valid_number(p["target_deg"])
            and valid_number(p["actual_deg"])
        )
        attempt["tracking_peak"] = {k: p[k] for k in ("joint_index", "target_deg", "actual_deg")}
    for k in ("configuration_sha256", "reset_sha256"):
        if z.get(k) is not None:
            check(re.fullmatch("[a-f0-9]{64}", z[k]))
            attempt[k] = z[k][:12]
    if "elbow_release_complete" in z:
        check(type(z["elbow_release_complete"]) is bool)
        attempt["elbow_release_complete"] = z["elbow_release_complete"]
    return attempt


def read_zero(trace, row, archive):
    wire = current_row(trace, row)
    if (
        wire.get("source_id") != "calibration_check"
        or wire.get("robot_summary")
        or not wire.get("source_token")
    ):
        return {}
    token = wire["source_token"]
    check(isinstance(token, str) and token)
    linked = [
        h
        for h in trace["source_history"]
        if h.get("row_key") == ZERO
        and h.get("record_id") == row["record_id"]
        and h.get("source_token") == token
    ]
    if not linked:
        return {}
    check(len(linked) == 1)
    h = linked[0]
    snap = h["snapshot"]
    check(
        h["sn"] == snap["sample_id"] == archive["serial_number"]
        and snap["model"] == archive["model"]
        and snap["row_key"] == ZERO
        and snap["source_token"] == token
        and snap["record_id"] == row["record_id"]
        and snap.get("source_id", "calibration_check") == "calibration_check"
    )
    candidates = [
        x for x in snap.get("evidence_inputs", []) if isinstance(x, dict) and "software_zero" in x
    ]
    if not candidates:
        return {}
    check(len(candidates) == 1 and wire["source_kind"] == snap["source_kind"])
    check(
        wire["source_kind"]
        in (("simulated",) if archive["source_kind"] == "simulated" else ("human", "ros2"))
    )
    outer = candidates[0]
    if wire.get("evidence"):
        check(
            any(s.endswith("#results:" + outer["result_id"]) for s in wire["evidence"].splitlines())
        )
    if "criterion_source" in snap:
        check(re.fullmatch("[0-9a-f]{64}", token))
        check(
            str(uuid5(NAMESPACE_URL, "rp1-result:" + h["sn"] + ":" + ZERO + ":" + token))
            == row["record_id"]
        )
        material = [
            h["sn"],
            ZERO,
            outer["software_zero"]["dof"],
            snap["source_kind"],
            snap["evidence_inputs"],
            snap["criterion"],
            snap["criterion_source"],
        ]
        check(
            hashlib.sha256(
                json.dumps(material, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
            ).hexdigest()
            == token
        )
    attempt = zero_attempt(outer, archive)
    original = wire.get("original_verdict", snap.get("verdict"))
    check(original in ("通过", "不通过", "中断", "待复核", "未测试", "不适用"))
    changes = [
        e
        for e in trace["edit_history"]
        if e.get("row_key") == ZERO
        and e.get("source_token") == token
        and e["sn"] == archive["serial_number"]
        and e["after"].get("verdict") == row["verdict"]
        and e["before"].get("verdict") != row["verdict"]
        and e.get("reason", "").strip()
    ]
    result = {"state": "就绪", "attempt": attempt, "original_verdict": original}
    # Keep lifecycle entries for this exact measurement only. Never select the latest
    # history entry as a replacement for the row bound by source_token.
    audit = {}
    for source in trace["source_history"]:
        if source.get("row_key") != ZERO or source.get("sn") != archive["serial_number"]:
            continue
        historical = source["snapshot"]
        for evidence in historical.get("evidence_inputs", []):
            if not isinstance(evidence, dict) or not isinstance(
                evidence.get("software_zero"), dict
            ):
                continue
            if evidence["software_zero"].get("run_id") != attempt["run_id"]:
                continue
            check(
                historical["sample_id"] == source["sn"]
                and historical["row_key"] == ZERO
                and historical["model"] == archive["model"]
                and historical["record_id"] == source["record_id"]
                and historical["source_token"] == source["source_token"]
                and historical["source_kind"] == snap["source_kind"]
                and evidence["software_zero"] == outer["software_zero"]
            )
            item = zero_attempt(evidence, archive)
            note = {
                "result_id": item["result_id"],
                "at": evidence["created_at"],
                "decision": item["decision"],
            }
            check(audit.setdefault(item["result_id"], note) == note)
    result["audit"] = sorted(audit.values(), key=lambda item: stamp(item["at"]))
    if changes:
        result["edit_reason"] = max(changes, key=lambda e: e.get("sequence", 0))["reason"]
    if (
        original != attempt["decision"]
        or snap.get("verdict", original) != original
        or (original != row["verdict"] and not (wire.get("edited") and changes))
        or (attempt["angles_deg"] is None and "通过" in (row["verdict"], original))
        or (attempt["angles_deg"] is not None and attempt["reason"])
        or (attempt.get("elbow_release_complete") is False and attempt["angles_deg"] is not None)
        or (
            outer["software_zero"].get("manual_disable_requested") is False
            and attempt["angles_deg"] is not None
        )
    ):
        result["state"] = "证据矛盾，请复核"
    return result


def zero_for(conn, snapshot, row):
    result = {
        k: row[k]
        for k in (
            "record_id",
            "row_version",
            "test_name",
            "actual_result",
            "criterion",
            "verdict",
            "notes",
            "operator",
            "station",
            "submitted_at",
            "submitter_name",
            "source_archive_id",
        )
    }
    result["state"] = "无逐轴原件"
    source = one(
        conn, "SELECT * FROM mfg_result_archives WHERE id=:id", id=row["source_archive_id"]
    )
    try:
        check(source and all(source[k] == snapshot[k] for k in SCOPE))
        trace = _trace(source)
        if trace:
            result.update(read_zero(trace, row, source))
        elif row["test_name"] == ZERO_NAME and source.get("client_version"):
            result["state"] = "待补传追溯清单，无逐轴原件"
    except (
        AppError,
        ValueError,
        OSError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        result["state"] = "证据校验异常，请复核"
    return result


def project(conn, snapshot, rows):
    zero = next((r for r in rows if r["row_key"] == ZERO), None)
    rp = next((r for r in rows if r["row_key"] == inspection.RP), None)
    wifi = inspection.for_archive(conn, snapshot["id"], snapshot["serial_number"]) if rp else None
    if rp and (
        not wifi
        or wifi["id"] != rp["source_archive_id"]
        or wifi["record_id"] != rp["record_id"]
        or any(wifi[k] != snapshot[k] for k in SCOPE)
    ):
        wifi = {"state": "证据校验异常", "measurements": [], "projects": []}
    return {"zero": zero_for(conn, snapshot, zero) if zero else None, "wifi": wifi}
