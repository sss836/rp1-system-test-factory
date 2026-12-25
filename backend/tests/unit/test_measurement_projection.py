"""Selection must not depend on delivery or local clock order."""

import pytest
from app.core.errors import AppError
from app.services import ledger_core as core
from app.services import reimage

SN = "SAMPLE"
CID = SN + "#1"
EARLY = "2026-11-01T12:00:00.000001+08:00"
LATE = "2026-11-01T04:00:00.000002Z"


def result(
    key,
    stamp,
    verdict,
    *,
    origin="station-A",
    links=(),
    batch=None,
    n=1,
    robot="R",
    detail="test",
    legacy=False,
):
    row = dict(sample_id=SN, row_key=key, verdict=verdict, robot_id=robot, actual_result=detail)
    if batch:
        row.update(board_batch=batch, board_assessed_at=stamp)
    elif not legacy:
        row.update(tested_at=stamp)
    entry = dict(row_key=key, observed_at=stamp if legacy else "2099-01-01T00:00:00Z", row=row)
    return core.make_event(
        sn=SN,
        cycle_id=f"{SN}#{n}",
        row_key=key,
        kind="manual",
        operator="operator",
        origin=origin,
        hlc=[1 if stamp == LATE else 9999999999999, 0, origin],
        verdict=verdict,
        evidence=[batch] if batch else [],
        parents=list(links),
        summary={"entry": entry, "sn_reconciliation": {}},
    )


@pytest.mark.parametrize("verdict", ["不通过", "中断", "待复核", "通过"])
def test_all_projects_restore_replay_and_clock_skew(verdict):
    keys = (
        [f"SYS-{i:03}" for i in range(1, 16)]
        + list(core.BOARD_ROWS)
        + [
            "SYS-006/zero_reference",
            "SYS-010/walking",
            "SYS-010/running",
            "SYS-013/left",
            "SYS-013/right",
        ]
    )
    events, expected = [], {}
    for key in keys:
        old = result(key, EARLY, "不通过" if verdict == "通过" else "通过", legacy=True)
        new = result(key, LATE, verdict, origin="station-B", detail="full receipt")
        stale = result(key, EARLY, old["verdict"], origin="replay", links=[new["event_id"]])
        same = result(key, EARLY, verdict, origin="late import", detail="obsolete")
        events.extend([new, stale, same, old])
        expected[key] = new["event_id"]
    for source in (events, reversed(events), events + events):
        states = core.project(source, CID, strict=True)
        assert {k: s["head"] for k, s in states.items()} == expected


def test_tied_missing_changed_identity_and_recovery():
    key = "SYS-004"
    head = result(key, LATE, "通过", detail="full receipt")
    for event in (
        result(key, LATE, "通过", detail="different measurements"),
        result(key, None, "通过"),
        result(key, EARLY, "通过", robot="R2"),
    ):
        assert core.project([head, event], CID)[key]["status"] == "冲突"
    old = result(key, EARLY, "通过")
    bare = dict(head, summary=None)
    assert core.project([bare, old], CID)[key]["head"] is None
    assert core.project([bare], CID, strict=True)[key]["head"] is None
    assert core.project([bare, old, head], CID, strict=True)[key]["head"] == head["event_id"]
    assert core.basis_digest([head, old], CID) == core.basis_digest([bare, old], CID)
    with pytest.raises(core.LedgerError):
        core.project([dict(head, summary=old["summary"])], CID)


def test_void_cycle_and_post_review_retest():
    key = "SYS-007"
    a, b = result(key, EARLY, "通过"), result(key, LATE, "不通过")
    void = core.make_event(
        sn=SN,
        cycle_id=CID,
        row_key=key,
        origin="A",
        kind="void",
        verdict=None,
        operator="reviewer",
        hlc=[2, 0, "A"],
        parents=[b["event_id"]],
    )
    assert (
        core.project([a, b, void, result(key, LATE, "中断", n=2)], CID)[key]["head"]
        == a["event_id"]
    )
    with pytest.raises(core.LedgerError, match="同步"):
        core.check_final_submission(
            [a, b], CID, basis=core.basis_digest([a], CID), catalog=[], acknowledged=[]
        )


def test_complete_then_interrupted_and_reviewed_batch():
    old = [result(k, EARLY, "通过", batch="a" * 64) for k in core.BOARD_GROUP]
    batch = [result(k, LATE, "通过", batch="b" * 64) for k in core.BOARD_GROUP]
    states = core.project(old + batch[:-1], CID)
    assert states[core.BOARD_ROWS[-1]]["status"] == "未测试"
    assert not states[core.BOARD_ROWS[-1]]["head"]
    catalog = core.catalog_for([("SYS-001", "基础")], "28轴")
    assert core.report_lines(catalog, states)[0][0]["display"] == "待复核"
    assert core.readiness(catalog, states)["hard_blockers"]
    assert not core.board_issue(core.project(batch + old, CID))
    pending = result("SYS-001", LATE, "待复核", batch="b" * 64)
    assert core.project(batch + [pending], CID)["SYS-001"]["status"] == "冲突"
    other = result("SYS-001", LATE, "不通过", batch="b" * 64)
    assert (
        core.project(batch + [pending, other], CID, reviewed=[batch[0]["event_id"]])["SYS-001"][
            "status"
        ]
        == "冲突"
    )


def test_reimage_requires_current_board_and_wifi_not_hotspot():
    states = core.project([result(k, LATE, "通过", batch="a" * 64) for k in core.BOARD_GROUP], CID)
    facts = {"wireless_links": {"SYS-014": dict(measurement_id="b" * 64, verdict="通过")}}
    doc = {
        "tables": {
            "board_assessments": [dict(sha256="a" * 64)],
            "wifi_tests": [dict(sha256="b" * 64)],
        },
        "acquisitions": [
            dict(instance="new", code="SYS-001", reference="a" * 64),
            dict(instance="old", code="SYS-014", reference="b" * 64),
        ],
    }
    with pytest.raises(AppError, match="SYS-014"):
        reimage.enforce("new", states, facts, [doc])
    doc["acquisitions"][1]["instance"] = "new"
    reimage.enforce("new", states, facts, [doc])
