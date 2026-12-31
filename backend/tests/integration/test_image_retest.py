"""End-to-end checks using a private PostgreSQL schema and the actual PC exporter."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.services import image_retest as policy
from app.services import robot_ledger as ledger
from receipt_fixture import motor_body
from test_unified import BASE, SN, board, ledger_evidence, ledger_sync, send
from test_unified import desk as desk  # noqa: F401
from test_wireless_contract import ENV, ROBOT, raw
from test_wireless_contract import with_image as with_image  # noqa: F401


def env(v):
    fields = dict(ENV["image"], VERSION=v, REVISION=v)
    return dict(image=fields, runtime=fields.copy())


def add_read(at, version):
    return dict(
        sn=SN,
        robot_id=ROBOT,
        source_kind="ros2",
        environment=env(version),
        at=at,
        cycle_id=SN + "#1",
    )


@pytest.mark.parametrize(
    "change",
    [
        "same",
        "build",
        "upgrade",
        "numeric",
        "decrease",
        "single",
        "missing",
        "mismatch",
        "simulated",
        "foreign",
        "sn",
        "duplicate",
        "clock",
        "different_cycle",
        "wrong_reading_cycle",
        "missing_time",
        "non_dictionary",
    ],
)
def test_only_confirmed_upgrades_affect_measurements(change):
    from rp1_monitor import image_retest as pc

    t1 = "2026-01-01T00:00:00Z"
    t2 = "2026-01-03T00:00:00Z"
    t3 = "2026-01-05T00:00:00Z"
    a = add_read(t1, "26.11.0-trunk-2.0.5")
    b = add_read(
        t2,
        {
            "same": "2.0.5",
            "build": "27.02.4-trunk-2.0.5",
            "decrease": "2.0.3",
            "numeric": "2.0.10",
        }.get(change, "2.0.6"),
    )
    if change == "missing":
        b["environment"] = {}
    if change == "mismatch":
        b["environment"]["runtime"] = a["environment"]["image"]
    if change == "duplicate":
        b["environment"]["image"]["duplicate"] = True
    if change == "clock":
        b["at"] = "2026-01-03T00:00:00"
    if change == "simulated":
        b["source_kind"] = "simulated"
    if change == "foreign":
        b["robot_id"] = "other"
    if change == "sn":
        b["sn"] = "other"
    if change == "wrong_reading_cycle":
        b["cycle_id"] = SN + "#2"
    if change == "missing_time":
        b.pop("at")
    if change == "non_dictionary":
        b = None
    readings = [b] if change == "single" else [b, a, b]
    opened = pc.utc(t2) if change == "different_cycle" else None
    doc = dict(sn=SN, cycle_id=SN + "#1", tables={}, image_readings=readings)
    for module in (pc, policy):
        result = module.evaluate(
            SN, ROBOT, [doc, doc], None, module.utc(t1), opened=opened, cutoff=module.utc(t3)
        )
        if change in ("upgrade", "numeric"):
            assert result["required"] == ["SYS-001", "SYS-004"]
            assert result["previous"] == "2.0.5"
            readings.insert(0, dict(b, at=t3))
            verified = module.evaluate(
                SN, ROBOT, [doc], None, module.utc(t2), cutoff=module.utc(t3)
            )
            assert verified["since"] == result["since"] and verified["required"] == ["SYS-001"]
        else:
            assert result is None


def test_upgrade_keeps_uploads_and_only_retests_board_and_parameters(with_image, desk, tmp_path):
    from rp1_monitor import reimage

    http, app, api, store, uid, _, _, body = desk
    current = env("2.0.6")
    assert reimage.observe(store, SN, ROBOT, current)
    assert not reimage.observe(store, SN, ROBOT, current)
    assert not reimage.observe(store, SN, ROBOT, {})
    assert not reimage.observe(store, SN, "other", env("2.0.7"))

    def sync_and_submit(expected):
        ledger_sync.record_local(store, SN)
        state = ledger_sync.sync_backend(store, api, SN, owner=uid)
        assert state["retest"] == expected, state.get("reimage_notice")
        assert not state["problems"] and not state["unsent"]
        backup = ledger_evidence.sync(store, api, SN, state, uid)
        assert backup["complete"] and backup["fingerprint"]
        body.update({k: state[k] for k in ("event_count", "basis_digest", "identity_digest")})
        body.update(
            backup_fingerprint=backup["fingerprint"],
            acknowledged_rows=[r["row_key"] for r in state["readiness"]["pending"]],
        )
        reply = send(http, body)
        if expected:
            assert reply.status_code == 409, reply.text[:300]
            error = reply.json()["error"]
            assert error["code"] == "ledger_reimage_required", error
            assert all(k.split()[0] in error["message"] for k in expected)
            assert "SYS-014" not in error["message"]
            with app.state.engine.connect() as conn:
                assert (
                    conn.exec_driver_sql("select count(*) from mfg_ledger_submissions").scalar()
                    == 0
                )
        else:
            assert reply.status_code == 201, reply.text[:300]
            assert reply.json()["data"]["archive_status"] == "PENDING"

    sync_and_submit(["SYS-001 基础自检", "SYS-004 电机参数"])

    def capture():
        reports = board.reports()
        reports["RP002"]["factory_observations"] = dict(environment=current)
        for item in reports.values():
            item["created_at"] = datetime.now(UTC).isoformat()
        board.capture(store, reports, str(uuid4()))
        store.save_report_edits(
            SN, [board.decision(board.rows(store)["SYS-001"])], station_id="PC-01"
        )

    capture()
    sync_and_submit(["SYS-004 电机参数"])
    receipt = motor_body(SN, 24)
    receipt["result"]["observed_at"] = datetime.now(UTC).isoformat()
    path = tmp_path / (str(uuid4()) + "-" + receipt["request"]["request_id"] + ".json")
    path.write_text(json.dumps(receipt))
    store.add_attachment(SN, 1, path)
    row = next(r for r in store.report_rows(SN) if r["row_key"] == "SYS-004")
    store.save_report_edits(SN, [board.decision(row)], station_id="PC-01")
    capture()
    sync_and_submit([])


def test_same_image_keeps_history_and_never_forces_board_or_wifi(with_image, desk):
    http, app, api, store, uid, *_ = desk
    account = dict(
        robot_id=ROBOT, hw_fingerprint="mainboard", archive_id="arc1", os_instance_id="first"
    )
    assert http.post(BASE + "/identity", json=account).is_success
    store.save_wifi(raw())
    archive = dict(account, archive_id="arc2", os_instance_id="second")
    ledger_sync._remember_archive(store, ROBOT, SN, dict(archive, header=archive))
    state = ledger_sync.sync_backend(store, api, SN, owner=uid)
    assert not state["retest"] and "reimage_blocker" not in state
    assert state["reimage_instance"] == ledger.core.instance_tag(SN, archive)
    assert (
        http.post(BASE + "/identity", json=dict(account, expected_archive_id="arc2")).status_code
        == 409
    )
    assert http.get(BASE).json()["data"]["reimage_instance"] is None
    backup = ledger_evidence.sync(store, api, SN, state, uid)
    receipt = ledger_sync.final_submit(
        store,
        api,
        SN,
        acknowledged=[r["row_key"] for r in state["readiness"]["pending"]],
        tester="张三",
        uploader="李四",
        backup=backup,
        expected=ledger_sync.review_basis(state),
        owner=uid,
    )
    assert len(receipt["report_rows"]) == len(ledger.PROJECT_ROWS)
    assert receipt["wireless_links"]["SYS-014"]["verdict"] == "通过"
    assert receipt["wireless_links"]["SYS-015"]["reason"]
    assert not ledger_sync.sync_backend(store, api, SN, owner=uid)["retest"]
