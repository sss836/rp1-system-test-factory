"""Read-only SYS-013 projections. No inference of a verdict from a chart."""

import json
import logging
from datetime import datetime
from hashlib import sha256
from itertools import accumulate

from app.core.errors import AppError
from app.services.business_db import one

AXES = ("拇指侧摆", "拇指屈伸", "食指", "中指", "无名指", "小指")
SIDES = {"left": "can0", "right": "can3"}


def _six(v, limit):
    return (
        isinstance(v, list) and len(v) == 6 and all(type(i) is int and 0 <= i <= limit for i in v)
    )


def _decode(v):
    # Same SDK mapping as rp1_monitor.dexhand_test. 20000 is undefined.
    return None if v == 20000 else 0 if v > 20000 else min(v, 10000)


def _travel(series):
    if len(series) < 3 or None in series:
        return None
    lows = accumulate(series, min)
    after = list(accumulate(reversed(series), min))[::-1]
    return max(p - max(a, b) for p, a, b in zip(series, lows, after))


def _chart(raw):
    # A gap is never bridged to infer a return stroke.
    samples = []
    for sample in raw["samples"]:
        t, cmd, actual = sample
        if (
            type(t) not in (int, float)
            or not 0 <= t <= 10
            or (samples and t <= samples[-1][0])
            or not _six(cmd, 10000)
            or not _six(actual, 65535)
        ):
            raise ValueError("invalid hand sample")
        samples.append([t, cmd, [_decode(v) for v in actual]])
    continuous = (
        samples[0][0] <= 0.10
        and samples[-1][0] >= 9.85
        and all(b[0] - a[0] <= 0.101 for a, b in zip(samples, samples[1:]))
    )
    axes = []
    for i, name in enumerate(AXES):
        start, end = ((0, 2), (2, 4))[i] if i < 2 else (4, 10)
        phase = [pos[i] for t, _, pos in samples if start <= t < end]
        errors = [abs(cmd[i] - pos[i]) for _, cmd, pos in samples if pos[i] is not None]
        axes.append(
            dict(
                name=name,
                limit=6000 if i < 2 else 3000,
                travel=_travel(phase) if continuous else None,
                max_error=max(errors, default=None),
                fault=raw["fault_codes"][i],
            )
        )
    return dict(
        samples=samples,
        axes=axes,
        continuous=continuous,
        **{
            k: raw[k]
            for k in ("node", "position_frames", "status_frames", "baseline", "disabled", "outcome")
        },
    )


def _matches(h, side, robot, sn, row, tables):
    return (
        h.get("sn") in {sn, *tables.get("_source_sns", ())}
        and h.get("side") == side
        and h.get("robot_id") == robot
        and h.get("source_kind") == "ros2"
        and row.get("sample_id") == sn
        and row.get("robot_id") == robot
        and row.get("model_dof") == 28
        and row.get("source_kind") == "socketcan"
        and row.get("row_key") == "SYS-013/" + side
    )


def _select(side, row, sn, robot, documents):
    matches = {}
    base = dict(
        side=side, bus=SIDES[side], ended_at=row.get("ended_at"), verdict=row.get("verdict")
    )
    for tables in documents:
        checks = {}
        for check in tables.get("dexhand_capture_hashes", ()):
            checks.setdefault(check["capture_id"], set()).add(check["sha256"])
        for h in tables.get("dexhand_checks", ()):
            if not _matches(h, side, robot, sn, row, tables):
                continue
            meta = json.loads(h["summary"])
            if any(meta[k] != row.get(k) for k in ("started_at", "ended_at")):
                continue
            if (
                any(meta[k] != h[k] for k in ("id", "robot_id", "side", "source_kind"))
                or meta["bus"] != SIDES[side]
                or meta["verdict"] != row["verdict"]
                or meta["reason"] != row["actual_result"]
            ):
                continue
            digest = sha256(h["capture"].encode()).hexdigest()
            if checks.get(h["id"]) != {digest}:
                raise ValueError("hand checksum")
            raw = json.loads(h["capture"])
            if (
                any(raw[k] != meta[k] for k in ("side", "bus", "started_at", "ended_at"))
                or type(raw["node"]) is not int
                or raw["node"] != 1
                or not _six(raw["fault_codes"], 15)
                or raw["outcome"] not in ("finished", "cancelled", "timeout")
                or any(type(raw[k]) is not bool for k in ("baseline", "disabled"))
                or any(
                    type(raw[k]) is not int or not 0 <= raw[k] <= 2**31 - 1
                    for k in ("position_frames", "status_frames")
                )
                or not isinstance(raw["samples"], list)
                or len(raw["samples"]) > 230
            ):
                raise ValueError("hand capture")
            if any(len(raw[k]) > 40 for k in ("started_at", "ended_at")):
                raise ValueError("hand timestamp")
            a, b = (datetime.fromisoformat(raw[k]) for k in ("started_at", "ended_at"))
            if not a.tzinfo or not b.tzinfo or a > b:
                raise ValueError("hand timestamp")
            if raw.get("schema") == 2 and (
                raw.get("cycle_id", "").rsplit("#", 1)[0] != h["sn"]
                or raw.get("test_id") != h["id"]
                or raw.get("rule_version") != 1
                or raw.get("installation") != meta.get("installation")
                or meta.get("capture_sha256") != digest
                or meta.get("device") != raw.get("device")
            ):
                raise ValueError("灵巧手回执与原件不符")
            matches[digest] = raw
    if not matches:
        return base | dict(issue="缺少与这次测试匹配的六轴原件")
    if len(matches) != 1:
        return base | dict(issue="同一时刻存在不同轨迹，请核对原件")
    digest, raw = next(iter(matches.items()))
    if raw.get("schema") == 2:
        from app.services import dexhand_evaluation
        from app.services import dexhand_proof as proof

        health = proof.health_view(raw.get("health", {}))
        if not proof.identity_ok(raw.get("device"), side):
            raise ValueError("灵巧手身份无效")
        verdict, _ = dexhand_evaluation.evaluate(raw)
        verified = verdict == "通过" and row["actual_result"].startswith(
            proof.description(raw, digest) + " 通信 "
        )
        base.update(
            device=raw["device"],
            cycle_id=raw["cycle_id"],
            installation=raw.get("installation"),
            health=health,
            verified=verified,
        )
        if (
            raw.get("signals")
            and len(raw["signals"]) == len(raw["samples"])
            and not proof.evidence_issue(raw)
        ):
            base["signals"] = raw["signals"]
    if not raw["samples"]:
        return base | dict(issue="本次未采集到有效轨迹")
    return (
        base
        | dict(sha256=digest, ended_at=datetime.fromisoformat(raw["ended_at"]).isoformat())
        | _chart(raw)
    )


def charts(rows, sn, robot, documents):
    result = []
    for side in SIDES:
        row = rows.get("SYS-013/" + side)
        if not row:
            continue
        try:
            result.append(_select(side, row, sn, robot, documents))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            result.append(
                dict(side=side, bus=SIDES[side], issue="原件内容或校验值异常，未绘制轨迹")
            )
    return result


def evidence(tables):
    """Keep only the hand inputs from a previously verified backup."""
    return {
        k: tables.get(k, ()) for k in ("dexhand_checks", "dexhand_capture_hashes", "_source_sns")
    }


def for_cycle(conn, sn, cid, states, events, snaps, robot):
    from app.services import ledger_backup, report_details, report_trace

    if not any(states.get("SYS-013/" + side, {}).get("head") for side in SIDES):
        return []
    _, rows = report_details.rows_at_submission(events, cid, states)
    documents = []
    seen = set()
    for snap in snaps:
        m = report_trace.manifest_checked({"cycle_id": cid}, snap)
        if m["robot_id"] != robot or m["model"] != "28轴" or m["source_kind"] != "ros2":
            continue
        for f in m["files"]:
            if f["kind"] != "facts" or f["sha256"] in seen:
                continue
            seen.add(f["sha256"])
            doc = json.loads(ledger_backup.content(cid, f))
            if doc.get("cycle_id") != cid or doc.get("sn") != sn:
                raise ValueError("hand scope")
            tables = ledger_backup.verified_tables(conn, doc, m, sn, cid)
            if tables.get("dexhand_checks"):
                documents.append(evidence(tables))
    return charts(rows, sn, robot, documents)


def read_charts(conn, sn, cid, states, events, snaps, robot):
    try:
        return for_cycle(conn, sn, cid, states, events, snaps, robot)
    except (ValueError, KeyError, AttributeError, TypeError, AppError, OSError, RecursionError):
        logging.getLogger(__name__).warning("hand.capture_unavailable", extra={"sn": sn})
        return [
            dict(side=s, bus=bus, issue="原件未能核验，未绘制轨迹")
            for s, bus in SIDES.items()
            if states.get("SYS-013/" + s, {}).get("head")
        ]


def archive_charts(conn, item):
    from app.services import ledger_backup, robot_ledger

    if item["model"] != "28轴" or item["source_kind"] != "real":
        return []
    ref = one(
        conn,
        """SELECT r.id FROM mfg_ledger_submissions s JOIN mfg_ledger_reports r
        ON r.submission_id=s.id WHERE s.archive_id=:aid AND s.sn=:sn AND s.revises_id IS NULL""",
        aid=item["id"],
        sn=item["serial_number"],
    )
    if not ref:
        return []
    try:
        ctx = robot_ledger.report_context(conn, ref["id"])
        states = ctx.get("effective_rows") or {}
        if not any("SYS-013/" + s in states for s in SIDES):
            return []
        cid = ctx["cycle_id"]
        return read_charts(
            conn,
            ctx["sn"],
            cid,
            states,
            robot_ledger.report_events(conn, ctx),
            ledger_backup.inventory(conn, cid, ref["id"]),
            item["robot_id"],
        )
    except (AppError, ValueError, KeyError, TypeError, OSError):
        logging.getLogger(__name__).warning(
            "hand.archive_unavailable", extra={"archive_id": str(item["id"])}
        )
        return []


def verify_submission(rows, sn, cid, robot, docs, body):
    from app.services import dexhand_proof as proof

    parent = rows.get("SYS-013", {}).get("actual_result", "")
    if (
        not body.get("hand_digest")
        and "DH116S " not in parent
        and not any(
            proof.PATTERN.search(r.get("actual_result") or "")
            for k, r in rows.items()
            if k.startswith("SYS-013/")
        )
    ):
        return
    plots = charts(rows, sn, robot, docs)
    if {plot["side"] for plot in plots} != set(SIDES):
        raise AppError("hand_retest", "灵巧手左右原件不完整，请同步后复核", 409)
    serials = set()
    for plot in plots:
        row = rows["SYS-013/" + plot["side"]]
        if (
            not plot.get("verified")
            or plot["verdict"] != "通过"
            or row["actual_result"] not in parent
            or plot["cycle_id"].rsplit("#", 1)[-1] != cid.rsplit("#", 1)[-1]
            or plot["device"]["serial"] in serials
        ):
            raise AppError(
                "hand_retest", "左右手 SN、轮次、通信或动作原件未核实，请核对并补同步", 409
            )
        serials.add(plot["device"]["serial"])
