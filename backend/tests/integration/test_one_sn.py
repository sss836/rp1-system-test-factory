"""Native station + robot archive + disposable Postgres. No physical devices or notifications."""

import importlib.util
from contextlib import closing

import pytest

if importlib.util.find_spec("rp1_monitor.sn_correction") is None:
    pytest.skip("Requires the one-SN desktop checkout", allow_module_level=True)

from rp1_monitor import collector_runtime as rt
from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.platform_workspace import NativePlatformService
from test_backup import Client, as_station, read
from test_ledger_sync import entry
from test_motion_report_template import imported


@pytest.mark.parametrize(
    "change", [None, "os_reimaged", "fingerprint_changed", "controller_replaced"]
)
def test_merge_station_robot_and_official_then_restore(business_app, tmp_path, monkeypatch, change):
    http, app, login = business_app
    owner = login("MFG_OPERATOR")
    as_station(app, http, "PC-MERGE")
    api = Client(http)
    target, source, robot = "RP-FIRST", "SIM-REPORT", "SIM-PRINT"
    context = dict(robot_id=robot, relay_url="http://127.0.0.1:18000", generation=1)
    home = tmp_path / "robot"
    root = home / rt.MANAGED
    release = "f" * 32
    (root / "releases" / release).mkdir(parents=True)
    rt._write(root / rt.MARKER, dict(product=rt.PRODUCT, schema=1, robot_id=robot))
    rt._write(
        root / "installation.json",
        dict(release=release, version="0.4.5", robot_id=robot, sample_sn=source),
    )
    monkeypatch.setattr(rt, "_fingerprints", lambda: ("os1", "hw"))
    monkeypatch.setattr(rt, "_inactive", lambda _: None)
    monkeypatch.setattr(evidence, "collect_robot", lambda *_: [])

    def exchange(ctx, body):
        return rt.main(dict(body, action="factory-ledger", robot_id=robot), _home=home)

    monkeypatch.setattr(ledger, "station_ledger", exchange)
    header = exchange(context, dict(op="bind", sn=source, expected_archive_id=None))["header"]

    def make(sn, key, verdict, day):
        e = entry(key, "rec-" + key + day, verdict, "2026-12-" + day + "T00:00:00+08:00")
        e["row"].update(sample_id=sn, robot_id=robot)
        return ledger.from_v1(e, sn + "#1")

    old = make(target, "SYS-003", "通过", "01")
    new = make(source, "SYS-003", "不通过", "02")
    from rp1_monitor import wifi_archive

    wifi = dict(
        sn=source,
        robot_id=robot,
        source_kind="ros2",
        report_id=None,
        measurement_id="a" * 64,
        code="SYS-014",
        saved="2026-12-22T18:04:33.321000+08:00",
        status="已测量",
        restored=True,
        image=dict(uuid="c7bf2867-26de-4a79-9fa1-619f5942f808", version="2.0.5", build=""),
        gateway=dict(sent=100, received=99),
    )
    wifi["verdict"] = wifi_archive.verdict(wifi)
    wifi["sha256"] = wifi_archive.digest(wifi)
    exchange(
        context,
        dict(op="wireless", sn=source, expected_archive_id=header["archive_id"], events=[wifi]),
    )
    exchange(
        context,
        dict(op="append", sn=source, expected_archive_id=header["archive_id"], events=[new]),
    )
    with closing(FactoryStore(tmp_path / "official")) as first:
        ledger.ensure(first)
        first.set_model_dof(target, 28)
        ledger._remember_archive(
            first,
            robot,
            target,
            dict(header=dict(header, sn=target, archive_id="initial"), **header),
        )
        ledger.save_events(first, [old], created_here=True)
        ledger.sync_backend(first, api, target, owner=owner)
    assert (
        http.post(
            ledger.BASE + source + "/identity",
            json=dict(
                robot_id=robot, hw_fingerprint="else", os_instance_id="other", archive_id="xx"
            ),
        ).status_code
        == 409
    )
    with closing(FactoryStore(tmp_path / "desk")) as desk:
        desk.set_model_dof(source, 28)
        imported(desk, tmp_path, "walking", summary=True, source_kind="ros2")
        segment = desk.list_segments(source)[0]
    if change:
        monkeypatch.setattr(
            rt, "_fingerprints", lambda: ("os2", "hw" if change == "os_reimaged" else "hw2")
        )
    svc = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "desk")
    monkeypatch.setattr(svc, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(svc, "_require", lambda _: owner)
    svc.client = api
    try:
        args = dict(
            sn=source, live_controller=context, observer=[context["relay_url"], robot, "ros2"]
        )
        check = svc._ledger("ledger_sync", args)["identity_check"]
        assert check["primary"] == target and check["source"] == source
        assert not read(http, source)["events"]
        confirmation = dict(
            mode="sn_correction", reason="铭牌更正", nameplate=target, token=check["token"]
        )
        assert check["os_changed"] == check["header_changed"] == bool(change)
        if change:
            with pytest.raises(Exception, match="ledger_identity_stale"):
                svc._ledger("ledger_sync", dict(args, controller_confirmation=confirmation))
            assert not read(http, target).get("corrected_sources")
            confirmation.update(archive_checked=True, identity_change=change)
        with pytest.raises(Exception, match="变化|stale|核对"):
            svc._ledger(
                "ledger_sync",
                dict(args, controller_confirmation=dict(confirmation, nameplate=source)),
            )
        assert svc._ledger("ledger_sync", dict(args, controller_confirmation=confirmation)) == {
            "corrected_sn": target
        }
        state = svc._ledger("ledger_sync", dict(args, sn=target))["ledger"]
        assert state["backup"]["complete"], state["backup"]
        assert state["backup"]["counts"]["segment"] == 1
        live = exchange(context, dict(op="read", cycle_id=target + "#1"))
        assert live["sn"] == live["installed_sn"] == target
        restored = exchange(
            context, dict(op="wireless", sn=target, expected_archive_id=header["archive_id"])
        )["events"]
        assert len(restored) == 1 and restored[0]["measurement_id"] == wifi["measurement_id"]
        assert restored[0]["sn"] == target and restored[0]["saved"] == wifi["saved"]
        assert new["event_id"] in rt._ledger_events(rt._results_directory(home), robot, source)
        data = read(http, target)
        assert data["corrected_sources"] == [source]
        assert data["identity"]["os_instance_id"] == ("os2" if change else "os1")
        assert data["identity"]["hw_fingerprint"] == live["header"]["hw_fingerprint"]
        assert set(live["event_ids"]) == {e["event_id"] for e in data["events"]}
        assert ledger.core.project(live["events"], target + "#1")["SYS-003"]["verdict"] == "不通过"
        assert len(live["events"]) >= 4
        assert (
            http.post(ledger.BASE + source + "/events", json={"events": [new]}).status_code == 409
        )
        with closing(FactoryStore(tmp_path / "fresh")) as fresh:
            evidence.restore(fresh, api, target, 1, owner)
            evidence.restore(fresh, api, target, 1, owner)
            assert fresh.list_segments(target) == [segment]
            assert fresh.sample_ids() == [target]
            assert fresh.wifi_history(target)[0]["saved"] == wifi["saved"]
            assert fresh.canonical_sn(source) == target
    finally:
        svc.client = None
        svc.close()


@pytest.mark.parametrize("reimaged", [True, False])
def test_original_pdf_after_correction(business_app, tmp_path, monkeypatch, reimaged):
    from uuid import uuid4

    from app.services import robot_ledger
    from rp1_monitor import __version__, factory_store
    from rp1_monitor.board_check_view import BoardCheckView
    from test_wireless_contract import ENV, ROBOT, SN, board, raw

    http, app, login = business_app
    uid = login("MFG_OPERATOR")
    http.headers["X-RP1-Client-Version"] = __version__
    as_station(app, http, "PC-01")
    api = Client(http)
    target = "OFFICIAL-28"
    home = tmp_path / "robot"
    root = home / rt.MANAGED
    release = "f" * 32
    (root / "releases" / release).mkdir(parents=True)
    rt._write(root / rt.MARKER, dict(product=rt.PRODUCT, schema=1, robot_id=ROBOT))
    rt._write(
        root / "installation.json",
        dict(release=release, version="0.4.5", robot_id=ROBOT, sample_sn=SN),
    )
    monkeypatch.setattr(rt, "_fingerprints", lambda: ("active", "hw"))
    monkeypatch.setattr(rt, "_inactive", lambda _: None)
    monkeypatch.setattr(evidence, "collect_robot", lambda *_: [])

    def exchange(ctx, body):
        return rt.main(dict(body, action="factory-ledger", robot_id=ROBOT), _home=home)

    monkeypatch.setattr(ledger, "station_ledger", exchange)
    ctx = dict(robot_id=ROBOT, relay_url="http://127.0.0.1:18000", generation=1)
    header = exchange(ctx, dict(op="bind", sn=SN, expected_archive_id=None))["header"]
    monkeypatch.setattr(
        factory_store,
        "factory_board_view",
        lambda key, report, profile, heads: BoardCheckView(
            "通过" if report else "未检查", "隔离验证", (), ""
        ),
    )
    with closing(FactoryStore(tmp_path / "pc")) as store:
        ledger.ensure(store)
        store.set_model_dof(target, 28)
        original = dict(
            header, sn=target, archive_id="first", os_instance_id="before" if reimaged else "active"
        )
        ledger._remember_archive(store, ROBOT, target, dict(original, header=original))
        store.manual_preview = (target, ROBOT, "ros2")
        store.save_light_observation(target, True)
        ledger.record_local(store, target)
        start = ledger.sync_backend(store, api, target, owner=uid)
        assert evidence.sync(store, api, target, start, uid)["complete"]
        store.set_model_dof(SN, 28)
        ledger._remember_archive(store, ROBOT, SN, dict(header, header=header))
        data = board.reports()
        data["RP002"]["factory_observations"] = dict(environment=ENV)
        board.capture(store, data, str(uuid4()))
        store.save_report_edits(
            SN, [board.decision(board.rows(store)["SYS-001"])], station_id="PC-01"
        )
        store.save_wifi(raw())
        ledger.record_local(store, SN)
    svc = NativePlatformService(tmp_path / "private", factory_directory=tmp_path / "pc")
    monkeypatch.setattr(svc, "session", lambda: dict(system="MFG", generation=1))
    monkeypatch.setattr(svc, "_require", lambda _: uid)
    svc.client = api
    try:
        args = dict(sn=SN, live_controller=ctx, observer=[ctx["relay_url"], ROBOT, "ros2"])
        check = svc._ledger("ledger_sync", args)["identity_check"]
        decision = dict(
            token=check["token"],
            mode="sn_correction",
            nameplate=target,
            reason="机身核对",
            identity_change="os_reimaged" if reimaged else None,
            archive_checked=True,
        )
        assert (
            svc._ledger("ledger_sync", dict(args, controller_confirmation=decision))["corrected_sn"]
            == target
        )
        state = svc._ledger("ledger_sync", dict(args, sn=target))["ledger"]
        assert state["backup"]["complete"] and not state.get("retest"), state.get("retest")
    finally:
        svc.client = None
        svc.close()
    with closing(FactoryStore(tmp_path / "pc")) as store:
        state = ledger.sync_backend(store, api, target, owner=uid)
        backup = evidence.sync(store, api, target, state, uid)
        receipt = ledger.final_submit(
            store,
            api,
            target,
            acknowledged=[r["row_key"] for r in state["readiness"]["pending"]],
            tester="测试甲",
            uploader="测试乙",
            backup=backup,
            expected=ledger.review_basis(state),
            owner=uid,
        )
        assert receipt["wireless_links"]["SYS-014"]["verdict"] == "通过"
        assert receipt["report_rows"][0]["original"] == "通过"
        with app.state.engine.begin() as conn:
            robot_ledger.render_report(conn, receipt["report_id"])
        assert http.get(
            ledger.BASE + target + "/reports/" + receipt["report_id"] + ".pdf"
        ).content.startswith(b"%PDF")


@pytest.mark.parametrize("dof", [24, 28])
def test_corrected_motor_completion_needs_pinned_evidence(monkeypatch, dof):
    from test_motor_review_completion import assert_lossless_completion

    assert_lossless_completion(monkeypatch, dof, corrected=True)
