import importlib.util
from contextlib import closing
from pathlib import Path

import pytest

# The original M3 contract job intentionally uses a desktop older than the ledger.
# When the integration checkout is present, any import or fixture error must fail.
if importlib.util.find_spec("rp1_monitor.ledger_evidence") is None:
    pytest.skip(
        "Requires the desktop source and tests. See docs/ledger-recovery.md",
        allow_module_level=True,
    )

from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.motion_sync import MotionSync
from test_motion_sync import SN, begin, capture

pytest_plugins = ["test_motion_sync"]


def as_station(app, client, workstation):
    from app.core.auth import digest
    from app.services.business_db import query

    with app.state.engine.begin() as conn:
        query(
            conn,
            "UPDATE mfg_sessions SET workstation=:ws WHERE id_hash=:hash",
            ws=workstation,
            hash=digest(client.cookies["rp1_session"]),
        )


def read(client, sn):
    return client.get(ledger.BASE + sn).json()["data"]


class Client:
    base_url = "https://example.invalid"

    def __init__(self, client):
        self.client = client
        self.sent = 0

    def call(self, method, path, *, body=None, payload=None, key=None):
        response = self.client.request(
            method,
            path,
            content=body,
            json=payload,
            headers={"Idempotency-Key": key} if key else {},
        )
        assert response.status_code in (200, 201), response.text[:300]
        self.sent += int(body is not None)
        return response.json()["data"]


def test_recover(request, business_app, system, tmp_path):
    http, app, login = business_app
    login("MFG_OPERATOR")
    as_station(app, http, "A")
    api = Client(http)
    robot, client, a = system
    a.set_model_dof(SN, 24)
    row = begin(client)
    capture(robot, 0, 4)
    robot.record_event({"source": "simulated", "message": "跌倒标记"})
    uid = row["segment_id"]
    MotionSync(a).finish(client, client.seal(uid))
    png = tmp_path / "evidence.png"
    from PIL import Image

    Image.new("RGB", (12, 12)).save(png)
    pic = a.add_attachment(SN, 1, png)
    a.save_light_observation(SN, True)
    a.save_light_observation("OTHER", False)
    state = ledger.sync_backend(a, api, SN)
    result = evidence.sync(a, api, SN, state, "tester")
    assert result["complete"], result
    assert result["counts"]["chart"] == 1
    assert evidence.sync(a, api, SN, ledger.sync_backend(a, api, SN), "tester")["uploaded"] == 0
    assert len(evidence.search(api, "SIM-UNIT")["items"]) == 1
    assert len(evidence.search(api, SN)["items"]) == 1
    login("MFG_OPERATOR")
    as_station(app, http, "B")
    with closing(FactoryStore(tmp_path / "B")) as b:
        evidence.restore(b, api, SN, 1, "second")
        evidence.restore(b, api, SN, 1, "second")
        assert (b.attachments / pic["attachment_id"]).read_bytes() == png.read_bytes()
        assert b.light_observations(SN) == a.light_observations(SN)
        assert not b.light_observations("OTHER")
        assert b.list_segments(SN) == a.list_segments(SN)
        assert b.segment_summary(uid) == a.segment_summary(uid)
        assert b.report_rows(SN)
        report = b.export_test_report(SN, tmp_path / "tmp-report")
        assert report.stat().st_size > 500
        b.save_light_observation(SN, False)
        assert evidence.sync(b, api, SN, ledger.sync_backend(b, api, SN), "second")["complete"]
    with pytest.raises(ValueError, match="已有结果"):
        evidence.restore(a, api, SN, 1, "first")
    assert len(a.light_observations(SN)) == 1
    a = FactoryStore(tmp_path / "empty")
    request.addfinalizer(a.close)
    evidence.restore(a, api, SN, 1, "first")
    assert len(a.light_observations(SN)) == 2
    assert len(a.list_segments(SN)) == 1
    route = evidence.base(SN, 1)
    detail = api.call("GET", route + "/view")
    assert detail["rows"] and len(detail["projects"]) >= 12
    assert any("SYS-010" in x["row_key"] for x in detail["rows"])
    assert not read(http, SN)["submissions"]
    import subprocess

    # The desktop skips automatic ledger capture of simulated machines.
    # Submit an explicit simulated event to test backup/report isolation.
    from datetime import UTC, datetime

    from app.services.ledger_backup import inventory
    from app.services.robot_ledger import render_report

    simulated = dict(
        next(r for r in a.report_rows(SN) if r["row_key"] == "SYS-010"),
        source_kind="simulated",
        robot_id="SIM-UNIT",
        sample_id=SN,
        model_dof=24,
        verdict="待复核",
    )
    ledger.record_entries(
        a,
        SN,
        [
            dict(
                record_id="simulation",
                row=simulated,
                row_key="SYS-010",
                observed_at=datetime.now(UTC).isoformat(),
            )
        ],
        origin="A",
        operator="",
    )
    state = ledger.sync_backend(a, api, SN)
    backup = evidence.sync(a, api, SN, state, "first")
    receipt = ledger.final_submit(
        a,
        api,
        SN,
        acknowledged=[x["row_key"] for x in state["readiness"]["pending"]],
        note="仅模拟测试",
        tester="张三",
        uploader="李四",
        backup=backup,
        expected=ledger.review_basis(state),
        owner="first",
    )
    rid = receipt["report_id"]
    a.save_light_observation(SN, True)
    assert evidence.sync(a, api, SN, ledger.sync_backend(a, api, SN), "first")["complete"]
    with app.state.engine.begin() as conn:
        assert len(inventory(conn, SN + "#1", rid)) < len(inventory(conn, SN + "#1"))
        render_report(conn, rid)
    pdf = http.get(ledger.BASE + SN + "/reports/" + rid + ".pdf")
    assert pdf.content.startswith(b"%PDF")
    text = subprocess.check_output(["pdftotext", "-", "-"], input=pdf.content).decode()
    assert "模拟数据" in text and "未测试" in text and "跌倒标记" not in text
    import json
    from io import BytesIO
    from zipfile import ZipFile

    trace = http.get(ledger.BASE + SN + "/reports/" + rid + "/trace.zip")
    assert trace.status_code == 200
    with ZipFile(BytesIO(trace.content)) as bundle:
        assert bundle.read("report/original.pdf") == pdf.content
        files = json.loads(bundle.read("index.json"))["files"]
        attachment = next(f for f in files if f["original_name"] == "evidence.png")
        assert bundle.read(attachment["path"]) == png.read_bytes()
        assert {"chart", "segment", "attachment", "facts"}.issubset({f["kind"] for f in files})
        assert any(
            "walking" in bundle.read(f["path"]).decode() for f in files if f["kind"] == "chart"
        )
    login("MFG_VIEWER")
    assert http.get(route + "/view").status_code == 200
    assert http.get(route).status_code == 403
    assert http.post(route + "/missing", json=[]).status_code == 403
    login("MFG_ADMIN")
    assert (
        http.post(
            ledger.BASE + SN + "/cycles", json={"reason": "新轮测试", "model": "24轴"}
        ).status_code
        == 201
    )
    assert [r["n"] for r in evidence.search(api, SN)["items"]] == [2, 1]
    with closing(FactoryStore(tmp_path / "C")) as c:
        result = evidence.restore(c, api, SN, 1, "third")
        assert Path(result["history_report"]).is_file()
        assert not c.list_segments(SN)


def test_resume(business_app, system, tmp_path):

    http, app, login = business_app
    login("MFG_OPERATOR")
    as_station(app, http, "AA")
    api = Client(http)
    _, _, a = system
    a.set_model_dof(SN, 24)
    png = tmp_path / "large"
    png.write_bytes(b"a" * evidence.BLOCK + b"b" * evidence.BLOCK + b"end")
    f = a.add_attachment(SN, 1, png)
    state = ledger.sync_backend(a, api, SN)
    original = api.call

    def drop(method, path, **kw):
        if "/blocks/" in path and api.sent >= 1:
            raise ConnectionError
        return original(method, path, **kw)

    api.call = drop
    with pytest.raises(ConnectionError):
        evidence.sync(a, api, SN, state, "tester")
    api.call = original
    assert not evidence.search(api, SN)["items"]
    recovered = evidence.sync(a, api, SN, state, "tester")
    assert recovered["complete"] and recovered["reused"] == 1
    (a.attachments / f["attachment_id"]).unlink()
    incomplete = evidence.sync(a, api, SN, state, "tester")
    assert not incomplete["complete"] and "附件" in str(incomplete["missing"])
    with closing(FactoryStore(tmp_path / "B")) as b:
        evidence.restore(b, api, SN, 1, "second")
        assert (b.attachments / f["attachment_id"]).read_bytes() == png.read_bytes()
    route = evidence.base(SN, 1)
    assert http.post(route + "/blocks/" + "a" * 64, content=b"wrong").status_code == 422
    assert http.get(evidence.base("OTHER", 1) + "/files/" + f["sha256"] + "/0").status_code == 404


def test_active_cache_is_not_a_result(business_app, system, tmp_path):
    http, app, login = business_app
    login("MFG_OPERATOR")
    as_station(app, http, "A")
    api = Client(http)
    robot, client, a = system
    a.set_model_dof(SN, 24)
    row = begin(client)
    capture(robot, 0, 4)
    MotionSync(a).poll(client, client.list_segments(), SN)
    state = ledger.sync_backend(a, api, SN)
    result = evidence.sync(a, api, SN, state, "first")
    assert not result["complete"] and result["counts"]["partial"] == 1
    with closing(FactoryStore(tmp_path / "B")) as b:
        notes = evidence.restore(b, api, SN, 1, "second")["recovery_notes"]
        assert notes and not b.list_segments(SN)
        with MotionSync(b).database() as db:
            assert MotionSync.offsets(db, row["segment_id"])["motion"] == 4
        MotionSync(a).finish(client, client.seal(row["segment_id"]))
        assert evidence.sync(a, api, SN, ledger.sync_backend(a, api, SN), "first")["complete"]
        evidence.restore(b, api, SN, 1, "second")
        assert len(b.list_segments(SN)) == 1
        assert not MotionSync(b).pending()


def test_independent_desktops_and_multiple_sn(business_app, tmp_path):
    http, app, login = business_app
    login("MFG_OPERATOR")
    api = Client(http)
    for name in ("A", "B"):
        as_station(app, http, name)
        with closing(FactoryStore(tmp_path / name)) as store:
            store.set_model_dof(SN, 24)
            store.manual_preview = (SN, "16F-29", "ros2")
            if name == "A":
                store.save_light_observation(SN, True)
            else:
                store.save_calibration_confirmation(SN, True)
            ledger.record_local(store, SN)
            assert evidence.sync(store, api, SN, ledger.sync_backend(store, api, SN), name)[
                "complete"
            ]
    with closing(FactoryStore(tmp_path / "C")) as dest:
        evidence.restore(dest, api, SN, 1, "third")
        assert len(dest.light_observations(SN)) == 1
        assert len(dest.calibration_confirmations(SN)) == 1
        evidence.restore(dest, api, SN, 1, "third")
        assert len(dest.light_observations(SN)) == 1
        assert len(dest.calibration_confirmations(SN)) == 1
        second = "RP1-OTHER"
        dest.manual_preview = (second, "16F-29", "ros2")
        dest.save_light_observation(second, True)
        evidence.sync(dest, api, second, ledger.sync_backend(dest, api, second), "third")
        assert {r["sn"] for r in evidence.search(api, "16F-29")["items"]} == {
            SN,
            second,
        }


def test_collect_prior_sealed_files_and_ignore_other_samples(system):
    robot, client, a = system
    ledger.ensure(a)
    for mode in ("standing", "walking", "running", "stunt"):
        row = begin(client, mode)
        capture(robot, 0, 3)
        client.seal(row["segment_id"])
    target = ("http://localhost", "SIM-UNIT", "simulated")
    assert not evidence.collect_robot(a, "OTHER", target, factory=lambda _: client)
    assert not a.list_segments(SN)
    assert not evidence.collect_robot(a, SN, target, factory=lambda _: client)
    assert {s["test_type"] for s in a.list_segments(SN)} == {
        "standing",
        "walking",
        "running",
        "stunt",
    }


def test_corruption_isolation_cycle_and_unverified_rows(
    business_app, system, tmp_path, monkeypatch
):
    from app.config import settings

    http, _, login = business_app
    login("MFG_OPERATOR")
    api = Client(http)
    robot, client, a = system
    segment = begin(client, "standing")
    capture(robot, 0, 3)
    MotionSync(a).finish(client, client.seal(segment["segment_id"]))
    a.set_model_dof(SN, 24)
    state = ledger.sync_backend(a, api, SN)
    assert evidence.sync(a, api, SN, state, "first")["complete"]
    route = evidence.base(SN, 1)
    m = api.call("GET", route)["items"][0]["manifest"]
    assert http.post(route, json={**m, "cycle_id": SN + "#2"}).status_code == 409
    assert http.post(route, json={**m, "robot_id": "NOT-THIS-ROBOT"}).status_code == 409
    assert (
        http.post(
            route, json={**m, "files": [f for f in m["files"] if f["kind"] == "facts"]}
        ).status_code
        == 422
    )
    assert http.post(route, json={**m, "model": "28轴"}).status_code == 409
    monkeypatch.setenv("MFG_ACCEPT_SIMULATED", "false")
    settings.cache_clear()
    try:
        assert http.post(route, json=m).status_code == 422
    finally:
        monkeypatch.setenv("MFG_ACCEPT_SIMULATED", "true")
        settings.cache_clear()
    original = api.call

    def damaged(method, path, **kw):
        data = original(method, path, **kw)
        if "/files/" in path:
            data["data"] = "AAAA"
        return data

    api.call = damaged
    with closing(FactoryStore(tmp_path / "restore")) as other:
        other.save_light_observation(SN, True)
        with pytest.raises(ValueError, match="校验失败"):
            evidence.restore(other, api, SN, 1, "tester")
        assert not other.list_segments(SN) and len(other.light_observations(SN)) == 1
        api.call = original
        with pytest.raises(ValueError, match="已有结果"):
            evidence.restore(other, api, SN, 1, "tester")
        assert not other.list_segments(SN) and len(other.light_observations(SN)) == 1
    with closing(FactoryStore(tmp_path / "fresh")) as fresh:
        evidence.restore(fresh, api, SN, 1, "tester")
        assert len(fresh.list_segments(SN)) == 1 and not fresh.light_observations(SN)


def test_native_ledger_actions_use_only_the_selected_sample(business_app, tmp_path):
    from rp1_monitor.platform_workspace import NativePlatformService

    http, app, login = business_app
    for station in ("A", "B"):
        owner = login("MFG_OPERATOR")
        as_station(app, http, station)
        svc = NativePlatformService(tmp_path / ("client-" + station))
        svc.workstation_type = "MFG"

        class Session(Client):
            system = "MFG"

            def session(self, owner=owner):
                return {
                    "system": "MFG",
                    "authenticated": True,
                    "generation": 1,
                    "can_submit_factory": True,
                    "user": {"id": owner, "role": "MFG_OPERATOR"},
                }

            def cancel_current_request(self):
                pass

            def clear(self):
                pass

        svc.client = Session(http)
        try:
            if station == "A":
                with closing(svc._records_store()) as store:
                    store.manual_preview = (SN, "16F-29", "ros2")
                    store.save_light_observation(SN, True)
                    store.save_light_observation("OTHER", False)
                result = svc.operation("ledger_sync", {"sn": SN})["ledger"]
                assert result["backup"]["complete"], result["backup"]
            else:
                candidates = svc.operation("ledger_find", {"term": "16F-29"})["items"]
                assert len(candidates) == 1 and candidates[0]["sn"] == SN
                result = svc.operation("ledger_recover", {"sn": SN, "n": 1})["ledger"]
                assert result["recovered"] >= 1 and result["unsent"] == 0
                with closing(svc._records_store()) as store:
                    assert store.light_observations(SN) and not store.light_observations("OTHER")
                    assert store.sn_domain(SN)["locked"]
                    store.save_calibration_confirmation(SN, True)
                synced = svc.operation("ledger_sync", {"sn": SN})["ledger"]
                assert synced["backup"]["complete"]
                assert not read(http, SN)["submissions"]
        finally:
            svc.close()


@pytest.mark.skipif(
    importlib.util.find_spec("rp1_monitor.controller_review") is None,
    reason="Requires desktop with controller confirmation",
)
def test_one_click_restore_after_controller_change_and_local_retest(
    business_app, tmp_path, monkeypatch
):
    """Run the native merge against PostgreSQL. The only simulated transport is the robot."""
    from rp1_monitor.platform_workspace import NativePlatformService
    from test_motion_report_template import imported

    http, app, login = business_app
    owner = login("MFG_OPERATOR")
    as_station(app, http, "PC-MERGE")
    http.headers["X-RP1-Client-Version"] = "0.4.6+20261224.4"
    api = Client(http)
    sn, robot = "SIM-REPORT", "SIM-PRINT"
    header = dict(
        sn=sn, robot_id=robot, hw_fingerprint="original", os_instance_id="os1", archive_id="archive"
    )
    with closing(FactoryStore(tmp_path / "first")) as old:
        old.set_model_dof(sn, 28)
        ledger.ensure(old)
        ledger._remember_archive(old, robot, sn, dict(header=dict(header), **header))
        imported(old, tmp_path, "walking", summary=True, source_kind="ros2")
        ledger.record_local(old, sn)
        state = ledger.sync_backend(old, api, sn, owner=owner)
        assert evidence.sync(old, api, sn, state, owner)["complete"]
    with closing(FactoryStore(tmp_path / "next")) as desk:
        desk.set_model_dof(sn, 28)
        imported(desk, tmp_path, "walking", summary=True, source_kind="ros2", start_offset=3600)
    live = dict(header=header, installed_sn=sn, **header)
    live.update(hw_fingerprint="current", os_instance_id="os2")

    def exchange(context, body):
        assert context["robot_id"] == robot
        if body["op"] == "bind":
            assert body["expected_hw_fingerprint"] == live["hw_fingerprint"]
            header.update(hw_fingerprint="current", os_instance_id="os2")
        else:
            assert body["op"] == "read"
        return live

    monkeypatch.setattr(ledger, "station_ledger", exchange)
    svc = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "next")
    monkeypatch.setattr(svc, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(svc, "_require", lambda _: owner)
    svc.client = api
    try:
        request = dict(sn=sn, live_controller=dict(robot_id=robot))
        prompt = svc._ledger("ledger_sync", request)["identity_check"]
        assert read(http, sn)["event_count"] == 2
        confirm = dict(
            mode="controller_replaced", reason="已核对铭牌和受影响测试", token=prompt["token"]
        )
        result = svc._ledger("ledger_sync", dict(request, controller_confirmation=confirm))[
            "ledger"
        ]
        assert result["backup"]["complete"] and result["backup"]["counts"]["segment"] == 2
        assert result["transfer"]["segments"] == 1 and result["transfer"]["uploaded"] == 2
        # A confirmed controller replacement alone proves no image version change.
        assert result["reimage_instance"] and not result["retest"]
        assert not result.get("reimage_blocker")
        again = svc._ledger("ledger_sync", request)["ledger"]
        assert again["transfer"] == dict(pulled=0, uploaded=0, segments=0)
        data = read(http, sn)
        assert data["event_count"] == 4 and not data["submissions"]
        with app.state.engine.connect() as conn:
            assert not conn.exec_driver_sql("SELECT count(*) FROM mfg_outbox").scalar()
    finally:
        svc.client = None
        svc.close()
