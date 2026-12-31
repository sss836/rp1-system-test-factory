"""Prove a direct operator review was re-serialized after importing *older* recordings.

Applied only to verified, pinned, real-device backup tables for a unified submission.
A stale-pass check must still walk every other ancestor. Never compare prefixes alone.
"""

import json
import re
from uuid import NAMESPACE_URL, uuid5

from app.services import ledger_core as core
from app.services.business_db import digest
from app.services.motor_receipts import _motion_review, legacy_summary_fields, record_id

KINDS = {
    "SYS-009": "standing",
    "SYS-010/walking": "walking",
    "SYS-010/running": "running",
    "SYS-011": "stunt",
}
LABEL = re.compile(r"^第(\d+)段：", re.MULTILINE)
EDIT_FIELDS = {
    "actual_result",
    "criterion",
    "criterion_source",
    "ended_at",
    "evidence",
    "notes",
    "operator",
    "started_at",
    "test_name",
    "verdict",
}


def _only(items):
    (item,) = items
    return item


def _source(history, sn, key, model):
    """Recompute the desktop source token over the complete original inputs."""
    src = json.loads(history["snapshot"])
    inputs = src["evidence_inputs"]
    segments, manual = inputs
    identity = [
        sn,
        key,
        int(model[:2]),
        "ros2",
        inputs,
        src["criterion"],
        src["criterion_source"],
    ]
    raw = json.dumps(identity, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
    if not (
        src["row_key"] == history["row_key"] == key
        and history["sn"] == src["sample_id"] == sn
        and src["model"] == model
        and src["source_kind"] == "ros2"
        and src["record_id"]
        == history["record_id"]
        == str(uuid5(NAMESPACE_URL, f"rp1-result:{sn}:{key}:" + digest(raw)))
        and src["source_token"] == history["source_token"] == digest(raw)
        and src["verdict"] == "待复核"
        and not src["edited"]
        and manual is None
        and isinstance(segments, list)
        and segments
    ):
        raise ValueError("动作原始输入不匹配")
    return src, segments


def _recordings(old, expanded, key, sn, robot, tables, start, end):
    """Only a strict historical prefix is eligible, with exactly one latest sealed run."""
    split = len(expanded) - len(old)
    if split < 0 or core.canonical(expanded[split:]) != core.canonical(old):
        return False
    manifests = {}
    for rec in tables["segments"]:
        m = json.loads(rec["manifest"])
        if m["test_type"] == KINDS[key]:
            uid = rec["segment_id"]
            if uid in manifests or uid != m["segment_id"]:
                return False
            manifests[uid] = m
    if len(manifests) != len(expanded) or len({x["segment_id"] for x in expanded}) != len(expanded):
        return False
    previous = None
    for segment in expanded:
        raw = {k: v for k, v in segment.items() if k != "summary"}
        begin, finish = (
            core.utc_time(segment["started_at"]),
            core.utc_time(segment["ended_at"]),
        )
        if (
            core.canonical(manifests[segment["segment_id"]]) != core.canonical(raw)
            or segment["sn"] != sn
            or segment["test_type"] != KINDS[key]
            or segment["robot_id"] != robot
            or segment["source_kind"] != "ros2"
            or segment["state"] not in ("sealed", "interrupted")
            or segment["summary"]["error"]
            or not core.HEX64.fullmatch(segment["sha256"])
            or not begin < finish
            or (previous and previous >= begin)
        ):
            return False
        previous = finish
    return segment["state"] == "sealed" and (begin, finish) == (start, end)


def _same_text(original, expanded, extra, count):
    """Retain every character of the reviewed recording, even beyond the wire limit."""
    before = list(LABEL.finditer(original))
    after = list(LABEL.finditer(expanded))
    for matches, n in ((before, count), (after, count + extra)):
        if (
            len(matches) != n
            or matches[0].start()
            or any(int(m[1]) != i for i, m in enumerate(matches, 1))
        ):
            return False
    return LABEL.sub("", original) == LABEL.sub("", expanded[after[extra].start() :])


def _audit(tables, key, sn, stamp, model, robot, pending, reviewed, head, cutoff):
    edits = (v for v in tables["report_edits"] if v["row_key"] == key)
    edit = _only(edits)
    token = edit["source_token"]
    change = _only(
        v
        for v in tables["report_edit_history"]
        if v["row_key"] == key and v["origin"] == "local_edit"
    )
    history = [v for v in tables["report_source_history"] if v["row_key"] == key]
    parent = _only(v for v in history if v["source_token"] == token)
    old, original = _source(parent, sn, key, model)
    if reviewed is head:
        # A direct review is already covered by the original retest guard. Only
        # correct its display when an older recording hides the reviewed one.
        if len(original) < 2:
            return None
        new, expanded = old, original
    else:
        child = _only(v for v in history if v["previous_record_id"] == parent["record_id"])
        new, expanded = _source(child, sn, key, model)
        if not (
            stamp < core.utc_time(child["observed_at"]) <= cutoff
            and parent["record_id"] != child["record_id"]
            and len(expanded) > len(original)
        ):
            return None
    before, after = json.loads(change["before_json"]), json.loads(change["after_json"])
    basis = core._row(pending)
    approved = core._row(reviewed)
    final = core._row(head)
    start, end = core.utc_time(basis["started_at"]), core.utc_time(basis["ended_at"])
    if not (
        edit["sn"] == change["sn"] == sn
        and change["source_token"] == token
        and core.utc_time(change["changed_at"]) == stamp
        and end <= core.utc_time(parent["observed_at"]) <= stamp <= cutoff
        and bool(change["actor"].strip())
        and set(before) == set(after) == EDIT_FIELDS
        and before == {k: old[k] for k in EDIT_FIELDS}
        and after == json.loads(edit["fields"])
        and after == dict(before, verdict="通过", notes=approved["notes"])
        and all(
            old.get(k) == new.get(k)
            for k in (old.keys() | new.keys())
            - {
                "evidence_inputs",
                "record_id",
                "source_token",
                "evidence",
                "actual_result",
            }
        )
        and _recordings(original, expanded, key, sn, robot, tables, start, end)
        and _same_text(
            old["actual_result"],
            new["actual_result"],
            len(expanded) - len(original),
            len(original),
        )
    ):
        return None
    # The original, approved and expanded wire entries must each be reproducible.
    for snapshot, row in (
        (old, basis),
        (dict(old, **after), approved),
        (dict(new, verdict="通过", notes=after["notes"]), final),
    ):
        source = dict(snapshot, model_dof=int(model[:2]), robot_id=robot)
        if row is not basis:
            source["tested_at"] = end.isoformat()
        if legacy_summary_fields({k: source[k] for k in row}) != row:
            return None
    # The first 4k characters on the wire can belong entirely to another
    # recording. Bind the displayed counters and dates to the reviewed manifest.
    last = original[-1]
    offset = list(LABEL.finditer(old["actual_result"]))[-1].start()
    text = old["actual_result"][offset:]
    valid, total = last["valid_counts"], last["sample_counts"]
    duration = str(last["summary"]["duration_seconds"]).removesuffix(".0")
    prefix = (
        f"第{len(original)}段：已结束；采集起始 {last['started_at']}；结束 {last['ended_at']}；"
        f"单调采集时长 {duration}秒。\n"
        f"有效采样：运动 {valid['motion']}/{total['motion']}；健康 {valid['health']}/{total['health']}。\n"
        f"已记录异常 {last['summary']['key_data_summary']['exception_count']}次；"
    )
    if not text.startswith(prefix):
        return None
    return {
        "pending": pending["event_id"],
        "reviewed": reviewed["event_id"],
        "head": head["event_id"],
        "source": token,
        "expanded": new["source_token"],
        "segments": [v["sha256"] for v in original],
        "added_history": [v["sha256"] for v in expanded[: -len(original)]],
        "reviewed_result": legacy_summary_fields({"actual_result": text})["actual_result"],
    }


def _proof(key, state, by_id, tables, sn, cid, robot, model, cutoff):
    head = by_id[state["head"]]
    parent = by_id[_only(head["parents"])]
    reviewed = head if parent["verdict"] == "待复核" else parent
    pending = by_id[_only(reviewed["parents"])]
    if not (
        state["status"] == "有效"
        and state["frontier"] == [head["event_id"]]
        and state["origin"] == head["origin"]
        and reviewed["verdict"] == head["verdict"] == "通过"
        and _motion_review(reviewed, pending, by_id, {})
    ):
        return None
    stamp = core.utc_time(reviewed["summary"]["entry"]["observed_at"])
    end = core.utc_time(core._row(head)["ended_at"])
    if not end < stamp <= cutoff:
        return None
    for event in (pending, reviewed, head):
        entry = event["summary"]["entry"]
        row = entry["row"]
        if not (
            event["kind"] == "measurement"
            and not event["summary"].get("sn_source")
            and event["cycle_id"] == cid
            and event["sn"] == sn
            and event["row_key"] == entry["row_key"] == row["row_key"] == key
            and event["origin"] == head["origin"] == row["station_id"]
            and event["operator"] == head["operator"]
            and event["evidence"] == head["evidence"]
            and event["legacy_record_id"]
            == entry["record_id"]
            == record_id(entry["observed_at"], row)
            and core.actual_time(event) == end
            and core.utc_time(entry["observed_at"]) == (end if event is pending else stamp)
        ):
            return None
    current, prior = core._row(head), core._row(reviewed)
    if current != dict(prior, actual_result=current["actual_result"]):
        return None
    for event in by_id.values():
        if event["row_key"] != key or event["event_id"] in (
            head["event_id"],
            reviewed["event_id"],
            pending["event_id"],
        ):
            continue
        if event["kind"] == "void" or not core.actual_time(event) < core.utc_time(
            current["started_at"]
        ):
            return None
    # Require a single co-located chain, never assemble a decision across workstations.
    cached = _only(x for x in tables["robot_result_cache"] if x["row_key"] == key)
    if not (
        cached["sn"] == sn
        and cached["record_id"] == head["legacy_record_id"]
        and cached["observed_at"] == head["summary"]["entry"]["observed_at"]
        and json.loads(cached["payload"]) == head["summary"]["entry"]
    ):
        return None
    return _audit(tables, key, sn, stamp, model, robot, pending, reviewed, head, cutoff)


def verified(events, states, tables, sn, cid, robot, model, cutoff, station):
    """No proof means the existing retest guard stays in force."""
    found = {}
    by_id = {e["event_id"]: e for e in events}
    for key in KINDS:
        state = states.get(key, {})
        if state.get("verdict") != "通过" or not station or state.get("origin") != station:
            continue
        try:
            proof = _proof(key, state, by_id, tables, sn, cid, robot, model, cutoff)
            if proof:
                found[key] = proof
        except (
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            IndexError,
            OverflowError,
            RecursionError,
        ):
            continue
    return found
