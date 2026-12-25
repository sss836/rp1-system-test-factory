"""Read-only hand plots using the desktop's synthetic raw CAN capture."""

import importlib.util
import json
import subprocess
from copy import deepcopy
from hashlib import sha256

import pytest
from app.services import hand_charts, ledger_backup, results, robot_ledger

if importlib.util.find_spec("test_hand_qualification") is None:
    pytest.skip("Requires the desktop replay tests", allow_module_level=True)

from rp1_monitor import ledger_evidence, ledger_sync
from test_dexhand import replay
from test_unified import BASE, SN
from test_unified import desk as desk


def test_plot_refuses_to_bridge_gaps_and_unmapped_positions():
    raw = replay()
    info = hand_charts._chart(raw)
    assert info["continuous"] and len(info["axes"]) == 6
    assert all(a["travel"] >= a["limit"] for a in info["axes"])
    raw["samples"][2][2][:3] = [20000, 20001, 19999]
    info = hand_charts._chart(raw)
    assert info["samples"][2][2][:3] == [None, 0, 10000]
    assert info["axes"][0]["travel"] is None
    assert raw["samples"][2][2][0] == 20000
    assert all(a["travel"] is None for a in hand_charts._chart(replay(gap=True))["axes"])
    raw["samples"][5][0] = 0
    with pytest.raises(ValueError):
        hand_charts._chart(raw)


def test_repeated_snapshots_do_not_hide_hash_or_identity_mismatches():
    raw = replay()
    meta = dict(
        id="a",
        robot_id="RP-1",
        side="left",
        source_kind="ros2",
        started_at=raw["started_at"],
        ended_at=raw["ended_at"],
        bus="can0",
        verdict="通过",
        reason="成功",
    )
    row = dict(
        meta,
        row_key="SYS-013/left",
        source_kind="socketcan",
        sample_id=SN,
        model_dof=28,
        actual_result="成功",
    )

    def doc():
        text = json.dumps(raw)
        return dict(
            dexhand_checks=[dict(meta, sn=SN, summary=json.dumps(meta), capture=text)],
            dexhand_capture_hashes=[dict(capture_id="a", sha256=sha256(text.encode()).hexdigest())],
        )

    def view(*docs):
        return hand_charts.charts({row["row_key"]: row}, SN, "RP-1", docs)[0]

    first = doc()
    assert "axes" in view(first, first)
    raw["position_frames"] += 1
    assert "issue" in view(first, doc())
    first["dexhand_capture_hashes"].clear()
    assert "issue" in view(first)
    wrong = doc()
    wrong["dexhand_checks"][0]["sn"] = "OTHER"
    assert "issue" in view(wrong)
    row["ended_at"] = "2026-12-11T01:00:00Z"
    assert "issue" in view(doc())


@pytest.mark.parametrize("desk", [28], indirect=True)
def test_plots_follow_effective_hands_and_pin_the_original_submission(desk):
    http, app, api, store, uid, *_ = desk
    assert http.post(BASE + "/identity", json={"robot_id": "RP-1", "archive_id": "arc"}).is_success

    def sync():
        ledger_sync.record_local(store, SN)
        state = ledger_sync.sync_backend(store, api, SN, owner=uid)
        backup = ledger_evidence.sync(store, api, SN, state, uid)
        assert backup["complete"]
        return state, backup

    for side in ("left", "right"):
        store.save_dexhand(SN, "RP-1", "ros2", replay(side))
    state, backup = sync()
    with app.state.engine.begin() as conn:
        plots = ledger_backup.details(conn, SN, 1)["hand_charts"]
        assert [p["side"] for p in plots] == ["left", "right"]
        assert all(len(p.get("samples", [])) > 150 for p in plots), plots
        cid = ledger_backup.scope(SN, 1)
        events = robot_ledger.events_for(conn, cid)
        snapshots = ledger_backup.inventory(conn, cid)
        context = robot_ledger.projection_context(conn, robot_ledger.cycle_row(conn, cid), events)
        states = robot_ledger.core.effective_for_report(
            robot_ledger.core.project(events, cid, **context)
        )

        def view(snaps, robot="RP-1"):
            return hand_charts.read_charts(conn, SN, cid, states, events, snaps, robot)

        assert all("issue" in p for p in view([]))
        assert all("issue" in p for p in view(snapshots, "RP-2"))
        bad = deepcopy(snapshots)
        bad[0]["fingerprint"] = "0" * 64
        assert all("issue" in p for p in view(bad))
    reply = ledger_sync.final_submit(
        store,
        api,
        SN,
        acknowledged=[i["row_key"] for i in state["readiness"]["pending"]],
        tester="张三",
        uploader="李四",
        owner=uid,
        expected=ledger_sync.review_basis(state),
        backup=backup,
    )
    store.save_dexhand(SN, "RP-1", "ros2", replay("left", stopped_axis=3))
    sync()
    with app.state.engine.begin() as conn:
        current = ledger_backup.details(conn, SN, 1)["hand_charts"]
        assert current[0]["verdict"] == "不通过" and current[0]["axes"][3]["travel"] == 0
        assert current[1] == plots[1]
        robot_ledger.render_report(conn, reply["report_id"])
        assert results.detail(conn, reply["archive_id"])["hand_charts"] == plots
    pdf = http.get(BASE + "/reports/" + reply["report_id"] + ".pdf")
    body = subprocess.check_output(["pdftotext", "-layout", "-", "-"], input=pdf.content).decode()
    assert "左手六轴轨迹" in body and "右手六轴轨迹" in body
    for p in plots:
        assert p["sha256"] in body


@pytest.mark.parametrize("desk", [28], indirect=True)
def test_hand_installation_scope_reflash_freeze_and_policy(desk, business_app):
    import uuid

    from test_hand_qualification import example_device, qualified

    http, app, api, store, uid, *_ = desk
    assert http.post(BASE + "/identity", json={"robot_id": "RP-1", "archive_id": "arc"}).is_success

    def registration(side, operation="bind", previous=None):
        return dict(
            id=str(uuid.uuid4()),
            side=side,
            reason="隔离验收",
            operation=operation,
            robot_id="RP-1",
            serial=example_device(side)["serial"],
            version=122,
            hardware="H6E001",
            previous=previous,
        )

    def post(data):
        return http.post(BASE + "/hands/installations", json=data)

    left = registration("left")
    right = registration("right")
    assert post(left).status_code == 403
    uid = business_app[2]("MFG_ADMIN")
    for record in [left, right]:
        assert post(record).is_success
        assert post(record).is_success
        assert post(dict(record, reason="变更内容")).status_code == 409
    rule = dict(
        id=str(uuid.uuid4()),
        side="left",
        prefix=SN,
        target=122,
        allowed=[122],
        reason="工装批准",
        hardware="H6E001",
        filename="DH116SL-CANFD-APP-H6E001-V1.22.upd",
        sha256="1" * 64,
        size=278528,
    )
    assert http.post(BASE + "/hands/rules", json=dict(rule, side="right")).status_code == 422
    assert http.post(BASE + "/hands/rules", json=rule).is_success

    def sync():
        ledger_sync.record_local(store, SN)
        s = ledger_sync.sync_backend(store, api, SN, owner=uid)
        b = ledger_evidence.sync(store, api, SN, s, uid)
        assert b["complete"]
        return s, b

    def measured(rec):
        return store.save_dexhand(SN, "RP-1", "ros2", qualified(SN, rec["side"], rec["id"]))

    for rec in [left, right]:
        assert measured(rec)["verdict"] == "通过"
    s, b = sync()

    def submit():
        return ledger_sync.final_submit(
            store,
            api,
            SN,
            acknowledged=[r["row_key"] for r in s["readiness"]["pending"]],
            tester="张三",
            uploader="李四",
            owner=uid,
            expected=ledger_sync.review_basis(s),
            backup=b,
        )

    assert not s["hand_issues"]
    assert len(s["hand_policy"]["installations"]) == 2
    next_left = registration("left", "reflash", left["id"])
    assert post(next_left).is_success
    with pytest.raises(ledger_sync.LedgerSyncError):
        submit()
    reviewed = ledger_sync.sync_backend(store, api, SN, owner=uid)
    assert reviewed["hand_issues"] and all("左手" in v for v in reviewed["hand_issues"])
    assert post(registration("left", "reflash", left["id"])).status_code == 409
    assert measured(next_left)["verdict"] == "通过"
    s, b = sync()
    assert not s["hand_issues"]
    result = submit()
    with app.state.engine.begin() as conn:
        robot_ledger.render_report(conn, result["report_id"])
        ctx = robot_ledger.report_context(conn, result["report_id"])
        assert "V1.22" in robot_ledger.report_card(ctx)["hands"]
        charts = results.detail(conn, result["archive_id"])["hand_charts"]
        assert [v["installation"] for v in charts] == [next_left["id"], right["id"]]
        assert all(
            v["verified"] and v["health"]["successful"] == 300 and v["signals"] for v in charts
        )
    pdf = http.get(BASE + "/reports/" + result["report_id"] + ".pdf")
    content = subprocess.check_output(
        ["pdftotext", "-layout", "-", "-"], input=pdf.content
    ).decode()
    assert "左手通信与反馈" in content and "右手通信与反馈" in content and "V1.22" in content
    assert left["serial"] in content and next_left["id"] in content


@pytest.mark.parametrize("desk", [28], indirect=True)
def test_auto_replacement_and_first_read_need_no_manual_registration(desk, business_app):
    from uuid import uuid4

    from rp1_monitor import dexhand_proof as proof
    from test_backup import as_station
    from test_hand_qualification import example_device, qualified

    http, app, api, store, uid, *_ = desk
    assert http.post(BASE + "/identity", json={"robot_id": "RP-1", "archive_id": "arc"}).is_success
    business_app[2]("MFG_ADMIN")
    previous = dict(
        id=str(uuid4()),
        side="left",
        reason="历史安装",
        operation="bind",
        robot_id="RP-1",
        serial="A" + example_device()["serial"][1:],
        version=122,
        hardware="H6E001",
        previous=None,
    )
    assert http.post(BASE + "/hands/installations", json=previous).is_success
    uid = business_app[2]("MFG_OPERATOR")
    as_station(app, http, "PC-01")
    policy = ledger_sync.sync_backend(store, api, SN, owner=uid)["hand_policy"]
    for side in ("left", "right"):
        raw = qualified(SN, side)
        raw.update(proof.association(policy, side, raw["device"]))
        if side == "left":
            raw["previous_serial"] = previous["serial"]
        assert store.save_dexhand(SN, "RP-1", "ros2", raw)["verdict"] == "通过"
    ledger_sync.record_local(store, SN)
    s = ledger_sync.sync_backend(store, api, SN, owner=uid)
    b = ledger_evidence.sync(store, api, SN, s, uid)
    assert b["complete"] and not s["hand_issues"]
    assert s["hand_policy"] == policy
    reply = ledger_sync.final_submit(
        store,
        api,
        SN,
        acknowledged=[r["row_key"] for r in s["readiness"]["pending"]],
        tester="张三",
        uploader="李四",
        owner=uid,
        expected=ledger_sync.review_basis(s),
        backup=b,
    )
    with app.state.engine.begin() as conn:
        plots = results.detail(conn, reply["archive_id"])["hand_charts"]
        assert [p["device"] for p in plots] == [example_device(side) for side in ("left", "right")]
        assert all(p["verified"] and p["installation"] is None for p in plots)
