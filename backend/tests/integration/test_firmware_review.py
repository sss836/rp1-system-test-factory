"""Only synthetic records in an isolated manufacturing schema."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app.core.errors import AppError
from app.services import ledger_core as core
from app.services import motor_receipts as motor
from receipt_fixture import motor_body
from test_unified import SN, board, ledger_evidence, ledger_sync, send
from test_unified import desk as desk  # noqa: F401


def synthetic_pair(store, fault=""):
    from rp1_monitor import robot_result_sync as robot
    from rp1_monitor.factory_result_summary import _motor_summary

    dof = store.model_dof(SN)
    stamp = datetime.now(UTC) - timedelta(minutes=3)
    receipt = motor_body(SN, dof)["result"]
    receipt["observed_at"] = stamp.isoformat()
    by_key = {r["row_key"]: r for r in store.report_rows(SN)}

    def make(key, verdict, when, **fields):
        row = dict(by_key[key], source_kind="ros2", verdict=verdict, **fields)
        return robot._entry(SN, "RP-1", dof, row, when)

    text = _motor_summary(receipt, dof, parameters=False)
    pending = make("SYS-003", "待复核", stamp, actual_result=text)
    final = make(
        "SYS-003",
        "通过",
        stamp + timedelta(seconds=13),
        tested_at=stamp.isoformat(),
        actual_result=text,
        notes="隔离复核",
    )
    if fault == "version":
        receipt["rows"][0]["firmware"] = "1.2.4"
    if fault == "missing":
        receipt["rows"].pop()
    if fault == "clock":
        receipt["observed_at"] = (stamp + timedelta(seconds=1)).isoformat()
    params = make(
        "SYS-004",
        "通过",
        stamp + timedelta(seconds=11),
        tested_at=stamp.isoformat(),
        actual_result=_motor_summary(receipt, dof, parameters=True),
    )
    with store.db:
        robot._remember(store, SN, {"SYS-003": final, "SYS-004": params})
    store.report_rows(SN)
    return pending, final, params


@pytest.mark.parametrize(
    "desk,mode",
    [(24, "standalone"), (28, "standalone"), (24, "paired"), (28, "paired")],
    indirect=["desk"],
)
def test_review_can_submit_once_without_approving(desk, tmp_path, mode):
    http, app, api, store, owner, _, _, body = desk
    dof = store.model_dof(SN)
    if mode == "standalone":
        rows = [
            dict(address=m["address"], before=dict(source="firmware_string", version=m["firmware"]))
            for m in motor_body(SN, dof)["result"]["rows"]
        ]
        request = dict(operation="check", request_id=str(uuid4()), robot_id="RP-1", dof=dof)
        path = tmp_path / f"motor-firmware-{uuid4()}.json"
        path.write_text(
            json.dumps(
                dict(sn=SN, request=request, result=dict(request, state="completed", rows=rows))
            )
        )
        store.add_attachment(SN, 1, path)
        ledger_sync.record_local(store, SN)
        row = next(r for r in store.report_rows(SN) if r["row_key"] == "SYS-003")
        assert row["verdict"] == "待复核" and "保存时间 " in row["actual_result"]
        store.save_report_edits(SN, [board.decision(row)], station_id="PC-01")
        ledger_sync.record_local(store, SN)
    else:
        old, new, params = synthetic_pair(store)
        for entries in ([old], [new, params]):
            ledger_sync.record_entries(store, SN, entries, origin="PC-01", operator="张三")
    state = ledger_sync.sync_backend(store, api, SN, owner=owner)
    backup = ledger_evidence.sync(store, api, SN, state, owner)
    assert backup["complete"] and not state["unsent"] and not state["submissions"]
    body.update(
        {k: state[k] for k in ("basis_digest", "event_count", "identity_digest", "catalog_digest")}
    )
    body.update(
        acknowledged_rows=[r["row_key"] for r in state["readiness"]["pending"]],
        backup_fingerprint=backup["fingerprint"],
    )
    key = uuid4().hex
    response = send(http, body, key)
    assert response.status_code == 201, response.text[:380]
    result = response.json()["data"]
    review = "same_receipt_review" if mode == "standalone" else "robot_pair_review"
    proof = result["motor_checks"]["SYS-003"]
    assert len(proof[review]) == 2 and proof["complete"] and proof["addresses"] == dof
    assert ("sha256" in proof) == (mode == "standalone")
    assert result["archive_status"] == "PENDING"
    assert send(http, body, key).json()["data"]["submission_id"] == result["submission_id"]
    with app.state.engine.connect() as conn:
        assert conn.exec_driver_sql("select count(*) from mfg_ledger_submissions").scalar() == 1


@pytest.mark.parametrize(
    "fault",
    [
        "version",
        "missing",
        "clock",
        "different_origin",
        "prior_failure",
        "no_cache",
        "bad_token",
        "different_source",
        "missing_pair",
        "wrong_model",
        "stale_id",
        "future",
        "not_direct",
    ],
)
def test_invalid_mirror_does_not_exempt_any_failure(tmp_path, fault):
    from contextlib import closing

    from rp1_monitor.factory_store import FactoryStore

    with closing(FactoryStore(tmp_path / "test")) as store:
        store.set_model_dof(SN, 24)
        old, new, params = synthetic_pair(store, fault)
        ledger_sync.ensure(store)
        tables = ledger_evidence.items(store, SN)
    if fault == "no_cache":
        tables["robot_result_cache"] = []
    if fault == "bad_token":
        for history in tables["report_source_history"]:
            history["source_token"] = "a" * 64
    if fault == "different_source":
        for row in tables["robot_result_cache"]:
            row["sn"] = "FOREIGN"
    cid = SN + "#1"
    manifest = dict(
        cycle_id=cid,
        model="28轴" if fault == "wrong_model" else "24轴",
        source_kind="ros2",
        robot_id="RP-1",
        files=[],
    )
    events = []

    def add(entry, parents=(), origin="PC-01"):
        events.append(
            core.make_event(
                sn=SN,
                cycle_id=cid,
                row_key=entry["row_key"],
                kind="measurement",
                verdict=entry["row"]["verdict"],
                origin=origin,
                hlc=[10, len(events), origin],
                legacy_record_id=entry["record_id"],
                summary=dict(entry=entry),
                parents=list(parents),
            )
        )
        return events[-1]["event_id"]

    parents = []
    if fault == "prior_failure":
        reject = dict(old, row=dict(old["row"], verdict="不通过"))
        reject["record_id"] = motor.record_id(reject["observed_at"], reject["row"])
        parents.append(add(reject))
    first = add(old, parents)
    add(new, [first], origin="PC-02" if fault == "different_origin" else "PC-01")
    add(params)
    states = core.project(events, cid, robot="RP-1", strict=True)
    if fault == "stale_id":
        events[0]["legacy_record_id"] = "0" * 64
    if fault == "not_direct":
        events[1]["parents"].append(events[-1]["event_id"])
    if fault == "missing_pair":
        tables["robot_result_cache"] = [
            r for r in tables["robot_result_cache"] if r["row_key"] == "SYS-003"
        ]
    cutoff = motor.instant(old["observed_at"]) if fault == "future" else datetime.now(UTC)
    _, checks, _ = motor.inspect_motors(
        SN,
        cid,
        "24轴",
        "RP-1",
        events,
        states,
        {e["row_key"]: e["row"] for e in (new, params)},
        [(tables, manifest)],
        cutoff,
    )
    with pytest.raises(AppError) as exc:
        motor.check_retests(events, states, motor_checks=checks)
    assert exc.value.code == "ledger_stale_pass"
