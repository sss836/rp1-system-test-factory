"""Synthetic history only. No station, device or network access."""

import json
from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5

import pytest
from app.core.errors import AppError
from app.services import ledger_core as core
from app.services import motion_history_review as review
from app.services import motor_receipts as receipts
from app.services import report_freeze
from app.services.business_db import digest

SN = "SYNTHETIC-MOTION"
CID = SN + "#1"
STATION = "desk-A"
ROBOT = "SYNTHETIC"
KEY = "SYS-009"
START = "2026-01-09T02:00:00+00:00"
END = "2026-01-09T02:00:10+00:00"
WHEN = "2026-01-09T02:01:00+00:00"
IMPORT = "2026-01-10T03:00:00+00:00"
CUTOFF = core.utc_time("2026-01-11T03:00:00+00:00")


def build(*, direct=False, problem=""):
    key = "SYS-011" if direct else KEY
    current = dict(
        sn=SN,
        robot_id=ROBOT,
        segment_id="new",
        sha256="a" * 64,
        state="sealed",
        test_type=review.KINDS[key],
        source_kind="ros2",
        started_at=START,
        ended_at=END,
        valid_counts=dict(motion=9, health=10),
        sample_counts=dict(motion=10, health=10),
    )
    old = dict(
        current,
        started_at=START.replace("01-09", "01-07"),
        ended_at=END.replace("01-09", "01-07"),
        state="interrupted",
        segment_id="old",
        sha256="b" * 64,
    )
    if problem == "overlap":
        old["ended_at"] = START
    if problem == "later":
        old["started_at"], old["ended_at"] = WHEN, IMPORT
    if problem == "incomplete":
        current["state"] = "interrupted"
    if problem == "robot":
        old["robot_id"] = "another"
    if problem == "simulated":
        current["source_kind"] = "simulated"
    summary = dict(duration_seconds=10, error="", key_data_summary=dict(exception_count=0))
    prior, latest = (dict(x, summary=summary) for x in (old, current))
    detail = (
        f"已结束；采集起始 {START}；结束 {END}；单调采集时长 10秒。\n"
        "有效采样：运动 9/10；健康 10/10。\n已记录异常 0次；统计为采集端观察值。"
    )
    if problem == "counters":
        detail = detail.replace("9/10", "10/10")
    prefix = "第1段：中断；旧片段" + "旧" * 4400 + "\n"

    def source(expanded):
        segments = [prior, latest] if expanded else [latest]
        inputs = [segments, None]
        text = (prefix + "第2段：" if expanded else "第1段：") + detail
        if problem == "hidden" and expanded:
            text = text + "改写已复核文本"
        token = digest(
            json.dumps(
                [SN, key, 24, "ros2", inputs, "依据", "来源"], ensure_ascii=False, sort_keys=True
            ).encode()
        )
        rid = str(uuid5(NAMESPACE_URL, f"rp1-result:{SN}:{key}:{token}"))
        return dict(
            row_key=key,
            sample_id=SN,
            source_kind="ros2",
            station_id=STATION,
            model="24轴",
            started_at=START,
            ended_at=END,
            actual_result=text,
            evidence_inputs=inputs,
            evidence="记录",
            test_name="合成动作",
            criterion="依据",
            criterion_source="来源",
            operator="测试员",
            notes="",
            verdict="待复核",
            edited=False,
            source_token=token,
            record_id=rid,
        )

    def history(src, parent=None):
        return dict(
            row_key=key,
            sn=SN,
            record_id=src["record_id"],
            source_token=src["source_token"],
            observed_at=IMPORT if parent else END,
            previous_record_id=parent,
            snapshot=json.dumps(src),
        )

    def event(src, parent=None, *, stamp=None, verdict=None):
        row = {
            k: src[k]
            for k in (
                "row_key",
                "sample_id",
                "source_kind",
                "station_id",
                "started_at",
                "ended_at",
                "actual_result",
                "notes",
                "verdict",
                "operator",
                "test_name",
                "criterion",
                "criterion_source",
            )
        }
        row.update(model_dof=24, robot_id=ROBOT)
        if verdict:
            row["verdict"] = verdict
        if parent and not verdict:
            row.update(notes="核对完成", verdict="通过", tested_at=END)
        row = receipts.legacy_summary_fields(row)
        time = stamp or (WHEN if parent else END)
        rid = receipts.record_id(time, row)
        entry = dict(row_key=key, row=row, observed_at=time, record_id=rid)
        return core.make_event(
            sn=SN,
            cycle_id=CID,
            row_key=key,
            kind="measurement",
            operator="测试员",
            verdict=row["verdict"],
            hlc=[parent["hlc"][0] + 1 if parent else 1, 0, STATION],
            origin=STATION,
            parents=[parent["event_id"]] if parent else [],
            legacy_record_id=rid,
            summary=dict(entry=entry),
        )

    a = source(direct)
    before = {k: a[k] for k in review.EDIT_FIELDS}
    after = dict(before, verdict="通过", notes="核对完成")
    common = dict(row_key=key, sn=SN, source_token=a["source_token"])
    pending = event(a)
    approved = event(a, pending)
    events = [pending, approved]
    sources = [history(a)]
    if not direct:
        child = source(True)
        events.append(event(child, approved))
        sources.append(history(child, a["record_id"]))
    if problem in {"equal_failure", "new_failure", "prior_failure"}:
        events.insert(
            0,
            event(
                a,
                stamp={
                    "equal_failure": END,
                    "new_failure": IMPORT,
                    "prior_failure": "2025-12-30T01:02:03+00:00",
                }[problem],
                verdict="不通过",
            ),
        )
    entry = events[-1]["summary"]["entry"]
    tables = dict(
        report_source_history=sources,
        report_edits=[dict(common, fields=json.dumps(after))],
        report_edit_history=[
            dict(
                common,
                before_json=json.dumps(before),
                after_json=json.dumps(after),
                origin="local_edit",
                changed_at=WHEN,
                actor="测试员",
            )
        ],
        robot_result_cache=[
            dict(
                sn=SN,
                row_key=key,
                record_id=entry["record_id"],
                observed_at=WHEN,
                payload=json.dumps(entry),
            )
        ],
        segments=[dict(segment_id=x["segment_id"], manifest=json.dumps(x)) for x in (old, current)],
    )
    states = core.project(events, CID)
    return events, states, tables


def verify(events, states, tables, station=STATION, cutoff=CUTOFF):
    return review.verified(events, states, tables, SN, CID, ROBOT, "24轴", cutoff, station)


@pytest.mark.parametrize("direct", [False, True])
def test_reviewed_segment_not_first_truncated_segment(direct):
    events, states, tables = build(direct=direct)
    frozen = deepcopy((events, states, tables))
    key = events[-1]["row_key"]
    raw = {key: core._row(events[-1])}
    assert "旧片段" in raw[key]["actual_result"] and "9/10" not in raw[key]["actual_result"]
    if not direct:
        with pytest.raises(AppError, match="复测"):
            receipts.check_retests(events, states)
    proof = verify(events, states, tables)
    assert proof[key]["added_history"] == ([] if direct else ["b" * 64])
    receipts.check_retests(events, states, motion_reviews=proof)
    facts = dict(motor_texts={}, motion_reviews=proof)
    value = report_freeze.projected(raw, facts)[key]["actual_result"]
    assert "9/10" in value and "旧片段" not in value
    assert "motion_reviews" not in report_freeze.public(facts)
    assert (events, states, tables) == frozen


@pytest.mark.parametrize(
    "problem",
    [
        "overlap",
        "later",
        "robot",
        "incomplete",
        "simulated",
        "hidden",
        "counters",
        "equal_failure",
        "new_failure",
        "station",
        "future",
        "no_edit",
        "multiple",
        "actor",
        "cache",
        "sha",
        "fork",
        "token",
        "broken_link",
        "source",
        "legacy",
        "parents",
        "edited_result",
        "wrong_head",
        "unsealed",
    ],
)
def test_no_inference_without_a_unique_unchanged_older_only_chain(problem):
    events, states, tables = build(problem=problem)
    edit = tables["report_edit_history"][0]
    sources = tables["report_source_history"]
    if problem == "no_edit":
        tables["report_edits"] = []
    if problem == "multiple":
        tables["report_edit_history"].append(dict(edit, actor="其他人"))
    if problem == "actor":
        edit["actor"] = ""
    if problem == "cache":
        tables["robot_result_cache"][0]["payload"] = "{}"
    if problem == "sha":
        tables["segments"][1]["manifest"] = tables["segments"][1]["manifest"].replace(
            "a" * 64, "d" * 64
        )
    if problem == "fork":
        sources.append(dict(sources[1]))
    if problem == "token":
        sources[1]["source_token"] = "d" * 64
    if problem == "broken_link":
        sources[1]["previous_record_id"] = None
    if problem == "source":
        sources[0]["snapshot"] = "{"
    if problem == "legacy":
        events[-1]["legacy_record_id"] = "c" * 64
    if problem == "parents":
        events[-1]["parents"].append(events[0]["event_id"])
    if problem == "edited_result":
        edit["after_json"] = json.dumps(
            dict(json.loads(edit["after_json"]), actual_result="人工改写")
        )
    if problem == "wrong_head":
        states[KEY]["frontier"].append(events[0]["event_id"])
    if problem == "unsealed":
        tables["segments"].pop()
    proof = verify(
        events,
        states,
        tables,
        station="desk-B" if problem == "station" else STATION,
        cutoff=core.utc_time(WHEN) if problem == "future" else CUTOFF,
    )
    assert not proof
    if problem not in {"equal_failure", "new_failure"}:
        with pytest.raises(AppError) as exc:
            receipts.check_retests(events, states, motion_reviews=proof)
        assert exc.value.code == "ledger_stale_pass"


def test_exemption_only_applies_to_exact_pending_and_never_hides_a_failure():
    events, states, tables = build(problem="prior_failure")
    proof = verify(events, states, tables)
    assert KEY in proof
    receipts.check_retests(events, states, motion_reviews=proof)
    for field in ("pending", "reviewed", "head"):
        with pytest.raises(AppError):
            receipts.check_retests(
                events, states, motion_reviews={KEY: dict(proof[KEY], **{field: "f" * 64})}
            )
    events[0]["summary"]["entry"]["observed_at"] = WHEN
    events[1]["parents"] = [events[0]["event_id"]]
    with pytest.raises(AppError) as exc:
        receipts.check_retests(events, states, motion_reviews=proof)
    assert exc.value.code == "ledger_stale_pass"
