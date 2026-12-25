"""Ledger rules shared by backend, desktops and robots (scenarios from the design document)."""

import pytest
from app.services import ledger_core as core

SN = "RP1SN0001"
CYCLE = SN + "#1"
CATALOG = core.catalog_for(
    [("SYS-001", "基础自检"), ("SYS-007", "远程急停"), ("SYS-011", "UFO特技")], "28轴"
)


def event(
    row_key="SYS-001",
    verdict="通过",
    kind="measurement",
    wall=1000,
    origin="PC-01",
    parents=(),
    **extra,
):
    fields = dict(
        sn=SN,
        cycle_id=CYCLE,
        row_key=row_key,
        kind=kind,
        verdict=None if kind == "void" else verdict,
        hlc=[wall, 0, origin],
        parents=list(parents),
        origin=origin,
        operator="执行者" if kind != "measurement" else "",
    )
    fields.update(extra)
    return core.make_event(**fields)


def test_event_id_is_content_hash_and_tampering_is_detected():
    e = event(summary={"row": {"actual_result": "正常"}})
    assert core.normalize(e)["event_id"] == e["event_id"]
    with pytest.raises(core.LedgerError) as error:
        core.normalize(e | {"verdict": "不通过"})
    assert error.value.code == "ledger_integrity"
    with pytest.raises(core.LedgerError) as error:
        core.normalize(e | {"summary": {"row": {"actual_result": "异常"}}})
    assert error.value.code == "ledger_summary_mismatch"


def test_summary_may_be_dropped_but_merge_keeps_the_full_copy():
    full = event(summary={"row": {"actual_result": "正常"}})
    bare = full | {"summary": None}
    merged = core.merge([bare], [full])
    assert merged[full["event_id"]]["summary"] == {"row": {"actual_result": "正常"}}


def test_union_is_order_independent_and_unreachable_end_is_skipped():
    a, b = event(wall=1), event("SYS-007", wall=2, origin="PC-02")
    assert core.merge([a], None, [b]).keys() == core.merge([b, a]).keys()


def test_causal_successor_wins_regardless_of_wall_clock():
    first = event(verdict="不通过", wall=5000)
    retest = event(verdict="通过", wall=4000, parents=[first["event_id"]], origin="PC-02")
    state = core.project([first, retest], CYCLE)["SYS-001"]
    assert (state["status"], state["verdict"], state["head"]) == (
        "有效",
        "通过",
        retest["event_id"],
    )


def test_different_concurrent_measurements_require_resolution():
    a = event(verdict="不通过", wall=1000, origin="PC-01")
    b = event(verdict="通过", wall=2000, origin="PC-02")
    state = core.project([a, b], CYCLE)["SYS-001"]
    assert state["verdict"] is None and state["warning"] == core.CONCURRENT_MEASUREMENTS
    assert state["status"] == "冲突"


def test_concurrent_manual_verdicts_conflict_until_resolved():
    a = event(kind="manual", verdict="通过", origin="PC-01")
    b = event(kind="manual", verdict="不通过", wall=1001, origin="PC-02")
    states = core.project([a, b], CYCLE)
    assert states["SYS-001"]["status"] == "冲突"
    assert core.readiness(CATALOG, states)["hard_blockers"][0]["row_key"] == "SYS-001"
    resolve = event(
        kind="manual", verdict="通过", wall=1002, parents=[a["event_id"], b["event_id"]]
    )
    assert core.project([a, b, resolve], CYCLE)["SYS-001"]["verdict"] == "通过"


def test_void_restores_previous_head():
    first = event(verdict="通过")
    wrong = event(kind="manual", verdict="不通过", wall=2000, parents=[first["event_id"]])
    undo = event(kind="void", wall=3000, parents=[wrong["event_id"]])
    assert core.project([first, wrong, undo], CYCLE)["SYS-001"]["verdict"] == "通过"


def passing_board():
    return [
        event(
            k,
            evidence=["a" * 64],
            summary={
                "entry": {
                    "row": {
                        "board_batch": "a" * 64,
                        "verdict": "通过",
                        "sample_id": SN,
                        "row_key": k,
                    }
                }
            },
        )
        for k in core.BOARD_GROUP
    ]


def test_report_mapping_never_prints_failure_and_counts_not_applicable_as_pass():
    states = core.project([*passing_board(), event("SYS-007", verdict="不通过", wall=2)], CYCLE)
    lines, overall = core.report_lines(CATALOG, states)
    assert [line["display"] for line in lines] == ["通过", "需复测", "通过（不适用）"]
    assert [line["original"] for line in lines] == ["通过", "不通过", "未测试"]
    assert overall == "部分功能待测试"
    all_pass = core.project([*passing_board(), event("SYS-007", verdict="不适用", wall=2)], CYCLE)
    assert core.report_lines(CATALOG, all_pass)[1] == "通过"


def test_final_submission_requires_exact_basis_and_acknowledgement():
    events = [*passing_board(), event("SYS-007", verdict="中断", wall=2)]
    basis = core.basis_digest(events, CYCLE)
    with pytest.raises(core.LedgerError) as error:
        core.check_final_submission(
            events, CYCLE, basis="0" * 64, catalog=CATALOG, acknowledged=["SYS-007"]
        )
    assert error.value.code == "ledger_basis_stale"
    with pytest.raises(core.LedgerError) as error:
        core.check_final_submission(events, CYCLE, basis=basis, catalog=CATALOG, acknowledged=[])
    assert error.value.code == "ledger_ack_mismatch"
    _, ready = core.check_final_submission(
        events, CYCLE, basis=basis, catalog=CATALOG, acknowledged=["SYS-007"]
    )
    assert ready["pending"] == [{"row_key": "SYS-007", "name": "远程急停", "verdict": "中断"}]


def test_untested_applicable_row_is_pending():
    ready = core.readiness(CATALOG, core.project([event(verdict="通过")], CYCLE))
    assert ready["pending"] == [{"row_key": "SYS-007", "name": "远程急停", "verdict": "未测试"}]


def test_invalid_events_are_rejected():
    for bad in (
        {"row_key": "../etc"},
        {"verdict": "未测试"},
        {"cycle_id": "OTHER#1"},
        {"kind": "manual", "operator": ""},
    ):
        fields = dict(
            sn=SN,
            cycle_id=CYCLE,
            row_key="SYS-001",
            kind="measurement",
            verdict="通过",
            hlc=[1, 0, "PC"],
            origin="PC",
        )
        fields.update(bad)
        with pytest.raises(core.LedgerError):
            core.make_event(**fields)


def test_event_hash_is_pinned_with_the_desktop_copy():
    # rp1-monitor-app tests/test_factory_ledger.py pins the same id for the desktop and robot copies.
    event = core.make_event(
        sn="RP1-0001",
        cycle_id="RP1-0001#1",
        row_key="SYS-001",
        kind="manual",
        verdict="通过",
        hlc=[1765324800000, 0, "PC-01"],
        origin="PC-01",
        operator="张三",
        legacy_record_id="rec-1",
        summary={"entry": {"value": 1.5, "note": "零位"}},
    )
    assert event["event_id"] == "dccef6cef1459f8a657123a96ac41ef4354b8c1983994157bb74e39ac389205f"


@pytest.mark.parametrize(
    ("verdict", "display"),
    [
        (None, "未测试"),
        ("不通过", "需复测"),
        ("中断", "需复测"),
        ("待复核", "待复核"),
        ("不适用", "通过（不适用）"),
        ("通过", "通过"),
    ],
)
def test_public_report_keeps_missing_retest_and_review_separate(verdict, display):
    states = core.project([event("SYS-007", verdict=verdict)] if verdict else [], CYCLE)
    lines, overall = core.report_lines(CATALOG[1:2], states)
    assert lines[0]["display"] == display
    assert overall == ("通过" if verdict in core.PASSING else "部分功能待测试")
