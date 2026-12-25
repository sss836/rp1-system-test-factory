"""Read the real desktop wire format, submit through HTTP and render actual report files."""

import io
import json
import subprocess
import zipfile
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.core.errors import AppError
from app.services import frozen_wireless as radio
from app.services import inspection
from app.services import robot_ledger as ledger
from app.services import wireless_protocol as protocol
from app.services.business_db import digest, one, query
from test_unified import BASE, SN, board, ledger_evidence, ledger_sync, send
from test_unified import desk as desk  # noqa: F401

RELEASE = dict(
    BOARD="robopi2",
    VERSION="2.0.5",
    REVISION="2.0.5",
    IMAGE_UUID="7fe243e9-0382-4cb7-8a40-ecb2e02a29f6",
    BUILD_REPOSITORY_COMMIT="build1",
)
ENV = dict(image=RELEASE, runtime=RELEASE)
IMAGE = protocol.image_key(ENV)
ROBOT = "RP-1"
END = datetime(2026, 12, 23, tzinfo=UTC)


def raw(code="SYS-014", status="已测量", received=10000, stamp="2026-01-01T10:00:00Z", rid=None):
    r = dict(
        sn=SN,
        robot_id=ROBOT,
        source_kind="ros2",
        environment=ENV,
        image=IMAGE,
        report_id=rid,
        saved=stamp,
        code=code,
        status=status,
        restored=True,
    )
    for k in ["gateway"] if code == "SYS-014" else ["idle", "up", "down", "recovery"]:
        r[k] = dict(sent=10000, received=received)
    return r


def entry(r):
    s = json.dumps(r, ensure_ascii=False)
    return dict(sn=SN, payload=s, sha256=digest(s.encode()))


def projection(r):
    return protocol.wireless_summary(dict(r, measurement_id=entry(r)["sha256"]), SN, ROBOT)


def packet(*records):
    items = [dict(origin="robot", record=r) for r in records]
    return dict(wireless_records=items, wireless_digest=radio.checksum(items))


def scoped(*tests, body=None, cycle=None, cutoff=END):
    def board_item(rid, env):
        doc = dict(
            sn=SN,
            robot_id=ROBOT,
            source_kind="ros2",
            report_id=rid,
            factory_observations=dict(environment=env),
        )
        return dict(entry(doc), plugin_id="RP002", report_id=rid)

    first, current = board_item("old", ENV), board_item("new", ENV)
    wrong = board_item("wrong", dict(ENV, image=dict(RELEASE, BUILD_REPOSITORY_COMMIT="other")))
    data = dict(inputs={"RP002": current["sha256"]})
    batch = entry(data)["sha256"]
    t = dict(
        board_evidence=[first, current, wrong],
        board_assessments=[entry(data)],
        wifi_tests=[entry(x) for x in tests],
    )
    return radio.resolve(SN, ROBOT, cycle or dict(n=1), batch, [t], body or {}, cutoff)


@pytest.mark.parametrize(
    "previous,latest,result",
    [
        (10000, 9499, "不通过"),
        (9411, 9500, "通过"),
        (10000, "已中断", "已中断"),
        (10000, "未完成", "未完成"),
    ],
)
def test_original_time_retest_and_project_scope(previous, latest, result):
    old = raw(received=previous, rid="old")
    new = raw(
        stamp="2026-01-01T19:00:00+08:00",
        **({"received": latest} if type(latest) is int else {"status": latest}),
    )
    second = raw("SYS-015", rid=None)
    view = scoped(new, old, old, body=packet(projection(second)))
    assert len(view["wireless_history"]) == 3
    a, b = (view["wireless_links"][k] for k in ("SYS-014", "SYS-015"))
    assert (a["verdict"], a["origin"], a["saved"]) == (result, "archive", new["saved"])
    assert b["origin"] == "robot" and b["report_id"] is None and b["verdict"] == "通过"
    assert scoped(old, new)["wireless_links"]["SYS-014"] == a
    assert (
        scoped(old, new, cutoff=datetime(2026, 1, 1, 10, 30, tzinfo=UTC))["wireless_links"][
            "SYS-014"
        ]["measurement_id"]
        == entry(old)["sha256"]
    )


def test_ties_and_validation():
    a, b, c = raw(), raw(received=9499), raw(status="未完成")
    for entries in ((b, c, a), (c, a), (a, raw(rid="other"))):
        with pytest.raises(AppError) as conflict:
            scoped(*entries)
        assert conflict.value.code == "wireless_conflict"
    assert scoped(a, cycle=dict(n=2, opened_at="2026-01-01T10:01:00Z"))["wireless_links"][
        "SYS-014"
    ]["reason"]
    for patch in (
        dict(simulated=True),
        dict(sn="other"),
        dict(robot_id="unknown"),
        dict(source_kind="simulated"),
    ):
        assert scoped(dict(a, **patch))["wireless_links"]["SYS-014"]["reason"]
    for change in [dict(uuid=str(uuid4())), dict(build="other"), dict(version="1.0.0-trunk-2.0.5")]:
        p = dict(projection(a), image=dict(IMAGE, **change))
        p["sha256"] = protocol.digest(p)
        assert scoped(body=packet(p))["wireless_links"]["SYS-014"]["reason"]
    bad = dict(projection(b), measurement_id=entry(a)["sha256"])
    with pytest.raises(AppError):
        scoped(a, body=packet(bad))
    bad["sha256"] = protocol.digest(bad)
    with pytest.raises(AppError) as exc:
        scoped(a, body=packet(bad))
    assert exc.value.code == "wireless_conflict"


@pytest.fixture
def with_image(monkeypatch):
    previous = board.reports

    def reports():
        data = previous()
        data["RP002"]["factory_observations"] = dict(environment=ENV)
        return data

    monkeypatch.setattr(board, "reports", reports)


def test_http_robot_summary_revision(with_image, desk, business_app):
    http, app, _, _, _, _, _, body = desk
    http.headers["X-RP1-Client-Version"] = "0.4.6+20261223.7"
    flag = http.get(BASE + "?summaries=false").json()["data"]["wireless_report_contract"]
    assert type(flag) is int and flag == 1
    a = projection(raw(received=9499))
    b = projection(raw("SYS-015", "已中断"))
    payload = body | packet(a, b)
    assert send(http, dict(payload, wireless_digest="e" * 64)).status_code == 422
    key = uuid4().hex
    first = send(http, payload, key)
    assert first.status_code == 201, first.text
    v = first.json()["data"]
    aid, rid = v["archive_id"], v["report_id"]
    assert v["wireless_links"]["SYS-014"]["verdict"] == "不通过"
    assert v["wireless_links"]["SYS-015"]["verdict"] == "已中断"
    assert v["wireless_digest"] == payload["wireless_digest"] and len(v["report_rows"]) == 13
    assert send(http, payload, key).json()["data"]["report_id"] == rid
    assert send(http, body | packet(a), key).status_code == 409
    assert send(http, payload).json()["data"]["report_reused"]
    with app.state.engine.begin() as conn:
        ledger.render_report(conn, rid)
        w = inspection.snapshots(conn, SN, uid=aid)[0]
        assert w["projects"][0]["verdict"] == "不通过"
        assert all(row["origin"] == "robot" for row in w["measurements"])
    original = http.get(BASE + "/reports/" + rid + ".pdf").content
    pages = (
        subprocess.check_output(["pdftotext", "-layout", "-", "-"], input=original)
        .decode()
        .split("\f")
    )
    assert all(
        "不通过" in p and "已中断" in p and "SYS-015" in p and "独立记录" not in p
        for p in pages[:2]
    )
    path = ledger_sync.BASE + "reports/" + rid
    assert http.get(path + "/revision-preview").status_code == 403
    business_app[2]("MFG_QA")
    preview = http.get(path + "/revision-preview").json()["data"]
    assert preview["can_revise"] and preview["wireless_links"] == v["wireless_links"]

    def confirm(**extra):
        return http.post(
            path + "/revisions",
            json=dict(
                {
                    "confirmed": True,
                    "preview_digest": preview["preview_digest"],
                    "reason": "核对无线专项",
                },
                **extra,
            ),
            headers={"Idempotency-Key": uuid4().hex},
        )

    assert confirm(confirmed=False).status_code == 409
    assert confirm(preview_digest="1" * 64).status_code == 409
    revision = confirm().json()["data"]
    assert confirm().json()["data"]["reused"]
    assert revision["revision"] == 2 and revision["report_id"] != rid
    with app.state.engine.begin() as conn:
        ledger.render_report(conn, revision["report_id"])
        assert (
            query(conn, "SELECT count(*) FROM mfg_outbox WHERE kind='card.ledger_report'").scalar()
            == 1
        )
        assert query(conn, "SELECT count(*) FROM mfg_result_archives").scalar() == 1
        assert one(conn, "SELECT status FROM mfg_result_archives")["status"] == "PENDING"
        assert ledger.submissions(conn, v["cycle_id"])[-1]["notification"]["state"] == "SUPPRESSED"
    assert original == http.get(BASE + "/reports/" + rid + ".pdf").content
    business_app[2]("MFG_OPERATOR")
    file = http.get(BASE + "/reports/" + revision["report_id"] + "/trace.zip")
    with zipfile.ZipFile(io.BytesIO(file.content)) as z:
        assert "SYS-014 不通过" in z.read("archive/results.csv").decode()
        assert (
            json.loads(z.read("ledger/measurements.json"))["wireless_links"] == v["wireless_links"]
        )
        assert json.loads(z.read("ledger/revision.json"))["revises_id"] == v["submission_id"]


def test_desktop_local_and_legacy(with_image, desk):
    http, app, api, store, uid, *_ = desk
    store.save_wifi(raw())
    state = ledger_sync.sync_backend(store, api, SN, owner=uid)
    backup = ledger_evidence.sync(store, api, SN, state, uid)
    body = dict(desk[-1], backup_fingerprint=backup["fingerprint"])
    reply = send(http, body).json()["data"]
    assert reply["wireless_links"]["SYS-014"]["origin"] == "archive"
    assert reply["wireless_links"]["SYS-015"]["reason"]
    if hasattr(ledger_sync, "_check_wireless_receipt"):
        v = ledger_sync.final_submit(
            store,
            api,
            SN,
            acknowledged=body["acknowledged_rows"],
            tester="张三",
            uploader="李四",
            backup=backup,
            expected=ledger_sync.review_basis(state),
            owner=uid,
        )
        assert v["wireless_links"]["SYS-014"]["origin"] == "local"


def old_motor(monkeypatch, mutate=None):
    from app.services import motor_receipts as motor
    from receipt_fixture import motor_body
    from rp1_monitor import factory_result_summary, robot_result_sync
    from rp1_monitor.collector_runtime import legacy_summary_fields

    doc = motor_body(SN, 24)
    result = doc["result"]
    full = factory_result_summary._motor_summary(result, 24, parameters=True)
    offset = full.find("CAN_TIMEOUT", len("\n".join(full.splitlines()[:16])))
    full = "前" * (3990 - offset - 1) + "\n" + full
    k = "SYS-004"
    row = dict(source_kind="ros2", row_key=k, verdict="通过", actual_result=full, case_code=k)
    stamp = datetime(2026, 1, 4, tzinfo=UTC)
    entry = robot_result_sync._entry(SN, ROBOT, 24, legacy_summary_fields(row), stamp)
    assert len(entry["row"]["actual_result"]) == 3998
    assert (
        robot_result_sync.legacy_motor_id(robot_result_sync._entry(SN, ROBOT, 24, row, stamp))
        == entry["record_id"]
    )
    if mutate:
        mutate(doc)
    raw = json.dumps(doc).encode()
    f = dict(
        kind="attachment",
        ref="attachment",
        name=str(uuid4()) + "-" + doc["request"]["request_id"] + ".json",
        sha256=digest(raw),
        size=len(raw),
        item=1,
        parts=[digest(raw)],
    )
    meta = dict(
        name=f["name"],
        sha256=f["sha256"],
        bytes=len(raw),
        created_at=stamp.isoformat(),
        attachment_id=f["ref"],
        sn=SN,
    )
    table = dict(
        attachments=[dict(sn=SN, item=1, payload=json.dumps(meta), attachment_id=f["ref"])],
        report_source_history=[],
    )
    docs = [(table, dict(files=[f]))]
    monkeypatch.setattr(motor.backup, "block", lambda cid, key: raw)
    states = {k: dict(verdict="通过", head="x")}
    ev = dict(event_id="x", summary={"entry": entry})
    return (
        lambda source: motor.inspect_motors(
            SN,
            SN + "#1",
            "24轴",
            ROBOT,
            [ev],
            states,
            {k: entry["row"]},
            docs if source else [],
            END,
        ),
        states,
        full,
    )


def test_exact_3998_recovery_or_block(monkeypatch):
    from app.services import motor_receipts as motor

    run, states, full = old_motor(monkeypatch)
    k = "SYS-004"
    _, partial, _ = run(False)
    assert (partial[k]["ranges"], partial[k]["timeouts"]) == (15, 14)
    with pytest.raises(AppError) as exc:
        motor.enforce(partial, states)
    assert "15/24" in str(exc.value) and "14/24" in str(exc.value)
    texts, checks, originals = run(True)
    assert texts[k] == full and checks[k]["recovered"] and checks[k]["complete"]
    assert checks[k]["timeouts"] == checks[k]["ranges"] == 24
    assert originals[k]["rows"][-1]["can_timeout_ms"] == 0
    motor.enforce(checks, states)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(sn="B"),
        lambda d: d["result"].update(request_id=str(uuid4())),
        lambda d: d["result"].update(robot_id="R2"),
        lambda d: d["request"].update(operation="update"),
        lambda d: d["result"].update(state="requested"),
        lambda d: d["request"].update(dof=28),
        lambda d: d["result"]["rows"][-1].update(address="can0/1"),
        lambda d: d["result"]["rows"][-1]["extended_parameters"].pop("PnF0A"),
        lambda d: d["result"]["rows"][-1]["parameters"]["POS"].pop("actual"),
        lambda d: d["result"]["rows"][-1].update(errors=["failed"]),
        lambda d: d["result"].update(observed_at="2026-01-02T00:00:01+00:00"),
    ],
)
def test_unrelated_invalid_or_partial_cannot_repair(monkeypatch, change):
    from app.services.motor_receipts import enforce

    run, states, _ = old_motor(monkeypatch, change)
    with pytest.raises((ValueError, AppError)):
        _, checks, _ = run(True)
        enforce(checks, states)


@pytest.mark.parametrize("key", ["SYS-004", "SYS-009"])
def test_retest_nonpassing_cannot_be_masked(key):
    from app.services.motor_receipts import check_retests

    def e(name, day, verdict, parents):
        return dict(
            event_id=name,
            kind="measurement",
            verdict=verdict,
            row_key=key,
            parents=parents,
            summary={"entry": {"observed_at": f"2026-01-{day:02d}T01:02:03Z"}},
        )

    first = e("x", 2, "不通过", [])
    last = e("y", 1, "通过", ["x"])
    states = {key: dict(head="y", verdict="通过")}
    with pytest.raises(AppError):
        check_retests([last, first], states)
    check_retests([first, e("y", 3, "通过", ["x"])], states)
    check_retests([dict(last, kind="manual"), first], states)


def test_same_observation_review_does_not_hide_a_failure():
    from app.services.motor_receipts import check_retests

    k = "SYS-004"
    row = dict(
        row_key=k,
        robot_id=ROBOT,
        model_dof=24,
        sample_id=SN,
        actual_result="观察时间：2026-01-02T00:00:00+00:00。",
    )

    def event(i, label):
        return dict(
            kind="measurement",
            row_key=k,
            event_id=str(i),
            parents=["1"] if i == 2 else [],
            verdict=label,
            summary=dict(entry=dict(row=row, observed_at=f"2026-01-0{i + 1}T00:00:00Z")),
        )

    states = {k: dict(head="2", verdict="通过")}
    check_retests([event(1, "待复核"), event(2, "通过")], states)
    with pytest.raises(AppError):
        check_retests([event(1, "不通过"), event(2, "通过")], states)


def test_reimage_keeps_history_and_requires_this_installation_wifi_and_board(with_image, desk):
    http, app, api, store, uid, *_ = desk
    account = dict(
        robot_id=ROBOT, hw_fingerprint="mainboard", archive_id="arc1", os_instance_id="first"
    )
    assert http.post(BASE + "/identity", json=account).is_success
    store.save_wifi(raw())
    archive = dict(account, archive_id="arc2", os_instance_id="second")
    ledger_sync._remember_archive(store, ROBOT, SN, dict(archive, header=archive))
    state = ledger_sync.sync_backend(store, api, SN, owner=uid)
    assert len(state["retest"]) == 2
    assert state["reimage_instance"] == ledger.core.instance_tag(SN, archive)
    assert (
        http.post(BASE + "/identity", json=dict(account, expected_archive_id="arc2")).status_code
        == 409
    )
    board.capture(store, board.reports(), str(uuid4()))
    store.save_report_edits(SN, [board.decision(board.rows(store)["SYS-001"])], station_id="PC-01")
    ledger_sync.record_local(store, SN)
    state = ledger_sync.sync_backend(store, api, SN, owner=uid)
    assert state["retest"] == ["SYS-014 Wi-Fi"]
    backup = ledger_evidence.sync(store, api, SN, state, uid)
    body = dict(desk[-1], backup_fingerprint=backup["fingerprint"])
    body.update({k: state[k] for k in ("event_count", "basis_digest", "identity_digest")})
    assert send(http, body).json()["error"]["code"] == "ledger_reimage_required"
    store.save_wifi(raw())
    state = ledger_sync.sync_backend(store, api, SN, owner=uid)
    assert not state["retest"]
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
