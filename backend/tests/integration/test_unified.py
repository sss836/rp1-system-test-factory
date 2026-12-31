"""End-to-end contract with the real .4 desktop. No robot, LDAP or Feishu network."""

import importlib.util
from contextlib import closing
from uuid import uuid4

import pytest

# Keep the pinned M3 export job. CI also runs a dedicated .4 desktop contract job.
if importlib.util.find_spec("rp1_monitor.ledger_evidence") is None:
    pytest.skip("Requires the .4 desktop source and tests", allow_module_level=True)

import test_board_batch as board
from app.services import robot_ledger as ledger
from app.services.business_db import digest, one, query
from rp1_monitor import __version__ as pc_version
from rp1_monitor import factory_store, ledger_evidence, ledger_sync
from rp1_monitor.board_check_view import BoardCheckView
from test_backup import Client, as_station

SN = board.SN
BASE = ledger_sync.BASE + SN
URL = BASE + "/cycles/1/unified-submissions"
VERSION = "0.4.6+20261223.4"
# These two pinned exporters only have explicit restore and the event basis digest.
# The current client must also prove automatic recovery and the selected result digest.
MANUAL_RESTORE = pc_version in {"0.4.6+20261223.4", "0.4.6+20261223.7"}


@pytest.fixture
def desk(business_app, tmp_path, monkeypatch, request):
    http, app, login = business_app
    uid = login("MFG_OPERATOR")
    http.headers["X-RP1-Client-Version"] = VERSION
    as_station(app, http, "PC-01")
    api = Client(http)

    def view(key, report, profile, heads):
        return BoardCheckView("通过" if report else "未检查", "隔离验证", (), "")

    monkeypatch.setattr(factory_store, "factory_board_view", view)
    with closing(factory_store.FactoryStore(tmp_path / "desk")) as store:
        store.set_model_dof(SN, getattr(request, "param", 24))
        board.capture(store, board.reports(), str(uuid4()))
        store.save_report_edits(
            SN, [board.decision(board.rows(store)["SYS-001"])], station_id="PC-01"
        )
        ledger_sync.record_local(store, SN)
        state = ledger_sync.sync_backend(store, api, SN, owner=uid)
        backup = ledger_evidence.sync(store, api, SN, state, uid)
        assert backup["complete"], backup
        ack = [r["row_key"] for r in state["readiness"]["pending"]]
        body = {
            k: state[k]
            for k in ("basis_digest", "event_count", "catalog_digest", "identity_digest")
        }
        body.update(
            tester_name="张三",
            report_uploader="李四",
            ack_note="",
            acknowledged_rows=ack,
            backup_fingerprint=backup["fingerprint"],
        )
        yield http, app, api, store, uid, state, backup, body


def test_actual_desktop_and_pdf(desk):
    http, app, api, store, uid, state, backup, body = desk
    check = http.get(BASE + "?summaries=false").json()["data"]
    assert all(
        check[k] == 1 for k in ("backup_contract", "review_contract", "unified_submission_contract")
    )
    assert not check["submissions"]
    with app.state.engine.connect() as conn:
        for table in (
            "mfg_result_archives",
            "mfg_outbox",
            "mfg_ledger_reports",
            "mfg_approval_tasks",
        ):
            assert not conn.exec_driver_sql("SELECT count(*) FROM " + table).scalar()
    reply = ledger_sync.final_submit(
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
    assert reply["archive_status"] == "PENDING" and reply["report_state"] == "PENDING"
    assert reply["notification"]["state"] == "WAITING_REPORT"
    assert reply["overall"] == state["overall_if_submitted"]
    with app.state.engine.begin() as conn:
        ledger.render_report(conn, reply["report_id"])
        ledger.render_report(conn, reply["report_id"])
        assert (
            query(conn, "SELECT count(*) FROM mfg_outbox WHERE kind='card.ledger_report'").scalar()
            == 1
        )
        assert one(conn, "SELECT status FROM mfg_result_archives")["status"] == "PENDING"
    pdf = http.get(BASE + "/reports/" + reply["report_id"] + ".pdf")
    assert pdf.content.startswith(b"%PDF")
    assert reply["report_rows"][0]["head"]
    assert (
        http.get(BASE + "?summaries=false").json()["data"]["submissions"][0]["archive_id"]
        == reply["archive_id"]
    )


def send(http, body, key=None, **headers):
    return http.post(URL, json=body, headers={"Idempotency-Key": key or uuid4().hex, **headers})


def clean(app):
    with app.state.engine.connect() as conn:
        for table in (
            "mfg_result_archives",
            "mfg_ledger_submissions",
            "mfg_ledger_reports",
            "mfg_approval_tasks",
            "mfg_outbox",
        ):
            assert not conn.exec_driver_sql("SELECT count(*) FROM " + table).scalar(), table


def test_client_guards_and_stale_review(desk, business_app):
    http, app, _, _, uid, _, _, body = desk
    assert http.post(URL, json=body).status_code == 422
    assert send(http, body, **{"X-CSRF-Token": "invalid"}).status_code == 403
    for invalid in (
        {"archive_id": str(uuid4())},
        {"csv_sha256": "a" * 64},
        {"acknowledged_rows": []},
        {"acknowledged_rows": ["SYS-007"] * 2},
        {"event_count": True},
        {"tester_name": "操作员"},
        {"report_uploader": "admin"},
        {"tester_name": ""},
    ):
        response = send(http, body | invalid)
        assert response.status_code == 422, (invalid, response.text)
    for key in (
        "identity_digest",
        "catalog_digest",
        "basis_digest",
        "event_count",
        "backup_fingerprint",
    ):
        value = body[key] + 1 if key == "event_count" else "f" * 64
        response = send(http, body | {key: value})
        assert response.status_code == 409, (key, response.text)
    legacy = {k: body[k] for k in ("basis_digest", "event_count", "acknowledged_rows")}
    response = http.post(
        URL.replace("unified-", "final-"), json=legacy, headers={"Idempotency-Key": uuid4().hex}
    )
    assert response.json()["error"]["code"] == "ledger_unified_required"
    with app.state.engine.begin() as conn:
        query(
            conn,
            """INSERT INTO mfg_software_policy(product,min_supported_version,updated_by)
          VALUES('rp1-monitor-app',:v,:uid)""",
            v=VERSION,
            uid=uid,
        )
    assert send(http, body, **{"X-RP1-Client-Version": "0.4.6+20261223.3"}).status_code == 426
    business_app[2]("MFG_VIEWER")
    assert send(http, body).status_code == 403
    clean(app)


def test_concurrent_retries_and_review_task(desk):
    from concurrent.futures import ThreadPoolExecutor

    http, app, *_, body = desk
    key = uuid4().hex
    with ThreadPoolExecutor(3) as threads:
        replies = list(threads.map(lambda k: send(http, body, k), [key, key, uuid4().hex]))
    assert [r.status_code for r in replies] == [201] * 3
    assert replies[0].json() == replies[1].json()
    assert len({r.json()["data"]["report_id"] for r in replies}) == 1
    assert send(http, body | {"tester_name": "王五"}, key).status_code == 409
    assert send(http, body | {"report_uploader": "王五"}).status_code == 409
    with app.state.engine.connect() as conn:
        assert query(conn, "SELECT count(*) FROM mfg_result_archives").scalar() == 1
        assert (
            query(
                conn, "SELECT count(*) FROM mfg_outbox WHERE kind='ledger.report.render'"
            ).scalar()
            == 1
        )
        assert (
            query(conn, "SELECT count(*) FROM mfg_outbox WHERE kind='card.ledger_report'").scalar()
            == 0
        )
        assert query(conn, "SELECT count(*) FROM mfg_approval_tasks").scalar() == 1
        task = one(conn, "SELECT kind,state,archive_id FROM mfg_approval_tasks")
        assert (task["kind"], task["state"]) == ("review", "PENDING_CREATE")
        assert str(task["archive_id"]) == replies[0].json()["data"]["archive_id"]
        assert query(conn, "SELECT release_state FROM mfg_units").scalar() == "NOT_RELEASED"


def test_publish_failure_is_atomic(desk, monkeypatch):
    from app.config import settings
    from app.core.errors import AppError
    from app.services import archive_files

    http, app, *_, body = desk
    key = uuid4().hex
    publish = archive_files.publish

    def fault(path, raw):
        if path.endswith(".trace.json"):
            raise AppError("disk_full", "模拟存储错误", 503)
        return publish(path, raw)

    monkeypatch.setattr(archive_files, "publish", fault)
    assert send(http, body, key).status_code == 503
    clean(app)
    assert not list(settings().archive_root.rglob("*.csv"))
    monkeypatch.setattr(archive_files, "publish", publish)
    assert send(http, body, key).status_code == 201


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_missing_block_and_resume(desk, damage):
    from app.services import ledger_backup

    http, app, api, store, uid, state, _, body = desk
    with app.state.engine.connect() as conn:
        file = ledger_backup.inventory(conn, SN + "#1")[0]["manifest"]["files"][0]
    block = ledger_backup.path_for(ledger_backup.relative(SN + "#1", file["parts"][0]))
    block.unlink()
    if damage == "corrupt":
        block.write_bytes(b"synthetic corruption")
    response = send(http, body)
    assert response.status_code == 409 and response.json()["error"]["code"] == "backup_damaged"
    clean(app)
    retry = ledger_evidence.sync(store, api, SN, state, uid)
    assert retry["complete"] and retry["uploaded"] == 1
    if damage == "corrupt":
        assert (
            next(block.parent.glob(block.name + ".damaged-*")).read_bytes()
            == b"synthetic corruption"
        )
        with app.state.engine.connect() as conn:
            assert (
                query(
                    conn, "SELECT count(*) FROM mfg_audit WHERE action='ledger.block_repair'"
                ).scalar()
                == 1
            )
    assert send(http, body).status_code == 201


def test_render_failure_and_authorized_retry(desk, business_app, monkeypatch):
    from app.services import ledger_report_pdf
    from app.workers import mfg_worker as worker

    http, app, *_, body = desk
    reply = send(http, body).json()["data"]
    rid = reply["report_id"]
    with monkeypatch.context() as mp, app.state.engine.begin() as conn:
        mp.setattr(ledger_report_pdf, "render", lambda _: b"broken")
        mp.setattr(worker, "MAX_ATTEMPTS", 1)
        worker.process_outbox(
            conn, object(), one(conn, "SELECT * FROM mfg_outbox WHERE kind='ledger.report.render'")
        )
        assert ledger.notification(conn, rid)["state"] == "REPORT_FAILED"
        assert (
            query(conn, "SELECT count(*) FROM mfg_outbox WHERE kind='card.ledger_report'").scalar()
            == 0
        )
    pdf = BASE + "/reports/" + rid + ".pdf"
    assert http.get(pdf).json()["error"]["code"] == "ledger_report_failed"
    path = ledger_sync.BASE + "reports/" + rid + "/retry-render"

    def retry(key):
        return http.post(path, json={"reason": "存储恢复"}, headers={"Idempotency-Key": key})

    assert retry("test").status_code == 403
    business_app[2]("MFG_QA")
    assert retry("attempt").status_code == 200
    assert retry("attempt").status_code == 200
    assert retry("duplicate").status_code == 409
    with app.state.engine.begin() as conn:
        event = one(
            conn, "SELECT * FROM mfg_outbox WHERE kind='ledger.report.render' AND failed_at IS NULL"
        )
        worker.process_outbox(conn, object(), event)
        assert ledger.notification(conn, rid)["state"] == "QUEUED"
        assert query(conn, "SELECT count(*) FROM mfg_result_archives").scalar() == 1
        assert query(conn, "SELECT count(*) FROM mfg_ledger_reports").scalar() == 1
    assert http.get(pdf).content.startswith(b"%PDF")
    assert retry("rendered").status_code == 409


def test_archive_trace_and_pdf_are_one_snapshot(desk, monkeypatch):
    import csv
    import io
    import json
    import shutil
    import subprocess
    from zipfile import ZipFile

    from app.config import settings
    from app.services import illustrated_inputs
    from app.services.feishu.ledger_pdf import booklet

    monkeypatch.setattr(settings(), "approval_channel", "off")
    http, app, *_, body = desk
    reply = send(http, body | {"station_id": "PC-02"}).json()["data"]
    aid, rid = reply["archive_id"], reply["report_id"]
    with app.state.engine.begin() as conn:
        assert not query(conn, "SELECT count(*) FROM mfg_approval_tasks").scalar()
        ledger.render_report(conn, rid)
        assert ledger.progress(conn)["items"][0]["archive_status"] == "PENDING"
        assert (
            query(
                conn,
                "SELECT count(*) FROM mfg_result_rows WHERE archive_id=:id AND level='子项' AND case_code='SYS-001' AND verdict='通过'",
                id=aid,
            ).scalar()
            == 17
        )
        assert query(
            conn, "SELECT count(*) FROM mfg_ledger_report_backups WHERE report_id=:id", id=rid
        ).scalar()
    archive = "/api/v1/factory/robot-result-archives/" + aid
    detail = http.get(archive).json()["data"]
    assert detail["report_id"] == rid and detail["release_state"] == "NOT_RELEASED"
    assert detail["evidence_state"] == "READY" and detail["status"] == "PENDING"
    assert detail["formal_statistics_eligible"] is False
    blocked = http.post(
        archive + "/evidence",
        json={"bundle_bytes": 12, "bundle_sha256": "a" * 64, "manifest_sha256": "b" * 64},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert (
        blocked.status_code == 409 and blocked.json()["error"]["code"] == "ledger_evidence_frozen"
    )
    replacement = http.post(
        archive + "/trace", content=b"{}", headers={"Idempotency-Key": uuid4().hex}
    )
    assert replacement.status_code == 409
    report = BASE + "/reports/" + rid
    original = http.get(report + ".pdf").content
    assert http.get(archive + "/latest-report.pdf").content == original
    if shutil.which("pdftotext"):
        text = "".join(
            subprocess.check_output(["pdftotext", "-layout", "-", "-"], input=original)
            .decode()
            .split()
        )
        assert "实际测试人张三" in text and "报告提交人李四" in text
        assert "17/17项通过" in text
    raw = http.get(archive + "/file").content
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert all(len(r) == 17 for r in rows)
    assert digest(raw) == reply["csv_sha256"]
    assert {r[7]: r[15] for r in rows[1:] if r[6] == "项目"} == {
        r["row_key"]: r["original"] if r["applicable"] else "不适用" for r in reply["report_rows"]
    }
    with ZipFile(io.BytesIO(http.get(report + "/trace.zip").content)) as bundle:
        assert bundle.read("report/original.pdf") == original
        assert bundle.read("archive/results.csv") == raw
        trace = bundle.read("archive/results.trace.json")
        assert digest(trace) == reply["trace_sha256"]
        doc = json.loads(trace)
        assert doc["edit_history"] and doc["edit_history"][0]["after"]["verdict"] == "通过"
        assert len(doc["source_history"]) == body["event_count"]
        assert doc["backup_fingerprint"] == body["backup_fingerprint"]
    monkeypatch.setattr(illustrated_inputs, "LAYOUT", "future")
    assert http.get(report + ".pdf?view=illustrated").content == original
    with app.state.engine.begin() as conn:
        attachment = booklet(conn, {"report_id": rid, "sn": SN, "source_kind": "real"})
        assert original in attachment


def refresh(desk):
    _, _, api, store, uid, *_, body = desk
    ledger_sync.record_local(store, SN)
    state = ledger_sync.sync_backend(store, api, SN, owner=uid)
    backup = ledger_evidence.sync(store, api, SN, state, uid)
    assert backup["complete"]
    return (
        body
        | {
            k: state[k]
            for k in ("event_count", "basis_digest", "catalog_digest", "identity_digest")
        }
        | {
            "backup_fingerprint": backup["fingerprint"],
            "acknowledged_rows": [p["row_key"] for p in state["readiness"]["pending"]],
        }
    )


def test_retest_after_confirmation_freezes_the_old_version(desk):
    http, app, _, store, *_, body = desk
    first = send(http, body).json()["data"]
    data = board.reports()
    board.capture(store, {"RP001": data["RP001"]}, str(uuid4()))
    changed = refresh(desk)
    assert send(http, body).json()["error"]["code"] == "ledger_basis_stale"
    assert (
        send(http, changed | {"backup_fingerprint": body["backup_fingerprint"]}).json()["error"][
            "code"
        ]
        == "ledger_backup_stale"
    )
    view = http.get(BASE + "?summaries=false").json()["data"]
    basic = next(r for r in view["rows"] if r["row_key"] == "SYS-001")
    assert basic["display"] == "待复核"
    assert [c["verdict"] for c in basic["children"]] == ["通过"] + ["未测试"] * 16
    response = send(http, changed)
    assert response.status_code == 201, response.text
    second = response.json()["data"]
    assert second["revision"] == 2 and first["archive_id"] != second["archive_id"]
    with app.state.engine.begin() as conn:
        for receipt, count in ((first, 17), (second, 1)):
            rid = receipt["report_id"]
            ledger.render_report(conn, rid)
            ctx = ledger.report_context(conn, rid)
            ledger.prepare_illustrated(conn, ctx)
            assert sum(row[2] == "通过" for row in ctx["basic"]) == count
            assert (
                query(
                    conn,
                    "SELECT count(*) FROM mfg_result_rows WHERE archive_id=:id AND case_code='SYS-001' AND level='子项' AND verdict='通过'",
                    id=receipt["archive_id"],
                ).scalar()
                == count
            )
        assert (
            query(
                conn, "SELECT status FROM mfg_result_archives WHERE id=:id", id=first["archive_id"]
            ).scalar()
            == "SUPERSEDED"
        )
        assert (
            query(conn, "SELECT count(*) FROM mfg_result_archives WHERE status='PENDING'").scalar()
            == 1
        )
    assert [r["revision"] for r in http.get(BASE).json()["data"]["submissions"]] == [1, 2]


@pytest.mark.parametrize("defect", ["missing", "mixed", "legacy", "9/1/7", "fake-reference"])
def test_block_invalid_self_check_even_if_parent_passes(desk, defect):
    from app.services import ledger_core as core

    http, app, *_, body = desk
    events = http.get(BASE).json()["data"]["events"]
    changes = []
    for index, key in enumerate(core.BOARD_GROUP):
        e = next(x for x in events if x["row_key"] == key)
        verdict = e["verdict"]
        batch = e["evidence"]
        kind = "measurement"
        if defect == "missing" and index == 1:
            kind = "void"
            verdict = None
        elif defect == "mixed" and index == 2 or defect == "fake-reference":
            batch = ["a" * 64]
        elif defect == "legacy":
            batch = []
        elif defect == "9/1/7" and index >= 10:
            verdict = "不通过" if index == 10 else "待复核"
        else:
            continue
        summary = e["summary"]
        summary["entry"]["row"].update(board_batch=batch[0] if batch else None, verdict=verdict)
        changes.append(
            core.make_event(
                sn=SN,
                cycle_id=SN + "#1",
                row_key=key,
                kind=kind,
                verdict=verdict,
                evidence=batch,
                parents=[e["event_id"]],
                hlc=[2000000000000, index, "PC-02"],
                operator="王五",
                origin="PC-02",
                summary=summary,
            )
        )
    assert http.post(BASE + "/events", json={"events": changes}).is_success
    data = http.get(BASE + "?summaries=false").json()["data"]
    updated = body | {k: data[k] for k in ("event_count", "basis_digest")}
    if defect == "fake-reference":
        route = BASE + "/cycles/1/backup"
        manifest = http.get(route).json()["data"]["items"][0]["manifest"]
        assert http.post(route, json=manifest).is_success
        assert send(http, updated).json()["error"]["code"] == "ledger_board_evidence"
    else:
        basic = next(r for r in data["rows"] if r["row_key"] == "SYS-001")
        assert basic["original"] == "通过" and basic["display"] == "待复核"
        assert data["readiness"]["hard_blockers"]
        assert send(http, updated).json()["error"]["code"] == "ledger_conflict"
        if defect == "9/1/7":
            assert "1 项不通过" in basic["warning"] and "7 项待复核" in basic["warning"]
    clean(app)


def test_unchanged_originals_cannot_be_reused_after_identity_change(desk):
    http, app, *_, body = desk
    assert http.post(
        BASE + "/identity", json={"robot_id": "different", "archive_id": "changed"}
    ).is_success
    assert send(http, body).json()["error"]["code"] == "ledger_identity_stale"
    clean(app)


def test_bitable_waits_for_the_frozen_pdf_and_reuses_it(desk, monkeypatch):
    from app.config import settings
    from app.core.errors import AppError
    from app.services import inspection, results
    from app.services.archive_files import path_for
    from app.services.feishu import bitable_ledgers as tables
    from app.services.feishu import bitable_reviews as review
    from app.workers import bitable_reviews as worker

    monkeypatch.setattr(settings(), "approval_channel", "off")
    http, app, *_, body = desk
    response = send(http, body).json()["data"]
    rid, aid = response["report_id"], response["archive_id"]
    files = []

    class MockDesk(review.ReviewDesk):
        def __init__(self):
            self.base = "mock"

        def request(self, method, path, **kwargs):
            assert method == "POST" and path.endswith("/upload_all")
            files.append(kwargs["files"]["file"][1])
            return {"file_token": "mock"}

    desk = MockDesk()
    assert worker.work_one(app.state.engine, desk, facts_only=True)
    with app.state.engine.begin() as conn:
        assert not inspection.ready(conn, aid)
        assert not query(
            conn, "SELECT done_at FROM mfg_outbox WHERE kind='approval.review.create'"
        ).scalar()
        archive = results.archive(conn, aid)
        with pytest.raises(AppError):
            desk.report_attachment(conn, archive)
        assert not files
        ledger.render_report(conn, rid)
        frozen = inspection.frozen_report(conn, aid)
        assert inspection.ready(conn, aid)
        link = tables.archive_fields(conn, aid)
        assert link["报告SHA256"] == frozen["sha256"] and rid in link["报告"]["link"]
        summary = review.review_fields(conn, archive, results.effective_rows(conn, aid), uuid4())
        assert summary["提交人"] == "李四" and "张三" in summary["结论摘要"]
        assert summary["风险等级"] == "异常"
        assert desk.report_attachment(conn, archive) == desk.report_attachment(conn, archive)
        assert len(files) == 1 and digest(files[0]) == frozen["sha256"]
    assert files[0] == http.get(BASE + "/reports/" + rid + ".pdf").content
    path_for(frozen["storage_path"]).unlink()
    assert http.get(BASE + "/reports/" + rid + ".pdf").status_code == 409
    desk.base = "another"
    with app.state.engine.begin() as conn, pytest.raises(AppError) as exc:
        desk.report_attachment(conn, archive)
    assert exc.value.code == "ledger_report_integrity"
    assert len(files) == 1


def test_real_two_station_sync_and_independent_approvals(desk, tmp_path):
    http, app, api, _, uid, *_, body = desk
    as_station(app, http, "PC-03")
    with closing(factory_store.FactoryStore(tmp_path / "second")) as other:
        other.set_model_dof(SN, 24)
        other.manual_preview = (SN, "RP-1", "ros2")
        other.save_light_observation(SN, True)
        ledger_sync.record_local(other, SN)
        merged = ledger_sync.sync_backend(other, api, SN, owner=uid)
        assert merged["event_count"] > body["event_count"]
        backup = ledger_evidence.sync(other, api, SN, merged, uid)
        assert backup["complete"]
        clean(app)
        receipt = ledger_sync.final_submit(
            other,
            api,
            SN,
            owner=uid,
            expected=ledger_sync.review_basis(merged),
            backup=backup,
            acknowledged=[k["row_key"] for k in merged["readiness"]["pending"]],
            tester="张三",
            uploader="李四",
        )
    assert receipt["archive_status"] == "PENDING"
    assert {
        r["row_key"]: r["display"]
        for r in receipt["report_rows"]
        if r["row_key"] in {"SYS-001", "SYS-002"}
    } == {"SYS-001": "通过", "SYS-002": "通过"}
    with app.state.engine.begin() as conn:
        assert query(conn, "SELECT count(*) FROM mfg_ledger_report_backups").scalar() == 2
        query(conn, "UPDATE mfg_ledger_progress SET review_contract=0,passed=99")
        screen = ledger.progress(conn)["items"][0]
        assert screen["passed"] == 2 and screen["review_contract"] == 1
        assert (
            screen["release_state"] == "NOT_RELEASED"
            and screen["notification"]["state"] == "WAITING_REPORT"
        )
    raw = http.get(
        "/api/v1/factory/robot-result-archives/" + receipt["archive_id"] + "/file"
    ).content
    del http.headers["X-RP1-Client-Version"]
    params = dict(
        source_id="PC-03",
        source_kind="real",
        verified=True,
        completed=True,
        filename="test.csv",
        robot_id="RP-1",
        size_bytes=len(raw),
        sha256=digest(raw),
        reason="绕过校验测试",
    )
    for suffix in ("", "/partial"):
        response = http.post(
            "/api/v1/factory/robot-result-archives" + suffix,
            params=params,
            content=raw,
            headers={"Content-Type": "text/csv", "Idempotency-Key": uuid4().hex},
        )
        assert response.json()["error"]["code"] == "ledger_unified_required"


@pytest.mark.parametrize("desk", [24, 28], indirect=True)
def test_twelve_of_twelve_is_not_approval(desk, monkeypatch, tmp_path):
    from datetime import UTC, datetime

    from app.services import approvals
    from app.services import ledger_core as core
    from rp1_monitor import robot_result_sync

    http, app, api, store, uid, *_ = desk
    dof = store.model_dof(SN)
    import json
    import subprocess

    from receipt_fixture import motor_body
    from rp1_monitor.factory_result_summary import _motor_summary

    receipt = motor_body(SN, dof)
    path = tmp_path / (str(uuid4()) + "-" + receipt["request"]["request_id"] + ".json")
    path.write_text(json.dumps(receipt))
    store.add_attachment(SN, 1, path)
    # Model the remaining hardware callbacks with actual desktop projections.
    rows = store.report_rows(SN)
    entries = []
    for row in rows:
        k = row["row_key"]
        if k in core.BOARD_GROUP or not core.applicable(row["case_code"], f"{dof}轴"):
            continue
        row.update(verdict="通过", source_kind="ros2", actual_result="隔离测试", operator="张三")
        if k == "SYS-003":
            row["actual_result"] = "；".join(
                r["address"] + "：1.2.3" for r in receipt["result"]["rows"]
            )
        if k == "SYS-004":
            row["actual_result"] = _motor_summary(receipt["result"], dof, parameters=True)
        entries.append(robot_result_sync._entry(SN, "RP-1", dof, row, datetime.now(UTC)))
    monkeypatch.setattr(store, "report_rows", lambda sn: rows)
    ledger_sync.record_entries(store, SN, entries, origin="PC-01", operator="张三")
    state = ledger_sync.sync_backend(store, api, SN, owner=uid)
    backup = ledger_evidence.sync(store, api, SN, state, uid)
    assert not state["readiness"]["pending"]
    reply = ledger_sync.final_submit(
        store,
        api,
        SN,
        acknowledged=[],
        tester="张三",
        uploader="李四",
        backup=backup,
        expected=ledger_sync.review_basis(state),
        owner=uid,
    )
    assert reply["overall"] == "通过"
    assert len([r for r in reply["report_rows"] if r["display"] == "通过"]) == 12
    assert [r["row_key"] for r in reply["report_rows"] if r["display"] == "通过（不适用）"] == [
        "SYS-011" if dof == 28 else "SYS-013"
    ]
    with app.state.engine.begin() as conn:
        ledger.render_report(conn, reply["report_id"])
        assert reply["motor_checks"]["SYS-004"]["timeouts"] == dof
        assert reply["motor_checks"]["SYS-004"]["request_id"] == receipt["request"]["request_id"]
        pdf = ledger.report_context(conn, reply["report_id"])
        import csv

        from app.services.archive_files import path_for

        with path_for(pdf["csv_path"]).open(encoding="utf-8-sig") as stream:
            csv_rows = list(csv.reader(stream))
        data = next(r for r in csv_rows if r[7] == "SYS-004")[13]
        assert data.count("CAN_TIMEOUT 0 ms") == data.count("PnF0A=") == dof
        pages = (
            subprocess.check_output(
                ["pdftotext", "-layout", str(path_for(pdf["storage_path"])), "-"]
            )
            .decode()
            .strip()
            .split("\f")
        )
        for i, page in enumerate(pages, 1):
            assert SN in page and f"{i:02}" in page and "独立记录，不计入" not in page
        motors = [
            page
            for page in pages
            if "电机核查" in page
            and ("逐台电机" in page or "电机参数" in page or "电机扩展" in page)
        ]
        assert len(motors) >= 6
        for i, r in enumerate(receipt["result"]["rows"]):
            assert all(r["address"] in page for page in motors)
            assert all(str(i * 1000 + n) in "".join(motors) for n in range(3, 14))
        progress = ledger.progress(conn)["items"][0]
        assert (progress["passed"], progress["applicable"], progress["pending"]) == (12, 12, 0)
        assert progress["archive_status"] == "PENDING"
        assert not approvals.basis(conn, SN)
        assert query(conn, "SELECT count(*) FROM mfg_releases").scalar() == 0
        assert (
            query(conn, "SELECT count(*) FROM mfg_outbox WHERE kind='card.ledger_retest'").scalar()
            == 0
        )
    record = http.get("/api/v1/units/" + SN).json()["data"]
    assert record["release_state"] == "NOT_RELEASED"
    assert record["summary_state"] == "PENDING_REVIEW"
    assert record["archives"][0]["report_id"] == reply["report_id"]
    assert (
        record["archives"][0]["tester_name"] == "张三"
        and record["archives"][0]["report_uploader"] == "李四"
    )


def test_single_sync_recovers_local_board_preserving_newer_work(desk, tmp_path):
    http, app, api, _, uid, *_, body = desk
    as_station(app, http, "PC-03")
    with closing(factory_store.FactoryStore(tmp_path / "other")) as other:
        other.set_model_dof(SN, 24)
        other.manual_preview = (SN, "RP-1", "ros2")
        other.save_light_observation(SN, True)
        ledger_sync.ensure(other)
        other.manual_preview = None
        ledger_sync.record_local(other, SN)
        state = ledger_sync.sync_backend(other, api, SN, owner=uid)
        assert not other.board_snapshot(SN)
        if MANUAL_RESTORE:
            assert ledger_evidence.restore(other, api, SN, 1, uid)["recovered"]
        else:
            assert ledger_evidence.probe(other, api, SN)["changed"]
            assert ledger_evidence.automatic(other, api, SN, state, uid)["recovered"]
        assert other.board_snapshot(SN)["executed"] == 17
        assert board.rows(other)["SYS-001"]["verdict"] == "通过"
        assert (
            next(r for r in other.report_rows(SN) if r["row_key"] == "SYS-002")["verdict"] == "通过"
        )
        if MANUAL_RESTORE:
            before = ledger_sync.sync_backend(other, api, SN, owner=uid)
            assert ledger_evidence.restore(other, api, SN, 1, uid)["recovered"]
            after = ledger_sync.sync_backend(other, api, SN, owner=uid)
            assert before["basis_digest"] == after["basis_digest"] == state["basis_digest"]
            assert after["unsent"] == 0
        else:
            assert not ledger_evidence.automatic(other, api, SN, state, uid)
        assert not http.get(BASE).json()["data"]["submissions"]
        clean(app)


def test_same_assessment_review_needs_the_linked_original(business_app, tmp_path, monkeypatch):
    from app.services import board_review
    from rp1_monitor import robot_result_sync

    http, app, login = business_app
    uid = login("MFG_OPERATOR")
    as_station(app, http, "PC-01")
    http.headers["X-RP1-Client-Version"] = "0.4.6+20261224.1"
    api = Client(http)
    assert http.post(BASE + "/identity", json={"robot_id": "RP-1", "archive_id": "arc"}).is_success

    def view(key, report, profile, heads):
        return BoardCheckView("通过" if report else "未检查", "isolated", (), "")

    monkeypatch.setattr(factory_store, "factory_board_view", view)
    with closing(factory_store.FactoryStore(tmp_path / "pair")) as store:
        store.set_model_dof(SN, 24)
        ledger_sync.ensure(store)
        board.capture(store, board.reports(), str(uuid4()))

        def entries():
            return {e["row_key"]: e for e in robot_result_sync._entries(store, SN, "RP-1")}

        pending = entries()
        store.save_report_edits(
            SN, [board.decision(board.rows(store)["SYS-001"])], station_id="PC-01"
        )
        reviewed = entries()
        with store.db:
            robot_result_sync._remember(store, SN, reviewed)
        cid = SN + "#1"
        key = "SYS-001"
        events = [ledger_sync.from_v1(e, cid) for e in [*pending.values(), reviewed[key]]]
        assert http.post(BASE + "/events", json={"events": events}).is_success
        state = http.get(BASE).json()["data"]
        assert state["readiness"]["hard_blockers"] and not state["verified_reviews"]
        projected = ledger.core.project(events, cid)
        proof = board_review.candidate(events, projected)
        assert proof
        tables = ledger_evidence.items(store, SN)
        assert board_review.verified(ledger.core, proof, projected, tables, "RP-1")
        for field in (
            "report_source_history",
            "report_edit_history",
            "board_evidence",
            "robot_result_cache",
        ):
            assert not board_review.verified(
                ledger.core, proof, projected, dict(tables, **{field: []}), "RP-1"
            )
        local = ledger_sync.sync_backend(store, api, SN, owner=uid)
        backup = ledger_evidence.sync(store, api, SN, local, uid)
        assert backup["complete"], backup
        remote = http.get(BASE + "?summaries=false").json()["data"]
        assert remote["verified_reviews"] == [proof["event_id"]]
        assert not remote["readiness"]["hard_blockers"]
        refreshed = ledger_sync.sync_backend(store, api, SN, owner=uid)
        assert remote["basis_digest"] == state["basis_digest"] == refreshed["basis_digest"]
        assert remote["event_count"] == refreshed["event_count"]
        if MANUAL_RESTORE:
            assert "selection_digest" not in refreshed
            assert len(remote["selection_digest"]) == 64
        else:
            assert remote["selection_digest"] == refreshed["selection_digest"]
        clean(app)
