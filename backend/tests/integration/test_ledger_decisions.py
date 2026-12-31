"""Operator decisions use the real desktop, PostgreSQL and isolated backup storage."""

import importlib.util
from uuid import uuid4

import pytest

if not importlib.util.find_spec("rp1_monitor") or not importlib.util.find_spec(
    "rp1_monitor.sn_correction"
):
    pytest.skip("Requires the decision-capable station checkout", allow_module_level=True)

import test_board_batch as board
from app.services import ledger_core as core
from rp1_monitor import ledger_sync
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService
from test_unified import BASE, SN
from test_unified import desk as desk  # noqa: F401

ROUTE = BASE + "/cycles/1/decisions"


def setup_desk(desk, tmp_path, monkeypatch, *, conflict=False):
    http, app, api, store, uid, state, backup, body = desk
    api.call("POST", BASE + "/identity", payload=dict(robot_id="RP-1"))

    def event(axis, verdict, origin, stamp):
        row = dict(
            sample_id=SN,
            robot_id="RP-1",
            model_dof=axis,
            source_kind="human",
            row_key="SYS-002",
            verdict=verdict,
            actual_result="灯板核对" + origin,
            tested_at=stamp,
        )
        return core.make_event(
            sn=SN,
            cycle_id=SN + "#1",
            row_key="SYS-002",
            kind="measurement",
            verdict=verdict,
            origin=origin,
            hlc=[10, 0, origin],
            summary=dict(entry=dict(row=row, observed_at=stamp)),
        )

    old = event(28, "不通过", "X", "2026-01-01T12:00:00+08:00")
    void = core.make_event(
        sn=SN,
        cycle_id=SN + "#1",
        row_key="SYS-002",
        kind="void",
        verdict=None,
        parents=[old["event_id"]],
        origin="X",
        operator="test",
        hlc=[11, 0, "X"],
    )
    api.call("POST", BASE + "/events", payload=dict(events=[old, void]), key=uuid4().hex)
    if conflict:
        store.save_report_edits(
            SN,
            [board.decision(next(r for r in store.report_rows(SN) if r["row_key"] == "SYS-002"))],
            station_id="PC-01",
        )
        ledger_sync.record_local(store, SN)
        ledger_sync.sync_backend(store, api, SN, owner=uid)
        head = next(
            e
            for e in api.call("GET", BASE)["events"]
            if e["row_key"] == "SYS-002" and e["verdict"] == "通过"
        )
        other = event(24, "不通过", "B", core.actual_time(head).isoformat())
        api.call("POST", BASE + "/events", payload=dict(events=[other]), key=uuid4().hex)
    svc = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "desk")
    monkeypatch.setattr(svc, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(svc, "_require", lambda _: uid)
    svc.client = api
    current = svc._ledger("ledger_sync", dict(sn=SN))["ledger"]
    assert current["backup"]["complete"], current.get("problems")
    offer = current["decision_review"]
    assert offer and offer["needs_model"] and offer["model"] == "24轴", (
        current["model"],
        current["readiness"],
        offer,
    )
    assert offer["selection_digest"] == current["selection_digest"]
    answer = dict(
        model="24轴",
        reason="核对实物轴数及记录",
        choices={"SYS-002": head["event_id"]} if conflict else {},
    )
    return svc, current, answer


@pytest.mark.parametrize("conflict", [False, True])
def test_decision_and_report(desk, tmp_path, monkeypatch, conflict):
    http, app, api, store, uid, *_ = desk
    svc, state, answer = setup_desk(desk, tmp_path, monkeypatch, conflict=conflict)
    original = api.call("GET", BASE)
    assert original["model"] is None and not original["submissions"]
    updated = svc._ledger(
        "ledger_sync", dict(sn=SN, review_token=state["review_token"], ledger_decision=answer)
    )["ledger"]
    assert not updated["decision_review"] and not updated["conflicts"] and not updated["problems"]
    after = api.call("GET", BASE)
    assert after["model"] == "24轴" and not after["submissions"]
    assert len(after["events"]) == len(original["events"]) + int(conflict)
    assert all(e in after["events"] for e in original["events"])
    if conflict:
        item = next(
            e
            for e in after["events"]
            if e["kind"] == "manual" and e["row_key"] == "SYS-002" and len(e["parents"]) == 2
        )
        chosen = next(
            e for e in original["events"] if e["event_id"] == answer["choices"]["SYS-002"]
        )
        assert item["summary"] == chosen["summary"] and item["evidence"] == chosen["evidence"]
    with app.state.engine.connect() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT count(*) FROM mfg_audit WHERE action='ledger.decide'"
            ).scalar()
            == 1
        )
        assert not conn.exec_driver_sql("SELECT count(*) FROM mfg_ledger_reports").scalar()
    reply = ledger_sync.final_submit(
        store,
        api,
        SN,
        acknowledged=[r["row_key"] for r in updated["readiness"]["pending"]],
        tester="张三",
        uploader="李四",
        owner=uid,
        expected=ledger_sync.review_basis(updated),
        backup=updated["backup"],
    )
    assert reply["report_state"] == "PENDING"


def request_body(state, answer):
    return dict(
        answer,
        backup_fingerprint=state["backup"]["fingerprint"],
        **{k: state[k] for k in ("selection_digest", "identity_digest", "basis_digest")},
    )


def test_invalid_and_duplicate_decision(desk, tmp_path, monkeypatch):
    http, app, api, *_ = desk
    _, state, answer = setup_desk(desk, tmp_path, monkeypatch, conflict=True)
    body = request_body(state, answer)
    for change in (
        dict(model="28轴"),
        dict(reason="  "),
        dict(choices={}),
        dict(choices={"SYS-002": "0" * 64}),
        dict(basis_digest="0" * 64),
        dict(identity_digest="0" * 64),
        dict(selection_digest="0" * 64),
        dict(backup_fingerprint="0" * 64),
        dict(verdict="通过"),
    ):
        assert http.post(
            ROUTE, json=body | change, headers={"Idempotency-Key": uuid4().hex}
        ).status_code in (409, 422)
    assert api.call("GET", BASE)["model"] is None
    key = uuid4().hex
    first = api.call("POST", ROUTE, payload=body, key=key)
    assert api.call("POST", ROUTE, payload=body, key=key) == first
    current = api.call("GET", BASE)
    assert current["decided_heads"] == first["appended"]
    assert current["event_count"] == state["event_count"] + 1 and not current["submissions"]
    assert http.post(ROUTE, json=body, headers={"Idempotency-Key": uuid4().hex}).status_code == 409
    with app.state.engine.connect() as conn:
        assert (
            conn.exec_driver_sql(
                "SELECT count(*) FROM mfg_audit WHERE action='ledger.decide'"
            ).scalar()
            == 1
        )


def test_newer_measurement_while_popup_open(desk, tmp_path, monkeypatch):
    http, app, api, *_ = desk
    svc, state, answer = setup_desk(desk, tmp_path, monkeypatch, conflict=True)
    row = dict(
        sample_id=SN,
        robot_id="RP-1",
        model_dof=24,
        source_kind="human",
        row_key="SYS-002",
        verdict="中断",
        actual_result="现场中断",
        tested_at="2030-01-02T00:00:00+00:00",
    )
    event = core.make_event(
        sn=SN,
        cycle_id=SN + "#1",
        row_key="SYS-002",
        kind="measurement",
        verdict="中断",
        origin="B",
        hlc=[12, 0, "B"],
        summary=dict(entry=dict(row=row, observed_at=row["tested_at"])),
    )
    api.call("POST", BASE + "/events", payload={"events": [event]}, key=uuid4().hex)
    with pytest.raises(NativePlatformError) as error:
        svc._ledger(
            "ledger_sync", dict(sn=SN, review_token=state["review_token"], ledger_decision=answer)
        )
    assert error.value.code == "ledger_basis_stale"
    assert (
        http.post(
            ROUTE, json=request_body(state, answer), headers={"Idempotency-Key": uuid4().hex}
        ).status_code
        == 409
    )
    snapshot = api.call("GET", BASE)
    assert snapshot["model"] is None and not snapshot["submissions"]
    assert next(r["original"] for r in snapshot["rows"] if r["row_key"] == "SYS-002") == "中断"


@pytest.mark.parametrize(
    "key,standalone", [("SYS-003", False), ("SYS-004", False), ("SYS-003", True)]
)
@pytest.mark.parametrize(
    "defect", ["", "actor", "token", "time", "receipt", "prior_failure", "wrong_stamp"]
)
def test_direct_review_of_physical_receipt(key, standalone, defect):
    import json

    from app.core.errors import AppError
    from app.services import motor_receipts as mr

    when = "2026-12-25T02:09:46.752173+00:00"
    later = "2026-12-25T02:09:54.798819+00:00"
    sha = "a" * 64
    stamp = later if defect == "wrong_stamp" else when
    body = (
        dict(sn=SN, request=dict(operation="check"), result=dict(state="completed"))
        if standalone
        else dict(sn=SN, result=dict(observed_at=stamp))
    )
    original = dict(
        row_key=key,
        actual_result="同一次完整电机回执" + (f"保存时间 {when}。" if standalone else ""),
        sample_id=SN,
        robot_id="RP-1",
        source_kind="ros2",
        model_dof=28,
        verdict="待复核",
    )
    reviewed = dict(original, verdict="通过", tested_at=when, notes="人工复核")
    history = dict(original, record_id="r", source_token="s", evidence_inputs=[sha, body])
    edit = dict(
        sn=SN,
        row_key=key,
        source_token="s",
        origin="local_edit",
        actor="审核员",
        changed_at=later,
        before_json=json.dumps(original),
        after_json=json.dumps(reviewed),
    )
    if defect == "actor":
        edit["actor"] = ""
    if defect == "token":
        edit["source_token"] = "wrong"
    if defect == "time":
        edit["changed_at"] = when
    if defect == "receipt":
        reviewed["actual_result"] += "X"
    tables = dict(
        report_source_history=[
            dict(row_key=key, record_id="r", source_token="s", snapshot=json.dumps(history))
        ],
        report_edit_history=[edit],
    )
    events = []

    def add(row, stamp):
        rid = mr.record_id(stamp, row)
        entry = dict(row=row, row_key=key, observed_at=stamp, record_id=rid)
        events.append(
            core.make_event(
                sn=SN,
                cycle_id=SN + "#1",
                row_key=key,
                origin="A",
                kind="measurement",
                legacy_record_id=rid,
                summary=dict(entry=entry),
                hlc=[10, len(events), "A"],
                verdict=row["verdict"],
                parents=[events[-1]["event_id"]] if events else [],
            )
        )

    if defect == "prior_failure":
        add(dict(original, verdict="不通过"), when)
    add(original, when)
    add(reviewed, later)
    proof = mr._same_receipt_review(
        events[-1],
        {e["event_id"]: e for e in events},
        [(tables, {})],
        body,
        sha,
        mr.instant(later),
        firmware_saved_at=stamp if standalone else None,
    )
    states = core.project(events, SN + "#1", robot="RP-1", strict=True)
    checks = {key: dict(complete=True, same_receipt_review=proof)}
    if not defect:
        assert proof == [e["event_id"] for e in events]
        mr.check_retests(events, states, motor_checks=checks)
    else:
        with pytest.raises(AppError):
            mr.check_retests(events, states, motor_checks=checks)


def test_rollback_if_audit_unavailable(desk, tmp_path, monkeypatch):
    from app.core.errors import AppError
    from app.services import ledger_decisions

    http, app, api, *_ = desk
    _, state, answer = setup_desk(desk, tmp_path, monkeypatch, conflict=True)
    before = api.call("GET", BASE)

    def broken_audit(*args, **kwargs):
        raise AppError("decision_failed", "隔离故障注入", 503)

    monkeypatch.setattr(ledger_decisions, "audit", broken_audit)
    reply = http.post(
        ROUTE, json=request_body(state, answer), headers={"Idempotency-Key": uuid4().hex}
    )
    assert reply.status_code == 503
    after = api.call("GET", BASE)
    assert after["events"] == before["events"]
    assert after["model"] is None and after["decision_review"] == before["decision_review"]
    assert not after["submissions"]
