"""Optional RP002 companion. Only an accepted, immutable archive can supply measurements."""

import hashlib
import json
import math
import re
from datetime import datetime
from uuid import UUID

from app.core.errors import AppError
from app.services.business_db import many, one

MARKER = "RP1-INSPECTION/1 "
RP = "SYS-001/RP002"
LINKS = ("gateway", "idle", "up", "down", "recovery")
STATES = ("已中断", "未完成", "有丢包", "待复核", "已测量")
FIELDS = set(
    "schema sn robot_id report_id board_sha256 assessment_sha256 uuid factory runtime revision runtime_revision board runtime_board build profile deploy applicability plugins measurements".split()
)
SHA = re.compile(r"[a-f0-9]{64}")
TOKEN = re.compile(r"[0-9A-Za-z][-0-9A-Za-z._+]{0,95}")
VERSION = re.compile(r"(?:[0-9]+\.[0-9]+\.[0-9]+-trunk-)?([0-9]+\.[0-9]+\.[0-9]+)")
DEPLOY = re.compile(
    r"缺少 Deploy 安装证据|Deploy 安装目录冲突，需复核|(?:24|28) 轴(?:源码与安装配置缺失或不一致| · (?:3199d57 配置|RP1\.3\.4 配置|配置组合待核对) · (?:合并|独立)安装(?: · /opt 配置不同)?)"
)


def require(condition):
    if not condition:
        raise AppError("invalid_image_inspection", "镜像、无线记录或关联来源校验未通过", 422)


def metrics(data, allowed):
    require(isinstance(data, dict) and data.keys() <= set(allowed))
    for key, value in data.items():
        require(type(value) in (int, float) and 0 <= value <= 1e12 and math.isfinite(value))
        if key in ("sent", "received", "channel"):
            require(type(value) is int)
        if key == "signal_pct":
            require(value <= 100)


def validate_inspection(trace, archive=None):
    rp = next((r for r in trace["rows"] if r.get("row_key") == RP), {})
    if "inspection" not in trace:
        require(MARKER not in rp.get("notes", ""))
        return
    data = trace["inspection"]
    require(
        isinstance(data, dict) and set(data) == FIELDS and data["schema"] == "rp1.inspection.v1"
    )
    require(
        data["sn"] == trace["sample_id"]
        and rp.get("source_kind") == "ros2"
        and rp.get("source_id") == "RP002"
        and rp.get("case_code") == "SYS-001"
    )
    require(isinstance(data["robot_id"], str) and 0 < len(data["robot_id"]) <= 256)
    if archive is not None:
        require(
            data["robot_id"] == archive["robot_id"]
            and data["sn"] == archive["serial_number"]
            and archive["source_kind"] == "real"
        )
    digest = hashlib.sha256(
        json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    require(MARKER + digest in rp["notes"].splitlines())
    require(
        isinstance(data["report_id"], str)
        and len(data["report_id"]) <= 256
        and data["report_id"]
        and rp["evidence"].endswith("#board_evidence:" + data["report_id"] + "/RP002")
    )
    require(SHA.fullmatch(data["board_sha256"]) and SHA.fullmatch(data["assessment_sha256"]))
    require(data["profile"] in ("image", "common") and DEPLOY.fullmatch(data["deploy"]))
    require(not data["uuid"] or str(UUID(data["uuid"])) == data["uuid"])
    require(data["build"] == "" or re.fullmatch("[a-fA-F0-9]{7,64}", data["build"]))
    for key in ("factory", "runtime", "revision", "runtime_revision", "board", "runtime_board"):
        require(data[key] == "" or TOKEN.fullmatch(data[key]))
    plugins = data["plugins"]
    require(
        isinstance(plugins, dict)
        and plugins.keys() <= {"RP002", "RP003", "RP012"}
        and all(TOKEN.fullmatch(v) for v in plugins.values())
    )
    require(data["applicability"] in ("适用", "不适用", "证据不足"))
    if data["applicability"] != "证据不足":
        v = VERSION.fullmatch(data["factory"])
        require(
            v
            and data["factory"] == data["runtime"] == data["revision"] == data["runtime_revision"]
            and data["board"] == data["runtime_board"] == "robopi2"
        )
        require(
            (v.group(1) == "2.0.5" and data["uuid"] and data["applicability"] == "适用")
            or (v.group(1) != "2.0.5" and data["applicability"] == "不适用")
        )
    tests = data["measurements"]
    require(isinstance(tests, list) and (not tests or data["applicability"] == "适用"))
    seen = set()
    for t in tests:
        require(
            isinstance(t, dict) and t["code"] in ("SYS-014", "SYS-015") and t["status"] in STATES
        )
        require(
            type(t["restored"]) is bool and (t["restored"] or t["status"] in ("未完成", "已中断"))
        )
        require(
            isinstance(t["saved"], str)
            and len(t["saved"]) <= 48
            and datetime.fromisoformat(t["saved"]).tzinfo
        )
        key = t["measurement_id"]
        require(SHA.fullmatch(key) and key not in seen)
        seen.add(key)
        attrs = {
            k: v
            for k, v in t.items()
            if k not in ("code", "status", "saved", "measurement_id", "restored", *LINKS)
        }
        metrics(attrs, ("start_ms", "connect_ms", "dhcp_ms", "signal_pct", "freq_mhz", "channel"))
        for k in LINKS:
            if k in t:
                link = t[k]
                metrics(link, ("sent", "received", "avg_ms", "max_ms", "mbps"))
                require(0 <= link["received"] <= link["sent"] and link["sent"] > 0)


def ready(conn, uid):
    """Never freeze a report before its advertised RP002 evidence has arrived."""
    return not one(
        conn,
        """SELECT r.id FROM mfg_effective_result_rows r
      JOIN mfg_result_archives a ON a.id=r.source_archive_id
      WHERE r.archive_id=:id AND r.row_key='SYS-001/RP002' AND r.notes LIKE '%RP1-INSPECTION/1 %'
      AND (a.trace_sha256 IS NULL OR NOT EXISTS
      (SELECT 1 FROM mfg_evidence e WHERE e.archive_id=a.id AND e.state='READY')) LIMIT 1""",
        id=uid,
    )


def snapshots(conn, sn, *, uid=None):
    """Get the immutable RP002 sources, not a mutable 'latest on this SN' lookup for a PDF."""
    from app.services.result_report_evidence import _trace

    clause = "AND a.id=:uid" if uid is not None else ""
    rows = many(
        conn,
        f"""SELECT a.id, a.serial_number,a.source_id,a.robot_id,a.submitted_at,
        u.name AS submitter_name,a.client_version,a.trace_path,a.trace_sha256,a.sha256,
        r.notes,r.actual_result,r.criterion,EXISTS(SELECT FROM mfg_evidence e
          WHERE e.archive_id=a.id AND e.state='READY') AS complete
        FROM mfg_result_archives a JOIN mfg_users u ON a.submitted_by=u.id
        JOIN mfg_result_rows r ON r.archive_id=a.id AND r.row_key='SYS-001/RP002'
        WHERE a.serial_number=:sn {clause} ORDER BY a.submitted_at DESC,a.id DESC""",
        sn=sn,
        uid=uid,
    )
    result = []
    for row in rows:
        item = {
            key: row[key]
            for key in (
                "id",
                "source_id",
                "robot_id",
                "submitted_at",
                "submitter_name",
                "client_version",
            )
        }
        marker = MARKER in row["notes"]
        item["state"] = (
            ("就绪" if row["complete"] and row["trace_sha256"] else "待补传")
            if marker
            else "历史原件"
        )
        match = re.search(r"RP1-DEPLOY/1 \S+ ([0-9a-fA-F]{7,64})", row["notes"])
        item["commit"] = match.group(1) if match else ""
        item["measurements"] = []
        if marker and row["trace_sha256"]:
            try:
                data = _trace(row)["inspection"]
                if data["robot_id"] != row["robot_id"]:
                    raise ValueError()
                item.update(data)
            except (OSError, KeyError, TypeError, ValueError, AppError):
                item["state"] = "证据校验异常"
        elif not marker:
            # Historical display only; never infer a measurement or recompute a verdict.
            match = re.search(r"镜像 ([0-9.]+) · RP002 插件 ([0-9.]+)", row["actual_result"])
            if match:
                item.update(factory=match.group(1), plugins={"RP002": match.group(2)})
        result.append(item)
    return result


def for_archive(conn, uid, sn):
    ref = one(
        conn,
        "SELECT source_archive_id AS aid FROM mfg_effective_result_rows WHERE archive_id=:uid AND row_key='SYS-001/RP002'",
        uid=uid,
    )
    items = snapshots(conn, sn, uid=ref["aid"]) if ref else []
    return items[0] if items else None


def check_supplement(conn, previous, rows):
    """Hold the caller's SN lock; never accept stale test facts as a wireless-only update."""

    def facts(values):
        cells = list(values)
        cells[16] = "\n".join(
            s for s in cells[16].splitlines() if not s.startswith((MARKER, "镜像与无线专项 "))
        )
        return cells

    basis = (
        many(
            conn,
            "SELECT cells FROM mfg_effective_result_rows WHERE archive_id=:uid AND case_code='SYS-001'",
            uid=previous,
        )
        if previous
        else []
    )
    existing = {r["cells"][0]: facts(r["cells"]) for r in basis}
    incoming = {r["values"][0]: facts(r["values"]) for r in rows}
    if not existing or existing != incoming or not any(MARKER in r["values"][16] for r in rows):
        raise AppError(
            "wireless_basis_changed", "当前基础自检和平台版本不同，请核实后正常提交 SYS-001。", 409
        )
