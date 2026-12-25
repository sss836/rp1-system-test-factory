"""Adapted from sss836/rp1_test_shn backend/app/services/factory_robot_results.py, 1d1bbca56736d62c0d0e8d1786c086b1ec9e1826."""

import csv
import io
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.core.errors import AppError
from app.core.record_limits import (
    BASE_CSV_BYTES,
    MAX_CSV_BYTES,
    MAX_MOTOR_FIELD_CHARS,
    MOTOR_COLUMNS,
    motor_cells,
)

CATALOG = json.loads((Path(__file__).parents[1] / "data/factory-report-rules.json").read_text())
FIELDS = tuple(col["title"] for col in CATALOG["columns"])
SYS_NAMES = {r["case_code"]: r["test_name"] for r in CATALOG["rows"] if r["level"] == "项目"}
SUBITEMS = {(r["case_code"], r["source_id"]) for r in CATALOG["rows"] if r["level"] == "子项"}


MAX_ROWS = 1000
MAX_FIELD_CHARS = 65536
VERDICTS = {"未测试", "通过", "不通过", "待复核", "中断", "不适用"}
SIMULATED = re.compile(r"simulated|simulation|数据来源[：:]\s*模拟", re.IGNORECASE)


def invalid(message, code="invalid_17_column_csv"):
    raise AppError(code, message, 422)


def _time(value, line):
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        invalid(f"CSV第{line}行含非法起止时间；未知时间请保留空白，不得编造。")
    now = (
        datetime.now(timezone.utc)
        if result.tzinfo
        else datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    )
    if result > now + timedelta(minutes=5):
        invalid(f"CSV第{line}行测试时间在未来，不能声明测试已结束。")
    return result


def parse_result_csv(body: bytes, source_id: str, source_kind: str) -> dict:
    """Preserve all cells as strings, including leading zeroes and missing times."""
    if not body or len(body) > MAX_CSV_BYTES:
        raise AppError("factory_result_too_large", "工厂结果CSV大小必须介于1字节与64MiB。", 413)
    try:
        decoded = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        invalid("工厂结果CSV必须使用UTF-8编码。")
    if "\x00" in decoded:
        invalid("CSV不能包含NUL字节。")
    # The original exporter keeps simulated provenance even after editing notes.
    if source_kind == "real" and SIMULATED.search(decoded):
        invalid("CSV含模拟来源标识，不能按实机来源提交。", "simulated_source_mismatch")
    ordinary_bytes = len(body)
    reader = csv.reader(io.StringIO(decoded, newline=""), strict=True)
    try:
        if next(reader, None) != list(FIELDS):
            invalid("仅接受原顺序的17列工厂结果汇总CSV；不能上传采样曲线或旧摘要。")
        rows, identities, samples, models = [], set(), set(), set()
        for values in reader:
            line = reader.line_num
            if len(rows) >= MAX_ROWS:
                invalid("工厂结果CSV最多1000行记录。")
            if len(values) != len(FIELDS):
                invalid(f"CSV第{line}行不是17列。")
            long_columns = MOTOR_COLUMNS if motor_cells(values) else ()
            if any(
                len(v) > (MAX_MOTOR_FIELD_CHARS if i in long_columns else MAX_FIELD_CHARS)
                for i, v in enumerate(values)
            ):
                invalid(f"CSV第{line}行字段过长。")
            for i in long_columns:
                ordinary_bytes -= len(values[i].encode("utf-8")) + values[i].count('"')
            (
                record_id,
                station,
                sn,
                model,
                suite,
                _,
                level,
                code,
                original,
                name,
                start,
                end,
                _,
                _,
                _,
                verdict,
                notes,
            ) = values
            if (
                not record_id
                or len(record_id) > 200
                or record_id != record_id.strip()
                or any(ord(c) < 32 for c in record_id)
            ):
                invalid(f"CSV第{line}行必须填写稳定记录编号；空模板不作为已测记录上传。")
            if record_id in identities:
                invalid("同一文件出现重复记录编号；父子项与复测须使用各自记录编号。")
            identities.add(record_id)
            # A historical CSV may span several PCs. Preserve the exact second column.
            if len(station) > 100 or any(ord(c) < 32 for c in station):
                invalid(f"CSV第{line}行上位机编号格式无效。")
            if not sn or len(sn) > 200 or sn != sn.strip() or any(ord(c) < 32 for c in sn):
                invalid(f"CSV第{line}行样品SN无效。")
            if model not in {"24轴", "28轴"}:
                invalid(f"CSV第{line}行必须保留实际24轴或28轴机型。")
            samples.add(sn)
            models.add(model)
            if len(samples) > 1 or len(models) > 1:
                invalid("每次归档只接受一个明确SN和机型，不能合并不同样品。")
            if (
                level not in {"项目", "子项"}
                or verdict not in VERDICTS
                or not name.strip()
                or len(name) > 500
            ):
                invalid(f"CSV第{line}行层级、结论或测试内容无效。")
            if suite == "SYS":
                if code not in SYS_NAMES:
                    invalid(f"CSV第{line}行不是当前工厂SYS-001至SYS-013项目；SYS-REL目录不能混用。")
                if level == "子项" and (code, original) not in SUBITEMS:
                    invalid(f"CSV第{line}行子项来源ID无效。")
                if (model, code) in {("28轴", "SYS-011"), ("24轴", "SYS-013")} and verdict not in {
                    "未测试",
                    "不适用",
                }:
                    invalid("该机型不适用此项目。")
            else:
                invalid(f"CSV第{line}行不是SYS整机工厂汇总；独立体系须沿用各自正式归档流程。")
            starts, ends = _time(start, line), _time(end, line)
            if starts and ends:
                try:
                    if ends < starts:
                        invalid(f"CSV第{line}行结束时间早于开始时间。")
                except TypeError:
                    invalid(f"CSV第{line}行起止时间时区表达不一致。")
            rows.append({"record_id": record_id, "values": values})
    except csv.Error:
        invalid("CSV语法错误或字段超出长度预算。")
    if ordinary_bytes > BASE_CSV_BYTES:
        raise AppError("factory_result_too_large", "非电机明细超过4 MiB，请拆分文件。", 413)
    if not rows:
        invalid("CSV没有记录行。")
    return {
        "stations": sorted({r["values"][1] for r in rows}),
        "columns": list(FIELDS),
        "rows": rows,
        "serial_number": next(iter(samples)),
        "model": next(iter(models)),
    }
