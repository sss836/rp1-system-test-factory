"""A review at the original recording time is distinct from a failed retest."""

import pytest
from app.core.errors import AppError
from app.services import ledger_core as core
from app.services import motor_receipts as mr

SN = "SYNTHETIC-REVIEW"
CID = SN + "#1"
TIME = "2026-01-02T05:00:00+00:00"
NOTE = "跑步不适用（当前无跑步策略）。"


def make(
    key,
    verdict,
    stamp,
    *,
    parent=None,
    origin="desk",
    reason="",
    text="同一次采集",
    review=False,
    other=False,
    invalid=False,
    manual=False,
):
    row = dict(
        sample_id=SN,
        row_key=key,
        source_kind="human" if manual else "ros2",
        robot_id="other" if other else "robot",
        model_dof=28,
        verdict=verdict,
        notes=reason,
        actual_result=text,
        ended_at=TIME,
    )
    if review:
        row["tested_at"] = TIME
    rid = "f" * 64 if invalid else mr.record_id(stamp, row)
    entry = dict(row_key=key, row=row, observed_at=stamp, record_id=rid)
    return core.make_event(
        sn=SN,
        cycle_id=CID,
        row_key=key,
        kind="manual" if manual else "measurement",
        operator="reviewer",
        verdict=verdict,
        hlc=[2 if parent else 1, 0, origin],
        origin=origin,
        parents=[parent["event_id"]] if parent else [],
        legacy_record_id=rid,
        summary=dict(entry=entry),
    )


@pytest.mark.parametrize(
    "case",
    [
        "verified",
        "failed",
        "aborted",
        "changed",
        "forged",
        "other",
        "concurrent",
        "older_pass",
        "prior_failed",
    ],
)
def test_pending_review_not_failure(case):
    key = "SYS-010/walking"
    fail = make(key, "不通过", TIME)
    pending = make(
        key,
        {"failed": "不通过", "aborted": "中断"}.get(case, "待复核"),
        TIME,
        parent=fail if case == "prior_failed" else None,
    )
    reviewed = make(
        key,
        "通过",
        TIME if case == "concurrent" else "2026-01-02T05:01:00+00:00",
        parent=pending,
        text="别的采集" if case == "changed" else "同一次采集",
        review=True,
        reason="现场确认",
        invalid=case == "forged",
        other=case == "other",
    )
    if case == "older_pass":
        pending = make(key, "待复核", "2026-01-02T05:03:00+00:00")
        reviewed = make(key, "通过", "2026-01-02T05:04:00+00:00", parent=pending, review=True)
    events = ([fail] if case == "prior_failed" else []) + [pending, reviewed]
    states = {key: dict(head=reviewed["event_id"], verdict="通过")}
    if case == "verified":
        mr.check_retests(events, states)
    else:
        with pytest.raises(AppError) as ex:
            mr.check_retests(events, states)
        assert ex.value.code == "ledger_stale_pass"


@pytest.mark.parametrize("valid", [True, False])
def test_cross_station_parent_requires_both_effective_children(valid):
    pending = make("SYS-010", "待复核", TIME)
    walk = make("SYS-010/walking", "通过", TIME)
    stamp = "2026-01-02T05:01:00+00:00"
    run = make("SYS-010/running", "不适用", stamp, manual=True, reason=NOTE if valid else "")
    parent = make(
        "SYS-010",
        "通过",
        stamp,
        parent=pending,
        origin="desk-B",
        review=True,
        text="行走",
        reason=NOTE,
    )
    events = [pending, walk, run, parent]
    states = core.project(events, CID)
    if valid:
        mr.check_retests(events, states)
    else:
        with pytest.raises(AppError):
            mr.check_retests(events, states)
