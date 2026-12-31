"""Build one quality archive from a reviewed ledger, never from mutable client CSV rows."""

import csv
import io
import json
import unicodedata
from dataclasses import dataclass
from uuid import UUID

from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError
from app.schemas.factory import FactoryRobotUpload
from app.services import deploy_revision, results, robot_ledger
from app.services import ledger_backup as backup
from app.services import ledger_core as core
from app.services.business_db import digest, json_value, lock, one, query
from app.services.report_trace import manifest_checked
from app.services.result_csv import CATALOG, FIELDS
from app.services.trace import TRACE_FIELDS, validate_trace

GENERIC = {
    "管理员",
    "站点系统管理员",
    "系统管理员",
    "超级管理员",
    "操作员",
    "测试员",
    "测试人员",
    "检验员",
    "上传人",
    "复核人",
    "测试",
    "未知",
    "未填写",
    "无名氏",
    "匿名",
    "姓名",
    "中文姓名",
}


def person(value):
    value = value.strip()
    if (
        not 2 <= len(value) <= 60
        or value in GENERIC
        or value.endswith(("管理员", "操作员", "测试账号", "工位"))
        or not all(
            part
            and all(
                c == "〇"
                or unicodedata.name(c, "").startswith(
                    ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
                )
                for c in part
            )
            for part in value.split("·")
        )
    ):
        raise ValueError("请填写实际中文姓名")
    return value


def check_identity(conn, sn, expected):
    identity = robot_ledger.identity(conn, sn)
    if expected != core.identity_digest(identity):
        raise AppError("ledger_identity_stale", "机器人身份已改变，请重新同步并核对铭牌", 409)
    return identity or {}


def check_board(tables, batch, rows, robot, source):
    """Return True only for the actual desktop assessment and its own immutable inputs."""
    for item in tables["board_assessments"]:
        if item["sha256"] != batch:
            continue
        assessment = json.loads(item["payload"])
        if assessment.get("review_of"):
            # Legacy desks could re-date an older run by selecting it after an interruption.
            continue
        assessed = assessment.pop("assessed_at")
        encoded = json.dumps(
            assessment, sort_keys=True, ensure_ascii=False, allow_nan=False
        ).encode()
        if digest(encoded) != batch or not assessment["batch_id"]:
            raise ValueError
        UUID(assessment["batch_id"])
        inputs = assessment["inputs"]
        checks = assessment["checks"]
        raw = {(r["plugin_id"], r["sha256"]): r for r in tables["board_evidence"]}
        if rows["SYS-001"].get("board_assessed_at") != assessed:
            continue
        passing = rows["SYS-001"]["verdict"] == "通过"
        if passing and (
            set(inputs) != set(core.BOARD_CASE_CODES)
            or not assessment["profile"].get("bms_firmware_versions")
            or not assessment["profile"].get("imu_firmware_versions")
        ):
            raise ValueError
        for code, sha in inputs.items():
            rec = raw[(code, sha)]
            original = json.loads(rec["payload"])
            child = rows.get("SYS-001/" + code)
            if (
                code not in core.BOARD_CASE_CODES
                or original["robot_id"] != robot
                or original["source_kind"] != source
                or original["report_id"] != rec["report_id"]
                or original.get("id", code) != code
                or (child and child.get("board_assessed_at") != assessed)
                or (passing and (not child or checks[code]["label"] != "通过"))
            ):
                raise ValueError
        if any(key in rows and key.partition("/")[2] not in inputs for key in core.BOARD_ROWS):
            raise ValueError
        return True
    return False


def verified_snapshots(conn, cycle, body, identity, model, rows, *, cache=None):
    cid, sn = cycle["cycle_id"], cycle["sn"]
    pin = one(
        conn,
        """SELECT fingerprints FROM mfg_ledger_backup_confirmations
        WHERE cycle_id=:cid AND fingerprint=:backup_fingerprint AND basis_digest=:basis_digest
        AND identity_digest=:identity_digest""",
        cid=cid,
        **body,
    )
    if not pin:
        raise AppError("ledger_backup_stale", "本轮台账与备份未同时确认，请先完成原件同步", 409)
    snapshots = {s["fingerprint"]: s for s in backup.inventory(conn, cid)}
    bound = snapshots[body["backup_fingerprint"]]["manifest"]
    robot, source = bound["robot_id"], bound["source_kind"]
    if (
        not robot
        or source not in {"ros2", "simulated"}
        or bound["model"] != model
        or identity.get("robot_id", robot) != robot
    ):
        raise AppError("ledger_backup_identity", "原件与机器人或机型不一致", 409)
    if source == "simulated" and not settings().accept_simulated:
        raise AppError("simulated_not_accepted", "正式环境拒绝模拟来源", 422)
    batch = rows.get("SYS-001", {}).get("board_batch")
    backed_rows = set()
    matched = False
    verified = set()
    edits = {}
    for fp in pin["fingerprints"]:
        snap = snapshots[fp]
        m = manifest_checked({"cycle_id": cid}, snap)
        if (m["model"], m["robot_id"], m["source_kind"]) != (model, robot, source) or m["missing"]:
            raise AppError("ledger_backup_identity", "本轮证据不完整或原件身份冲突", 409)
        for f in m["files"]:
            if (f["kind"], f["sha256"]) in verified:
                continue
            verified.add((f["kind"], f["sha256"]))
            if f["kind"] != "facts":
                for _ in backup.stream(cid, f):
                    pass
                continue
            try:
                doc = json.loads(backup.content(cid, f))
                if (doc["cycle_id"], doc["sn"]) != (cid, sn):
                    raise ValueError
                tables = backup.verified_tables(conn, doc, m, sn, cid)
                if cache is not None:
                    cache[fp, f["sha256"]] = (doc, tables)
                for fact in doc["rows"]:
                    key = fact.get("row_key")
                    if isinstance(key, str) and fact.get("verdict") == rows.get(key, {}).get(
                        "verdict"
                    ):
                        backed_rows.add(key)
                if any(r.get("dof") != int(model[:2]) for r in tables["sn_models"]):
                    raise ValueError
                for item in tables["report_edit_history"]:
                    entry = {
                        k: item[k]
                        for k in (
                            "sn",
                            "row_key",
                            "source_token",
                            "changed_at",
                            "actor",
                            "reason",
                            "origin",
                        )
                    }
                    if entry["sn"] != sn:
                        entry["source_sn"] = entry["sn"]
                        entry["sn"] = sn
                    for side in ("before", "after"):
                        raw = item[side + "_json"]
                        data = json.loads(raw)
                        if not isinstance(data, dict):
                            raise ValueError
                        # Keep the full original in the pinned facts, including long motor fields.
                        entry[side] = {
                            k: data[k]
                            for k in ("verdict", "operator", "started_at", "ended_at")
                            if k in data
                        }
                        entry[side + "_sha256"] = digest(raw.encode())
                    edits.setdefault(
                        digest(core.canonical(entry)), dict(entry, facts_sha256=f["sha256"])
                    )
                for k in ("robot_sample_binding", "board_snapshots"):
                    if any(r.get("robot_id") != robot for r in tables[k]):
                        raise ValueError
                if batch and check_board(tables, batch, rows, robot, source):
                    matched = True
            except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
                raise AppError(
                    "ledger_backup_invalid", "原件、批次或身份与本次自检不符", 409
                ) from None
    if batch and not matched:
        raise AppError(
            "ledger_board_evidence", "缺少这批自检的原始判定和子项证据，请先同步原工位", 409
        )
    if source == "ros2":
        # Some hardware-only subitems have no standalone CSV row.
        extras = {
            "SYS-013/left": "SYS-013",
            "SYS-013/right": "SYS-013",
            "SYS-006/zero_reference": "SYS-006",
        }
        missing = [
            k for k in rows if k not in core.BOARD_GROUP and extras.get(k, k) not in backed_rows
        ]
        if missing:
            raise AppError(
                "ledger_originals_missing",
                "原工位尚未完整同步这些项目的依据：" + "、".join(missing),
                409,
            )
    return robot, source, pin["fingerprints"], list(edits.values())


def checked_rows(states, events, sn, model):
    allowed = {
        r["case_code"] + ("/" + r["source_id"] if r["level"] == "子项" else "")
        for r in CATALOG["rows"]
    }
    allowed.update(
        {"SYS-013/left", "SYS-013/right", "SYS-006/zero_reference", "SYS-001/deploy-version"}
    )
    heads = {s["head"] for s in states.values() if s.get("head")}
    rows = {}
    for event in events:
        if event["event_id"] not in heads:
            continue
        key = event["row_key"]
        if key == "SYS-001/deploy-version":
            continue
        row = robot_ledger.summary_row(event)
        if (
            key not in allowed
            or not row
            or not row.get("robot_id")
            or row.get("source_kind")
            not in {
                "human",
                "ros2",
                "socketcan",
                "hardware",
                "simulated",
                "version_bound_encoder_observation",
                "version_bound_zero_reference_observation",
            }
            or row.get("sample_id") != sn
            or row.get("model_dof") != int(model[:2])
            or row.get("row_key") != key
            or row.get("verdict") != event["verdict"]
            or row.get("case_code", key.split("/")[0]) != key.split("/")[0]
            or any(not isinstance(row[k], str) for k in TRACE_FIELDS if k in row)
        ):
            raise AppError(
                "ledger_row_mismatch", f"{key} 缺少完整的实测摘要或与台账身份、结论不符", 409
            )
        if key in core.BOARD_GROUP and row.get("board_batch") != states[key].get("board_batch"):
            raise AppError("ledger_board_evidence", "自检判定与事件证据指针不符", 409)
        rows[key] = row
    if not any(k in rows for k, _ in robot_ledger.PROJECT_ROWS):
        raise AppError("ledger_empty", "没有可提交的整机项目", 422)
    return rows


def safe_cell(cell):
    if cell.lstrip(" \t\r\n\v\f\ufeff").startswith(("=", "+", "-", "@")) or cell.startswith(
        ("\t", "\r", "\n")
    ):
        return "'" + cell
    return cell


def export(sn, model, station, body, states, rows, events, fingerprints, simulated, edits):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(FIELDS)
    line = {"row_key": "SYS-001"}
    deploy_revision.freeze([line], states, events)
    deployment = line.get("deployment")
    output = []
    for item in CATALOG["rows"]:
        code = item["case_code"]
        key = code + ("/" + item["source_id"] if item["level"] == "子项" else "")
        row = rows.get(key, {})
        head = states.get(key, {}).get("head")
        record = head or digest(core.canonical([body["basis_digest"], key]))
        values = {field: item.get(field, "") for field in TRACE_FIELDS}
        for field in (
            "started_at",
            "ended_at",
            "operator",
            "actual_result",
            "criterion",
            "notes",
            "test_name",
        ):
            if field in row:
                values[field] = row[field]
        values.update(
            record_id=record,
            station_id=row.get("station_id") or station,
            sample_id=sn,
            model=model,
            operator=row.get("operator") or body["tester_name"],
            verdict=states.get(key, {}).get("verdict") or "未测试",
        )
        if not core.applicable(code, model):
            if values["verdict"] not in ("未测试", "不适用"):
                raise AppError("ledger_model_mismatch", f"{code} 与本轮机型不符", 409)
            values["verdict"] = "不适用"
        if deployment:
            marker = f"RP1-DEPLOY/1 {deployment['source']} {deployment['commit_id'] or '-'}"
            values["notes"] = "\n".join(filter(None, (marker, values["notes"])))
        output.append(
            dict(
                values,
                row_key=key,
                source_token=record,
                source_kind=row.get("source_kind", ""),
                head=head,
                board_batch=row.get("board_batch"),
            )
        )
        if row.get("source_kind") == "simulated":
            values["notes"] = "\n".join(
                filter(None, (values["notes"], "数据来源：simulated（模拟数据，不代表实机验收）"))
            )
        writer.writerow([safe_cell(values[field]) for field in TRACE_FIELDS])
    raw = stream.getvalue().encode("utf-8-sig")
    trace = dict(
        schema="rp1.summary-trace.v1",
        sample_id=sn,
        csv_sha256=digest(raw),
        formal_statistics_eligible=False,
        identity_scope="当前 SN 和本轮已核对机器人",
        history_scope="本轮所有台账事件及报告追溯包中的工位原件与改判历史",
        rows=output,
        edit_history=edits,
        source_history=[
            {
                k: e[k]
                for k in ("event_id", "row_key", "kind", "verdict", "parents", "summary_sha256")
            }
            for e in events
        ],
        fingerprints=fingerprints,
        simulated=simulated,
        **body,
    )
    return raw, json_value(trace).encode()


def check_archive_scope(conn, sn, model, events, rows, robot, source, *, preview=False):
    """Apply the same robot, test mode, plan and existing archive checks before fixing a model."""
    simulated = source == "simulated"
    if (
        any(
            row["robot_id"] != robot
            or row.get("source_kind") in {"ros2", "simulated"}
            and row["source_kind"] != source
            for row in rows.values()
        )
        or robot_ledger.simulated(events) != simulated
    ):
        raise AppError("ledger_identity_stale", "所选台账和实测原件来自不同机器人或来源", 409)
    if not preview:
        lock(conn, "unit-bindings")
        lock(conn, "sn:" + sn)
    scope = "SELECT model FROM mfg_plan_sns WHERE sn=:sn"
    plan = one(conn, scope if preview else scope + " FOR SHARE", sn=sn)
    if (plan and plan["model"] != model) or one(
        conn,
        """SELECT id FROM mfg_result_archives
            WHERE serial_number=:sn AND source_kind=:kind AND model<>:model LIMIT 1""",
        sn=sn,
        model=model,
        kind="simulated" if simulated else "real",
    ):
        raise AppError("ledger_model_mismatch", "计划机型或已有归档与本次机型不同", 409)
    return simulated


@dataclass(frozen=True)
class ArchivePlan:
    upload: FactoryRobotUpload
    csv: bytes
    trace: bytes
    trace_sha: str
    pins: list
    facts: dict

    def fingerprint(self, actor, cid):
        # The trace covers the user-entered fields, evidence set, CSV and public facts.
        return digest(
            core.canonical(
                [
                    "ledger-plan-v1",
                    str(actor),
                    cid,
                    self.trace_sha,
                    self.upload.sha256,
                    digest(json_value(self.facts).encode()),
                ]
            )
        )


def prepare(conn, cycle, body, model, states, events, station, *, preview):
    """Build and validate a complete immutable archive candidate without publishing it."""
    sn = cycle["sn"]
    identity = check_identity(conn, sn, body["identity_digest"])
    visible = core.effective_for_report(states)
    rows = checked_rows(visible, events, sn, model)
    cache = {}
    robot, source, pins, edits = verified_snapshots(
        conn, cycle, body, identity, model, rows, cache=cache
    )
    simulated = check_archive_scope(conn, sn, model, events, rows, robot, source, preview=preview)
    from app.services import motor_receipts, report_freeze

    snapshots = [s for s in backup.inventory(conn, cycle["cycle_id"]) if s["fingerprint"] in pins]
    facts = report_freeze.collect(
        conn,
        cycle,
        model,
        robot,
        events,
        visible,
        rows,
        snapshots,
        body,
        one(conn, "SELECT clock_timestamp() AS t")["t"],
        simulated=simulated,
        verified=cache,
    )
    motor_receipts.check_retests(
        events,
        states,
        motor_checks=facts["motor_checks"],
        motion_reviews=facts.get("motion_reviews"),
    )
    motor_receipts.enforce(facts["motor_checks"], visible)
    raw, trace = export(
        sn,
        model,
        station,
        body | report_freeze.public(facts),
        visible,
        report_freeze.projected(rows, facts),
        events,
        pins,
        simulated,
        edits,
    )
    try:
        p = FactoryRobotUpload(
            source_id=station,
            robot_id=robot,
            source_kind="simulated" if simulated else "real",
            filename=f"RP1-{sn}-cycle{cycle['n']}.csv",
            size_bytes=len(raw),
            sha256=digest(raw),
            verified=True,
            completed=True,
            reason=f"报告上传人：{body['report_uploader']}；实际测试人：{body['tester_name']}；整机台账第{cycle['n']}轮",
        )
    except ValueError:
        raise AppError(
            "invalid_archive_identity", "请核对机器人、工位编号与原件大小", 422
        ) from None
    sha = validate_trace(trace, raw)
    return ArchivePlan(p, raw, trace, sha, pins, facts)


def commit(conn, sn, body, plan, user, version, origin, generated):
    """Only call from the idempotent submission transaction, with the SN locks held."""
    p, raw, trace, sha = plan.upload, plan.csv, plan.trace, plan.trace_sha
    result = results.accept_result(
        conn, p, raw, user["id"], version, origin=origin, generated=generated
    )
    a = results.archive(conn, result["id"])
    path = a["storage_path"] + ".trace.json"
    generated[path] = trace
    if settings().native_approvals:
        from app.services.approvals import stage_review

        stage_review(conn, a)
    query(
        conn,
        "UPDATE mfg_result_archives SET trace_path=:path,trace_sha256=:sha WHERE id=:id",
        path=path,
        sha=sha,
        id=a["id"],
    )
    audit(
        conn,
        "archive.trace",
        str(a["id"]),
        actor=user["id"],
        detail={"basis": body["basis_digest"]},
    )
    from app.services.production import recompute

    recompute(conn, sn)
    return a, plan.pins, plan.facts
