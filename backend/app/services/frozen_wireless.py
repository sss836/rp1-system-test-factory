"""Join immutable measurements to the assessed RP002, never to the last inserted board."""

import hashlib
import json
from datetime import datetime

from app.core.errors import AppError
from app.services import wireless_protocol as protocol
from app.services.special_catalog import NAMES
from app.services.wireless_results import project_measurement


def checksum(records):
    raw = json.dumps(
        records, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def submitted(body, sn, robot):
    records = body.get("wireless_records", [])
    if ("wireless_records" in body) != ("wireless_digest" in body):
        raise AppError("wireless_digest", "无线摘要与记录必须同时提供", 422)
    try:
        if not isinstance(records, list) or (
            "wireless_digest" in body and checksum(records) != body["wireless_digest"]
        ):
            raise ValueError
        for item in records:
            if (
                not isinstance(item, dict)
                or set(item) != {"origin", "record"}
                or item["origin"] not in ("local", "robot")
            ):
                raise ValueError
            protocol.validate(item["record"], sn, robot)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise AppError("wireless_digest", "无线摘要、身份、时间或原始包计数校验失败", 422) from None
    return records


def instant(stamp):
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("时间缺少时区")
    return stamp


def checked(row):
    raw = row["payload"]
    if hashlib.sha256(raw.encode()).hexdigest() != row["sha256"]:
        raise ValueError("原件校验失败")
    return json.loads(raw)


def board_image(report, sn, robot):
    if (
        report.get("source_kind") != "ros2"
        or report.get("simulated")
        or report.get("id", "RP002") != "RP002"
        or report.get("sn", sn) != sn
        or report.get("robot_id") != robot
    ):
        raise ValueError
    return protocol.image_key(report["factory_observations"]["environment"])


def assessed(tables, batch, sn, robot):
    targets = set()
    boards = {}
    refs = {}
    for t in tables:
        for entry in t["board_assessments"]:
            if (
                not batch
                or entry["sha256"] != batch
                or entry["sn"] not in {sn, *t.get("_source_sns", ())}
            ):
                continue
            data = json.loads(entry["payload"])
            data.pop("assessed_at", None)
            raw = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)
            if hashlib.sha256(raw.encode()).hexdigest() != batch:
                raise ValueError("判定摘要不符")
            targets.add(data["inputs"].get("RP002"))
        for entry in t["board_evidence"]:
            if entry["plugin_id"] != "RP002" or entry["sn"] not in {sn, *t.get("_source_sns", ())}:
                continue
            report = checked(entry)
            if report.get("sn", entry["sn"]) != entry["sn"]:
                raise ValueError("RP002 原始身份不符")
            report = dict(report, sn=sn)
            rid = entry["report_id"]
            if report.get("report_id") != rid:
                raise ValueError
            boards[entry["sha256"]] = report
            refs.setdefault(rid, []).append(report)
    report = boards.get(next(iter(targets), None))
    if not report:
        return None, refs, "未找到本轮生效自检批次所引用的 RP002 原件", None
    try:
        return board_image(report, sn, robot), refs, "", report["report_id"]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None, refs, "本轮 RP002 机器人身份或镜像不支持无线关联", None


def resolve(sn, robot, cycle, batch, tables, body, cutoff, *, archived=(), simulated=False):
    records = submitted(body, sn, robot)
    missing = "未找到同一机器人、轮次和镜像下的实测记录"
    start = instant(cycle["opened_at"]) if cycle["n"] > 1 else None
    end = instant(cutoff)
    pool = {}
    local = set()
    eligible = []

    def add(row, origin):
        key = protocol.validate(row, sn, robot)
        if key in pool and pool[key]["record"] != row:
            raise AppError("wireless_conflict", "同一无线测量编号对应不同内容，请核对原件", 409)
        if key not in pool or origin == "local":
            pool[key] = dict(record=row, origin=origin)

    try:
        image, refs, why, report_id = assessed(tables, batch, sn, robot)
        if simulated:
            image, why = None, "模拟数据不可关联实机无线记录"
        for item in records:
            add(item["record"], item["origin"])
        for t in tables:
            for original in t["wifi_tests"]:
                raw = checked(original)
                if (
                    raw.get("sn") != original.get("sn", sn)
                    or raw.get("sn") not in {sn, *t.get("_source_sns", ())}
                    or raw.get("robot_id") != robot
                    or raw.get("simulated")
                    or raw.get("source_kind") != "ros2"
                    or raw.get("code") not in NAMES
                ):
                    continue
                row = protocol.wireless_summary(
                    dict(raw, sn=sn, measurement_id=original["sha256"]), sn, robot
                )
                local.add(row["measurement_id"])
                add(row, "archive")
        for row in archived:
            add(row, "archive")
        for key, item in pool.items():
            row = item["record"]
            if item["origin"] == "local" and key not in local:
                raise AppError(
                    "wireless_original_missing", "本机无线摘要没有匹配的实测原件，请先同步", 409
                )
            stamp = instant(row["saved"])
            if not image or row["image"] != image or (start and stamp < start) or stamp > end:
                continue
            for source in refs.get(row.get("report_id"), []) if row.get("report_id") else ():
                if board_image(source, sn, robot) != image:
                    raise ValueError("原 RP002 镜像不符")
            eligible.append(item)
        eligible.sort(key=lambda x: protocol.wireless_order(x["record"]), reverse=True)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise AppError("wireless_invalid", "无线原件、镜像或自检批次校验未通过", 409) from None
    links = {}
    radio = {}
    for code in NAMES:
        entries = [e for e in eligible if e["record"]["code"] == code]
        if not entries:
            links[code] = {"reason": why or missing}
            radio[code] = dict(status="未关联", count=0, **links[code])
            continue
        top = entries[0]
        row = top["record"]
        if len(entries) > 1 and instant(entries[1]["record"]["saved"]) == instant(row["saved"]):
            raise AppError(
                "wireless_conflict", code + " 多份不同原件实测时间相同，请核对或复测", 409
            )
        links[code] = dict(
            origin=top["origin"],
            **{k: row[k] for k in ("measurement_id", "saved", "verdict", "image", "report_id")},
        )
        radio[code] = dict(
            status=row["verdict"],
            count=len(entries),
            restored=row["restored"],
            stages=project_measurement(row)["stages"],
            **links[code],
        )
    return dict(
        wireless=radio,
        wireless_links=links,
        wireless_digest=checksum(records),
        wireless_history=eligible,
        submitted_wireless=records,
        wireless_image=image,
        wireless_robot=robot,
        assessed_rp002=report_id,
    )
