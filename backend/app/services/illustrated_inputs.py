"""A publication view, never a decision engine. Read only pinned evidence."""

import json
import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from app.core.errors import AppError
from app.services import ledger_backup as backup
from app.services.special_catalog import NAMES

LAYOUT = "rp1-illustrated-3"
PUBLIC = {
    "通过": "通过",
    "不通过": "需复测",
    "已中断": "需复测",
    "未完成": "需复测",
    "待复核": "待复核",
    "不适用": "不适用",
    "适用未测": "未测试",
}
MOTIONS = {
    "standing": "站立",
    "walking": "行走",
    "running": "跑步",
    "stunt": "特技",
    "ufo": "UFO 特技",
}
ZONE = ZoneInfo("Asia/Shanghai")


def numeric(n):
    return type(n) in (float, int) and abs(n) < 1e20 and math.isfinite(n)


def instant(v):
    try:
        d = datetime.fromisoformat(v) if isinstance(v, str) else v
        return d.astimezone(ZONE) if isinstance(d, datetime) and d.tzinfo else None
    except (ValueError, OverflowError):
        return None


def zero_summary(rows, events, model, cid):
    from app.services.robot_ledger import summary_row

    head = next((r.get("head") for r in rows if r["row_key"] == "SYS-006"), None)
    related = {
        e["event_id"]: e for e in events if e["row_key"] == "SYS-006" and e["cycle_id"] == cid
    }
    event = related.get(head)
    if not event:
        return {}
    row = summary_row(event)
    if not row and len(event.get("parents", [])) == 1:
        row = summary_row(related.get(event["parents"][0], {}))
    if row.get("test_name") not in ("软件归零与刻线核对", "软件归零测试"):
        return {}
    result = {"measured": True}
    if (
        row.get("row_key", "SYS-006") != "SYS-006"
        or row.get("source_id", "calibration_check") != "calibration_check"
    ):
        return {}
    # Only capture the numeric fields in the workstation's review_detail format.
    # Do not print free text or infer a decision from the counts.
    raw = str(row.get("actual_result") or "").split("\n", 1)[0]
    m = re.fullmatch(
        r"(?:人工核对：(通过|不通过)，记录时间 ([0-9T:+.Z-]{16,48})。)?缓降前实测 · (\d{1,2})/(24|28) 轴(均在 ±0\.5° 内，最大绝对偏差 (\d{1,3}\.\d{1,6})°。|超出 ±0\.5°，(?:不能判通过|角度仅供参考，按现场刻线核对结果人工判定)。.*)",
        raw,
    )
    if not m or model != m[4] + "轴" or row.get("model_dof", int(m[4])) != int(m[4]):
        return result
    total, count = int(m[4]), int(m[3])
    if m[6] and (count != total or float(m[6]) > 0.5) or not m[6] and not 0 < count <= total:
        return result
    dt = instant(m[2])
    return dict(
        result,
        axes=total,
        within=count if m[6] else total - count,
        maximum=float(m[6]) if m[6] else None,
        reviewed=dt.isoformat() if dt else None,
        manual=PUBLIC.get(m[1]),
    )


def supplement(rows):
    return next((r.get("supplement") or {} for r in rows if r["row_key"] == "SYS-001"), {})


def wireless_view(rows):
    """Older frozen records carry only status strings. Never look up a newer record."""
    raw = supplement(rows).get("wireless") or {}
    if not isinstance(raw, dict) or set(raw) - set(NAMES):
        raise ValueError("无线专项编号无效")
    return {
        key: value if isinstance(value, dict) else {"status": value} for key, value in raw.items()
    }


def linked_zero(conn, linked, rows, events, summary):
    """Only the explicitly submitted archive may supply missing per-axis data."""
    if not summary.get("measured") or summary.get("axes"):
        return summary
    from app.services.results import effective_rows
    from app.services.robot_ledger import summary_row
    from app.services.special_results import zero_for

    head = next(r["head"] for r in rows if r["row_key"] == "SYS-006")
    event = next((e for e in events if e["event_id"] == head and e["row_key"] == "SYS-006"), None)
    if not event:
        return summary
    evidence = summary_row(event)
    if evidence.get("robot_id") != linked["robot_id"] or evidence.get("actual_result"):
        return summary
    row = next(
        (r for r in effective_rows(conn, linked["id"]) if r["row_key"] == "SYS-006"),
        None,
    )
    if (
        not row
        or row["verdict"] != event["verdict"]
        or evidence.get("record_id", row["record_id"]) != row["record_id"]
    ):
        return summary
    validated = zero_for(conn, linked, row)
    if validated["state"] != "就绪":
        return summary
    attempt = validated["attempt"]
    angles = attempt.get("angles_deg")
    if not angles or (
        evidence.get("run_id", attempt["run_id"]) != attempt["run_id"]
        or evidence.get("result_id", attempt["result_id"]) != attempt["result_id"]
    ):
        return summary
    return dict(
        measured=True,
        axes=attempt["dof"],
        within=sum(abs(v) <= 0.5 for v in angles),
        maximum=attempt["max_abs_deg"],
        reviewed=attempt["reviewed_at"],
        manual=PUBLIC.get(attempt["decision"]) if attempt["reviewed_at"] else None,
        source_archive_id=str(row["source_archive_id"]),
        record_id=str(row["record_id"]),
        run_id=attempt["run_id"],
    )


def freeze(conn, rows, events, cycle_id, model, linked, simulated, *, measurements=None):
    """Freeze only allowlisted values with the 13 rows in their existing transaction."""
    meta = {
        "layout": LAYOUT,
        "event_ids": sorted(e["event_id"] for e in events),
        "simulated": simulated,
        "zero": zero_summary(rows, events, model, cycle_id),
    }
    root = next(r for r in rows if r["row_key"] == "SYS-001")
    root["supplement"] = meta
    if measurements is not None:
        meta.update(measurements)
    if not linked:
        return
    from app.services import inspection

    robots = set()
    from app.services.robot_ledger import summary_row

    for e in events:
        robot = summary_row(e).get("robot_id")
        if isinstance(robot, str) and robot:
            robots.add(robot)
    if (
        (model and linked["model"] != model)
        or (robots and robots != {linked["robot_id"]})
        or linked["source_kind"] != ("simulated" if simulated else "real")
    ):
        raise AppError("ledger_archive_mismatch", "归档机型、机器人或来源不一致", 422)
    meta["zero"] = linked_zero(conn, linked, rows, events, meta["zero"])
    if measurements is not None:
        return
    w = inspection.for_archive(conn, linked["id"], linked["serial_number"])
    if not w or w["state"] == "历史原件":
        return
    meta["wireless_ref"] = {"archive_id": str(w["id"]), "record_id": w["record_id"]}
    if w["state"] != "就绪":
        meta["wireless"] = {
            key: {"status": "待补传" if w["state"] == "待补传" else "待复核"} for key in NAMES
        }
        return
    radio = {}
    for project in w["projects"]:
        code = project["code"]
        if code not in NAMES:
            continue
        entries = [e for e in w["measurements"] if e["code"] == code]
        info = {
            "status": PUBLIC.get(project["verdict"], "待复核"),
            "count": len(entries),
        }
        if entries and w["applicability"] == "适用":
            e = entries[0]
            info.update(
                measurement_id=e["measurement_id"],
                saved=e["saved"],
                restored=e.get("restored") is True,
                stages=[
                    {
                        k: v
                        for k, v in stage.items()
                        if k in ("name", "sent", "received", "rate", "avg_ms", "mbps")
                    }
                    for stage in e["stages"]
                ],
            )
        radio[code] = info
    meta["wireless"] = radio


def pinned(ctx, snaps, events):
    """Retain every unique physical file; avoid expanding the raw facts into paragraphs."""
    from app.services import ledger_core

    meta = supplement(ctx["report_rows"])
    cid = ctx["cycle_id"]
    if cid != ledger_core.cycle_id_for(ctx["sn"], ctx["cycle_n"]):
        raise AppError("report_scope", "报告轮次不匹配", 409)
    ctx["zero"] = (
        meta.get("zero")
        if "zero" in meta
        else zero_summary(ctx["report_rows"], events, ctx["model"], cid)
    )
    ctx["radio"] = wireless_view(ctx["report_rows"])
    ctx["snapshots"] = len(snaps)
    ctx["simulated"] = meta.get("simulated", ctx.get("simulated", False))
    seen = set()
    ctx["motions"] = []
    pending = {}
    for snap in snaps:
        from app.services.report_trace import manifest_checked

        m = manifest_checked(ctx, snap)
        if m["cycle_id"] != cid or (ctx.get("model") and ctx["model"] != m["model"]):
            raise AppError("report_scope", "备份轮次或机型与报告不一致", 409)
        if m["source_kind"] == "simulated":
            ctx["simulated"] = True
        pending[snap["station"]] = len(m["missing"])
        for f in m["files"]:
            identity = (f["kind"], f["ref"], f["sha256"])
            if identity in seen:
                continue
            seen.add(identity)
            if f["kind"] != "chart":
                continue
            d = json.loads(backup.content(cid, f))
            backup.validate_chart(d)
            if (
                d.get("sn") != ctx["sn"]
                or d.get("robot_id") != m["robot_id"]
                or d.get("segment_id") != f["ref"]
                or not any(
                    t["kind"] == "segment"
                    and t["ref"] == f["ref"]
                    and t["sha256"] == d.get("sha256")
                    for t in m["files"]
                )
            ):
                raise AppError("report_scope", "运动片段身份不匹配", 409)
            if d.get("source_kind") == "simulated":
                ctx["simulated"] = True
            ctx["motions"].append(motion(d))
    from app.services.report_details import on_record

    on_record(ctx, events, snaps)
    ctx["motions"].sort(key=lambda m: m["at"] or "9999")
    ctx["attachments"] = sum(k == "attachment" for k, _, _ in seen)
    ctx["pending"] = sum(pending.values())
    return ctx


def motion(d):
    """Full stats remain in the chart JSON. Plot at most three representative channels per run."""
    at = instant(d.get("started_at"))
    stats = d["metrics"]
    choices = []
    for series in d["trends"]:
        key = series["key"]
        stat = stats[key]
        points = series["points"]
        valid = any(numeric(p[0]) and numeric(p[1]) and numeric(p[4]) and p[4] > 0 for p in points)
        if not valid or stat.get("valid") == 0:
            continue
        fields = {
            "battery.current": (0, "电池电流", "A"),
            "battery.voltage": (1, "电池电压", "V"),
            "battery.soc": (4, "电池电量", "%"),
            "battery.temperature": (5, "电池温度", "°C"),
        }
        match = re.fullmatch(r"joint\.(\d{1,3})\.(torque|velocity|position|motor_temperature)", key)
        if match:
            rank, label, unit = {
                "torque": (2, "力矩", "N·m"),
                "velocity": (3, "速度", "rad/s"),
                "position": (6, "位置", "rad"),
                "motor_temperature": (7, "电机温度", "°C"),
            }[match[2]]
            label = "关节 " + match[1] + " · " + label
        elif key in fields:
            rank, label, unit = fields[key]
        else:
            continue
        real_unit = series.get("unit") or stat.get("unit")
        if (
            real_unit
            and real_unit != unit
            and not (unit == "N·m" and real_unit in ("Nm", "N.m", "N*m"))
        ):
            continue
        peak = max([abs(stat[k]) for k in ("minimum", "maximum") if numeric(stat.get(k))] or [0])
        choices.append((rank, -peak, key, dict(label=label, unit=unit, points=points, stats=stat)))
    chosen = {}
    for rank, _, _, c in sorted(choices, key=lambda x: x[:3]):
        chosen.setdefault(rank, c)
    kind = d.get("test_type")
    return dict(
        at=at.strftime("%Y-%m-%d %H:%M:%S") if at else None,
        kind=kind if kind in MOTIONS else "",
        state={"sealed": "已结束", "interrupted": "已中断", "recording": "记录中"}.get(
            d.get("state"), "待核对"
        ),
        duration=d.get("duration_seconds"),
        events=d.get("event_count"),
        exceptions=d.get("exception_count"),
        valid=sum(numeric(v.get("valid")) and v["valid"] > 0 for v in stats.values()),
        total=len(stats),
        charts=list(chosen.values())[:3],
    )
