import csv
import io
import unicodedata
from collections import Counter
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from app.config import settings
from app.core.errors import AppError
from app.core.record_limits import PLAN_FIELD_CHARS
from app.services.business_db import enqueue, json_value, lock, many, one, query
from app.services.result_csv import CATALOG, VERDICTS
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

CATALOG_ROWS = [r for r in CATALOG["rows"] if r["level"] == "项目"]


def normalize_sn(value):
    if not isinstance(value, str) or any(unicodedata.category(ch) == "Cc" for ch in value):
        raise ValueError("SN 需为文本且不能包含控制字符")
    sn = value.strip()
    if not 0 < len(sn) <= 96:
        raise ValueError("SN 为空或超过96个字符")
    return sn


def parse_plan_file(filename, raw):
    ext = Path(filename).suffix.lower()
    try:
        if ext == ".csv":
            return bounded_rows(csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True))
        if ext == ".xlsx":
            with ZipFile(io.BytesIO(raw)) as z:
                if (
                    len(z.infolist()) > 4096
                    or sum(f.file_size for f in z.infolist()) > 32 * 1024**2
                ):
                    raise AppError("invalid_import", "工作簿解压后超过上限", 413)
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=False)
            try:
                sheet = wb.active
                sheet.reset_dimensions()
                return bounded_rows(sheet.iter_rows(max_col=2, values_only=True))
            finally:
                wb.close()
    except (ValueError, UnicodeError, BadZipFile, InvalidFileException, csv.Error, KeyError) as exc:
        raise AppError("invalid_import", "无法解析文件", 422) from exc
    raise AppError("invalid_import", "仅支持 CSV 和 xlsx", 422)


def bounded_rows(it):
    result = []
    for n, row in enumerate(it, 1):
        if any(isinstance(v, str) and len(v) > PLAN_FIELD_CHARS for v in row):
            raise AppError("invalid_plan", "计划字段过长", 422)
        if n == 1 and row and str(row[0]).strip().lower() in {"sn", "样品编号", "样品sn"}:
            continue
        if len(result) >= 5000:
            raise AppError("import_too_many_rows", "最多导入5000行", 413)
        result.append((n, row[0] if row else None, row[1] if len(row) > 1 else None))
    return result


def preview_rows(rows, model, existing):
    seen = set()
    output = []
    for n, raw, declared in rows:
        sn = raw
        reason = None
        try:
            sn = normalize_sn(raw)
            if sn in seen:
                reason = "文件中重复"
            elif sn in existing:
                reason = "SN 已在计划中"
            elif declared and str(declared).strip() != model:
                reason = "机型与工单不符"
            seen.add(sn)
        except ValueError as exc:
            reason = str(exc)
        output.append(
            {
                "row": n,
                "sn": str(sn or "")[:200],
                "model": str(declared or model)[:50],
                "accepted": reason is None,
                "reason": reason,
            }
        )
    return output


def applicable(code, model):
    # Current released station catalogue encodes these exceptions in prose.
    return (code, model) not in {("SYS-011", "28轴"), ("SYS-013", "24轴")}


def compute_unit_summary(rows_by_archive, catalog, model):
    latest = {}
    head = max(
        (a for a in rows_by_archive if a["status"] != "SUPERSEDED"),
        key=lambda a: (a["submitted_at"], str(a["id"])),
        default=None,
    )
    pending = head is not None and head["status"] == "PENDING"
    if head is not None:
        for row in sorted(
            head["rows"], key=lambda r: (r["ended_at"] or head["submitted_at"], r.get("id", 0))
        ):
            if row["level"] == "项目":
                latest[row["case_code"]] = {
                    "test_name": row.get("test_name"),
                    "verdict": row["verdict"],
                    "archive_id": head["id"],
                    "status": head["status"],
                    "ended_at": row["ended_at"],
                }
    counts = Counter({v: 0 for v in VERDICTS})
    projects = {}
    all_pass = True
    for item in catalog:
        code = item["case_code"]
        info = latest.get(
            code, {"verdict": "未测试", "archive_id": None, "ended_at": None, "status": None}
        ).copy()
        if not applicable(code, model):
            info["verdict"] = "不适用"
        elif info["verdict"] != "通过" or info["status"] != "APPROVED":
            all_pass = False
        counts[info["verdict"]] += 1
        name = item["test_name"]
        if code == "SYS-006" and info.get("test_name"):
            from app.services.special_catalog import display_zero

            name = display_zero(info["test_name"])
        projects[code] = info | {"test_name": name}
    state = "TESTING"
    if counts["不通过"]:
        state = "HAS_FAIL"
    elif pending or counts["待复核"] or counts["中断"]:
        state = "PENDING_REVIEW"
    elif all_pass:
        state = "ALL_PASS"
    return {"summary_state": state, "counts": dict(counts), "latest": projects}


def blocked_in_production(source_kind):
    return source_kind == "simulated" and settings().env == "prod"


def archive_scope(conn, sn):
    archives = many(
        conn,
        """SELECT id,status,revision,submitted_at,submitted_by,robot_id,model,source_kind,submission_mode
        FROM mfg_result_archives WHERE serial_number=:sn ORDER BY submitted_at,id""",
        sn=sn,
    )
    if not archives:
        return [], None, False
    # A real unit is summarized only from real archives, including in test environments.
    real = [a for a in archives if a["source_kind"] == "real"]
    scoped = real or archives
    plan = one(conn, "SELECT model FROM mfg_plan_sns WHERE sn=:sn", sn=sn)
    model = plan["model"] if plan else scoped[0]["model"]
    return scoped, model, any(a["model"] != model for a in scoped)


def recompute(conn, sn):
    # Serialize materialized robot bindings across SNs; uploads serialize by SN independently.
    lock(conn, "unit-bindings")
    lock(conn, "sn:" + sn)
    archives, model, model_conflict = archive_scope(conn, sn)
    if not archives:
        return
    grouped = {a["id"]: [] for a in archives}
    for row in many(
        conn,
        """SELECT r.id,r.archive_id,r.case_code,r.level,r.test_name,r.verdict,r.ended_at FROM mfg_effective_result_rows r JOIN
        mfg_result_archives a ON a.id=r.archive_id WHERE a.id=ANY(CAST(:ids AS uuid[]))""",
        ids=list(grouped),
    ):
        grouped[row["archive_id"]].append(row)
    for a in archives:
        a["rows"] = grouped[a["id"]]
    source = archives[0]["source_kind"]
    production_simulation = blocked_in_production(source)
    robots = {a["robot_id"] for a in archives}
    eligible = (
        []
        if production_simulation or len(robots) > 1
        else [a for a in archives if a["model"] == model]
    )
    summary = compute_unit_summary(eligible, CATALOG_ROWS, model)
    others = many(
        conn,
        """SELECT DISTINCT a.serial_number FROM mfg_result_archives a WHERE a.serial_number<>:sn AND a.robot_id=ANY(:robots) AND a.source_kind=:source
        AND (:source='real' OR NOT EXISTS (SELECT FROM mfg_result_archives r WHERE r.serial_number=a.serial_number AND r.source_kind='real'))""",
        source=source,
        sn=sn,
        robots=list(robots),
    )
    binding = "CONFLICT" if model_conflict or len(robots) > 1 or others else "OK"
    if binding == "CONFLICT":
        if model_conflict and summary["summary_state"] == "ALL_PASS":
            summary["summary_state"] = "PENDING_REVIEW"
        query(
            conn,
            """UPDATE mfg_units SET binding_state='CONFLICT',
            release_state=CASE WHEN release_state='RELEASED' THEN 'NEEDS_RERELEASE' ELSE release_state END
            WHERE sn=ANY(:sns)""",
            sns=[r["serial_number"] for r in others],
        )
        enqueue(
            conn,
            "alert.binding_conflict",
            "binding:" + sn + ":" + str(archives[-1]["id"]),
            {"sn": sn},
        )
    prior = one(conn, "SELECT * FROM mfg_units WHERE sn=:sn FOR UPDATE", sn=sn)
    released = prior["release_state"] if prior else "NOT_RELEASED"
    if released == "RELEASED" and (
        binding != "OK"
        or production_simulation
        or prior["last_tested_at"] < archives[-1]["submitted_at"]
    ):
        released = "NEEDS_RERELEASE"
        enqueue(
            conn, "alert.rerelease_required", "rerelease:" + str(archives[-1]["id"]), {"sn": sn}
        )
    query(
        conn,
        """INSERT INTO mfg_units(sn,work_order_id,model,robot_id,binding_state,summary_state,counts,latest,release_state,first_tested_at,last_tested_at)
        VALUES(:sn,(SELECT work_order_id FROM mfg_plan_sns WHERE sn=:sn),:model,:robot,:binding,:summary,CAST(:counts AS jsonb),
        CAST(:latest AS jsonb),:release,:first,:last) ON CONFLICT(sn) DO UPDATE SET work_order_id=excluded.work_order_id,model=excluded.model,
        robot_id=excluded.robot_id,binding_state=excluded.binding_state,summary_state=excluded.summary_state,counts=excluded.counts,
        latest=excluded.latest,release_state=excluded.release_state,last_tested_at=excluded.last_tested_at,updated_at=now()""",
        sn=sn,
        model=model,
        robot=archives[0]["robot_id"],
        binding=binding,
        summary=summary["summary_state"],
        counts=json_value(summary["counts"]),
        latest=json_value(summary["latest"]),
        release=released,
        first=archives[0]["submitted_at"],
        last=archives[-1]["submitted_at"],
    )
