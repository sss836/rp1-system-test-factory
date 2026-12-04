import csv
import io
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from app.config import settings
from app.services.business_db import digest, many, one, query
from app.services.feishu.approval import ApprovalService
from app.services.feishu.connector import FakeEventSource
from app.workers.mfg_worker import inbox_one, run_one, schedule
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from fake_feishu import approval as fake_state
from fake_feishu.main import app as fake

ARCHIVES = "/api/v1/factory/robot-result-archives"


@pytest.fixture
def remote(monkeypatch, business_app):
    for name in ("REVIEW", "RELEASE"):
        monkeypatch.setenv("MFG_APPROVAL_CODE_" + name, str(uuid4()))
    monkeypatch.setenv("MFG_FEISHU_APP_ID", "test-app")
    monkeypatch.setenv("MFG_FEISHU_APP_SECRET", uuid4().hex)
    settings.cache_clear()
    fake_state.events.clear()
    fake_state.instances.clear()
    fake_state.by_uuid.clear()
    fake_state.faults.clear()
    fake_state.subscriptions.clear()
    fake_state.subscribe_calls.clear()
    with TestClient(fake) as client:
        yield connected(client), client, FakeEventSource(client)


def connected(client):
    """A new ApprovalService, as after a process restart, talking to the fake platform."""
    service = ApprovalService()
    service.api.client.close()
    service.api.client = client
    return service


def upload(client, export, all_pass=True):
    meta, raw, _ = export
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    for row in rows[1:]:
        row[15] = "不适用" if row[7] == "SYS-013" else "通过"
        if not all_pass and row[7] == "SYS-007":
            row[15] = "不通过"
    text = io.StringIO()
    csv.writer(text).writerows(rows)
    data = text.getvalue().encode("utf-8-sig")
    response = client.post(
        ARCHIVES,
        params=meta | {"size_bytes": len(data), "sha256": digest(data)},
        content=data,
        headers={"Idempotency-Key": uuid4().hex, "Content-Type": "text/csv"},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def drain(engine, service):
    for _ in range(80):
        if not run_one(engine, service):
            break
    else:
        pytest.fail("工作队列未清空")


def task(engine, kind):
    with engine.connect() as conn:
        return one(
            conn,
            "SELECT * FROM mfg_approval_tasks WHERE kind=:kind ORDER BY created_at DESC LIMIT 1",
            kind=kind,
        )


def decide(remote, engine, t, decision, user, comment=""):
    service, client, events = remote
    result = client.post(
        "/_fake/approvals/" + t["instance_code"] + "/decide",
        json={"decision": decision, "user_id": user, "comment": comment},
    )
    assert result.is_success
    events.tick(engine)
    while inbox_one(engine, service):
        pass
    drain(engine, service)


def test_review_release_and_stale_release_basis(business_app, sample_export, remote):
    client, app, login = business_app
    qa = "test-" + login("MFG_QA")
    operator = login("MFG_OPERATOR")
    engine = app.state.engine
    uid = upload(client, sample_export)
    drain(engine, remote[0])
    review = task(engine, "review")
    assert review["state"] == "PENDING"
    decide(remote, engine, review, "approve", qa, "首次审核")
    assert client.get(ARCHIVES + "/" + uid).json()["data"]["status"] == "APPROVED"
    release = task(engine, "release")
    assert release["state"] == "PENDING"
    second = upload(client, sample_export)
    decide(remote, engine, release, "approve", qa)
    assert task(engine, "release")["state"] == "SUPERSEDED"
    assert client.get("/api/v1/units/000Syn").json()["data"]["release_state"] == "NEEDS_RERELEASE"
    current = task(engine, "review")
    assert str(current["archive_id"]) == second
    decide(remote, engine, current, "approve", qa, "复测审核")
    fresh = task(engine, "release")
    assert fresh["id"] != release["id"]
    decide(remote, engine, fresh, "approve", qa)
    unit = client.get("/api/v1/units/000Syn").json()["data"]
    assert unit["release_state"] == "RELEASED" and len(unit["releases"]) == 1
    assert [a["id"] for a in unit["archives"]] == [second, uid]
    for a, comment in zip(unit["archives"], ["复测审核", "首次审核"], strict=True):
        assert a["submitted_by"] == operator and a["submitter_name"] == "测试用户"
        assert a["review"]["approvers"] == [qa] and a["review"]["comments"] == [comment]
        assert a["review"]["decided_at"] and a["review"]["applied"]
    assert unit["review"] == unit["archives"][0]["review"]
    assert unit["releases"][0]["approvers"] == [qa] and unit["releases"][0]["decided_at"]
    assert second in {entry["id"] for entry in unit["releases"][0]["basis"]}
    with engine.begin() as conn:
        assert (
            one(conn, "SELECT count(*) AS n FROM mfg_approval_decisions WHERE NOT applied")["n"]
            == 1
        )
    assert (
        client.post(ARCHIVES + "/" + uid + "/review", json={"decision": "APPROVE"}).status_code
        == 410
    )


def test_rejection_defects_roles_and_history(business_app, sample_export, remote):
    client, app, login = business_app
    qa = login("MFG_QA")
    login("MFG_OPERATOR")
    uid = upload(client, sample_export, False)
    engine = app.state.engine
    drain(engine, remote[0])
    decide(remote, engine, task(engine, "review"), "reject", "test-" + qa, "需要返工")
    assert client.get(ARCHIVES + "/" + uid).json()["data"]["status"] == "REJECTED"
    defects = client.get("/api/v1/defects").json()["data"]["items"]
    assert {d["source"] for d in defects} == {"auto_fail", "auto_reject"}
    assert all(d["source_kind"] == "simulated" for d in defects)
    assert client.get("/api/v1/defects", params={"sn": "000Syn"}).json()["data"]["items"] == defects
    url = "/api/v1/defects/" + defects[0]["id"]
    assert client.patch(url, json={"state": "OPEN"}).status_code == 403
    login("MFG_QA")
    assert client.patch(url, json={"state": "CLOSED"}).status_code == 409
    assert client.patch(url, json={"state": "OPEN", "disposition": "REWORK"}).is_success
    login("MFG_OPERATOR")
    second = upload(client, sample_export)
    record = client.get(url).json()["data"]
    assert record["source_kind"] == "simulated"
    assert (
        record["state"] == "OPEN" and record["history"][-1]["change"]["retest_archive_id"] == second
    )
    login("MFG_QA")
    assert client.patch(url, json={"state": "CLOSED"}).is_success
    with pytest.raises(DBAPIError), engine.begin() as conn:
        query(conn, "UPDATE mfg_defect_history SET change='{}'")


@pytest.mark.parametrize(
    "result,role,expected", [("approve", "MFG_VIEWER", "FAILED"), ("delete", "MFG_QA", "CANCELED")]
)
def test_missing_event_compensation_unauthorized_and_deleted(
    business_app, sample_export, remote, result, role, expected
):
    client, app, login = business_app
    user = "test-" + login(role)
    login("MFG_OPERATOR")
    uid = upload(client, sample_export)
    engine = app.state.engine
    service, external, _ = remote
    drain(engine, service)
    t = task(engine, "review")
    external.post(
        "/_fake/approvals/" + t["instance_code"] + "/decide",
        json={"decision": result, "user_id": user},
    )
    with engine.begin() as conn:
        query(conn, "UPDATE mfg_approval_tasks SET updated_at=now()-interval '10 minutes'")
        schedule(conn)
    drain(engine, service)
    assert task(engine, "review")["state"] == expected
    assert client.get(ARCHIVES + "/" + uid).json()["data"]["status"] == "PENDING"
    login("MFG_ADMIN")
    listed = client.get("/api/v1/admin/integration/status").json()["data"]["approval_tasks"]
    assert [(x["id"], x["kind"], x["archive_id"], x["state"]) for x in listed] == [
        (str(t["id"]), "review", uid, expected)
    ]
    assert client.post("/api/v1/admin/approval-tasks/" + str(t["id"]) + "/recreate").is_success
    drain(engine, service)
    assert task(engine, "review")["state"] == "PENDING"


def test_retries_definition_concurrency_and_supersession(business_app, sample_export, remote):
    client, app, login = business_app
    qa = "test-" + login("MFG_QA")
    login("MFG_OPERATOR")
    first = upload(client, sample_export)
    service, external, _ = remote
    engine = app.state.engine
    fake_state.faults.add("missing_widget")
    drain(engine, service)
    assert task(engine, "review")["state"] == "PENDING_CREATE" and not fake_state.instances
    with engine.begin() as conn:
        assert one(conn, "SELECT * FROM mfg_outbox WHERE kind='alert.approval_definition_mismatch'")
        query(conn, "UPDATE mfg_outbox SET next_at=now()")
    fake_state.faults.clear()
    fake_state.faults.add("429")
    drain(engine, service)
    assert not fake_state.instances
    fake_state.faults.clear()
    with engine.begin() as conn:
        query(conn, "UPDATE mfg_outbox SET next_at=now()")
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: drain(engine, service), range(2)))
    old = task(engine, "review")
    assert len(fake_state.instances) == 1 and old["state"] == "PENDING"
    upload(client, sample_export)
    drain(engine, service)
    assert fake_state.instances[old["instance_code"]]["status"] == "CANCELED"
    decide(remote, engine, old, "approve", qa)
    assert client.get(ARCHIVES + "/" + first).json()["data"]["status"] == "SUPERSEDED"
    with engine.connect() as conn:
        results = many(
            conn, "SELECT applied FROM mfg_approval_decisions WHERE task_id=:id", id=old["id"]
        )
        assert results and not any(r["applied"] for r in results)


def test_approval_write_routes_are_limited_to_feishu_handoff():
    from app.main import app

    paths = app.openapi()["paths"]
    sensitive = {
        (path, method)
        for path, operations in paths.items()
        for method in operations
        if method in {"post", "put", "patch", "delete"}
        and any(word in path for word in ("review", "release", "approval", "decide"))
        and "/hmi/updates/" not in path
    }
    assert sensitive == {
        ("/api/v1/factory/robot-result-archives/{uid}/review", "post"),
        ("/api/v1/admin/approval-tasks/{uid}/recreate", "post"),
    }


def production_mode(monkeypatch):
    monkeypatch.setenv("MFG_ENV", "prod")
    monkeypatch.setenv("MFG_ACCEPT_SIMULATED", "false")
    settings.cache_clear()


def test_simulated_history_queue_issue_and_late_review(
    business_app, sample_export, remote, monkeypatch
):
    from app.services import approvals
    from app.services.feishu.messages import render_card

    client, app, login = business_app
    qa = "test-" + login("MFG_QA")
    login("MFG_OPERATOR")
    uid = upload(client, sample_export)
    engine = app.state.engine
    with engine.begin() as conn:
        production_mode(monkeypatch)
        event = {"payload": {"archive_id": uid}}
        approvals.queue_review(conn, remote[0], event)
        assert not one(conn, "SELECT id FROM mfg_approval_tasks")
        monkeypatch.setenv("MFG_ENV", "test")
        settings.cache_clear()
        approvals.queue_review(conn, remote[0], event)
        original = one(conn, "SELECT * FROM mfg_approval_tasks")
        production_mode(monkeypatch)
        approvals.issue(conn, remote[0], original["id"])
        assert one(conn, "SELECT state FROM mfg_approval_tasks")["state"] == "SUPERSEDED"
        assert not fake_state.instances

    monkeypatch.setenv("MFG_ENV", "test")
    monkeypatch.setenv("MFG_ACCEPT_SIMULATED", "true")
    settings.cache_clear()
    uid = upload(client, sample_export)
    drain(engine, remote[0])
    review = task(engine, "review")
    import json

    form = json.loads(fake_state.instances[review["instance_code"]]["form"])
    assert any(f["value"].startswith("【模拟数据 simulated】") for f in form)
    with engine.connect() as conn:
        payload = one(conn, "SELECT payload FROM mfg_outbox WHERE kind='card.review_pending'")[
            "payload"
        ]
        assert render_card("card.review_pending", payload)["header"]["title"]["content"].startswith(
            "【模拟数据"
        )
    production_mode(monkeypatch)
    decide(remote, engine, review, "approve", qa)
    with engine.connect() as conn:
        assert (
            one(conn, "SELECT status FROM mfg_result_archives WHERE id=:id", id=uid)["status"]
            == "PENDING"
        )
        assert one(
            conn,
            "SELECT applied,apply_note FROM mfg_approval_decisions WHERE task_id=:id",
            id=review["id"],
        ) == {"applied": False, "apply_note": "simulated_in_production"}
        assert approvals.basis(conn, "000Syn") is None


def test_pending_simulated_release_is_ineligible_in_production(
    business_app, sample_export, remote, monkeypatch
):
    import json

    from app.services import approvals

    client, app, login = business_app
    qa = "test-" + login("MFG_QA")
    login("MFG_OPERATOR")
    engine = app.state.engine
    upload(client, sample_export)
    drain(engine, remote[0])
    decide(remote, engine, task(engine, "review"), "approve", qa)
    release = task(engine, "release")
    form = json.loads(fake_state.instances[release["instance_code"]]["form"])
    assert any(f["id"] == "widget_basis" and "【模拟数据 simulated】" in f["value"] for f in form)
    with engine.begin() as conn:
        transaction = conn.begin_nested()
        query(conn, "UPDATE mfg_units SET latest = latest - 'SYS-001' WHERE sn='000Syn'")
        assert approvals.basis(conn, "000Syn") is None
        transaction.rollback()
    production_mode(monkeypatch)
    # The old materialized summary still says ALL_PASS at this point.
    with engine.begin() as conn:
        assert approvals.basis(conn, "000Syn") is None
    decide(remote, engine, release, "approve", qa)
    with engine.connect() as conn:
        assert not one(conn, "SELECT id FROM mfg_releases")
        assert (
            one(
                conn,
                "SELECT applied FROM mfg_approval_decisions WHERE task_id=:id",
                id=release["id"],
            )["applied"]
            is False
        )
        unit = one(conn, "SELECT summary_state,release_state FROM mfg_units WHERE sn='000Syn'")
        assert unit["summary_state"] == "TESTING" and unit["release_state"] != "RELEASED"


def test_plan_model_and_source_never_borrow_passing_projects(business_app, sample_export, remote):
    from app.services import approvals
    from app.services.production import recompute
    from app.services.result_csv import FIELDS, SYS_NAMES

    client, app, login = business_app
    qa = "test-" + login("MFG_QA")
    login("MFG_OPERATOR")
    engine = app.state.engine
    upload(client, sample_export)
    drain(engine, remote[0])
    decide(remote, engine, task(engine, "review"), "approve", qa)
    old = task(engine, "release")
    sn = "000Syn"
    # Synthetic fixture for the real-source branch of the protocol, sent only to the in-process test app.
    meta = sample_export[0] | {"source_kind": "real", "reason": "隔离测试夹具"}

    def one_project(model):
        buf = io.StringIO(newline="")
        csv.writer(buf).writerows(
            [
                FIELDS,
                [
                    uuid4().hex,
                    "PC-01",
                    sn,
                    model,
                    "SYS",
                    "工厂",
                    "项目",
                    "SYS-001",
                    "",
                    SYS_NAMES["SYS-001"],
                    "",
                    "",
                    "",
                    "隔离测试夹具",
                    "",
                    "通过",
                    "",
                ],
            ]
        )
        raw = buf.getvalue().encode("utf-8-sig")
        response = client.post(
            ARCHIVES,
            params=meta | {"size_bytes": len(raw), "sha256": digest(raw)},
            content=raw,
            headers={"Content-Type": "text/csv", "Idempotency-Key": uuid4().hex},
        )
        assert response.status_code == 201, response.text
        return response.json()["data"]["id"]

    one_project("24轴")
    decide(remote, engine, old, "approve", qa)
    decide(remote, engine, task(engine, "review"), "approve", qa)
    with engine.begin() as conn:
        assert not approvals.basis(conn, sn)
        unit = one(conn, "SELECT counts,release_state FROM mfg_units WHERE sn=:sn", sn=sn)
        assert unit["counts"]["通过"] == 1 and unit["release_state"] != "RELEASED"
    login("MFG_PLANNER")
    order = client.post(
        "/api/v1/work-orders", json={"order_no": "FIXTURE", "model": "28轴", "planned_qty": 1}
    ).json()["data"]
    batch = client.post(
        "/api/v1/work-orders/" + order["id"] + "/sn-import",
        files={"file": ("plan.csv", ("SN\n" + sn + "\n").encode())},
    ).json()["data"]
    assert client.post("/api/v1/sn-import-batches/" + batch["id"] + "/confirm").is_success
    drain(engine, remote[0])
    unit = client.get("/api/v1/units/" + sn).json()["data"]
    assert unit["model"] == "28轴" and unit["binding_state"] == "CONFLICT"
    assert unit["counts"]["通过"] == 0
    login("MFG_OPERATOR")
    one_project("28轴")
    with engine.begin() as conn:
        recompute(conn, sn)
        assert not approvals.basis(conn, sn)
        unit = one(conn, "SELECT model,binding_state,counts FROM mfg_units WHERE sn=:sn", sn=sn)
        assert (
            unit["model"] == "28轴"
            and unit["binding_state"] == "CONFLICT"
            and unit["counts"]["通过"] == 1
        )


def test_review_uses_frozen_rows_and_later_full_submission_replaces_entire_snapshot(
    business_app, sample_export, remote
):
    import json

    client, app, login = business_app
    engine = app.state.engine
    qa = "test-" + login("MFG_QA")
    actor1 = login("MFG_OPERATOR")
    first = upload(client, sample_export)
    drain(engine, remote[0])
    decide(remote, engine, task(engine, "review"), "approve", qa, "原审核")
    actor2 = login("MFG_OPERATOR")
    meta, raw, _ = sample_export
    original = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))

    def submit(route, station, actual, observed, verdict, model="24轴", robot_id=meta["robot_id"]):
        row = next(r.copy() for r in original[1:] if r[7] == "SYS-002")
        row[0], row[1], row[3], row[10], row[11], row[13], row[15] = (
            uuid4().hex,
            station,
            model,
            observed,
            observed,
            actual,
            verdict,
        )
        stream = io.StringIO(newline="")
        csv.writer(stream).writerows([original[0], row])
        data = stream.getvalue().encode("utf-8-sig")
        return client.post(
            route,
            params=meta
            | dict(source_id=station, size_bytes=len(data), sha256=digest(data), robot_id=robot_id),
            content=data,
            headers={"Content-Type": "text/csv", "Idempotency-Key": uuid4().hex},
        )

    res = submit(ARCHIVES + "/partial", "PC-02", "按原始记录复查", "2020-01-01T01:00:00Z", "不通过")
    assert res.status_code == 201, res.text
    partial = res.json()["data"]["id"]
    drain(engine, remote[0])
    review = task(engine, "review")
    form = {
        f["id"]: f["value"]
        for f in json.loads(fake_state.instances[review["instance_code"]]["form"])
    }
    assert "通过 11" in form["widget_summary"] and "不通过 1" in form["widget_summary"]
    assert "SYS-002" in form["widget_fail_items"] and partial in form["widget_detail_url"]
    decide(remote, engine, review, "approve", qa, "已核实复查依据")
    with engine.connect() as conn:
        assert (
            one(conn, "SELECT summary_state FROM mfg_units WHERE sn='000Syn'")["summary_state"]
            == "HAS_FAIL"
        )

    # A full upload on a third workstation can explicitly select earlier measured results.
    res = submit(ARCHIVES, "PC-03", "完整提交", "2019-01-01T01:00:00Z", "中断")
    assert res.status_code == 201, res.text
    last = res.json()["data"]["id"]
    wrong = submit(
        ARCHIVES, "PC-03", "另一台机器人", "2019-01-01T01:00:00Z", "通过", robot_id="other"
    )
    assert wrong.status_code == 409
    drain(engine, remote[0])
    unit = client.get("/api/v1/units/000Syn").json()["data"]
    assert (
        unit["latest"]["SYS-002"]["archive_id"] == last
        and unit["latest"]["SYS-002"]["verdict"] == "中断"
    )
    assert unit["latest"]["SYS-001"]["verdict"] == "未测试"
    assert unit["release_state"] != "RELEASED"
    assert client.get(ARCHIVES + "/" + first).json()["data"]["review"]["comments"] == ["原审核"]
    frozen = client.get(ARCHIVES + "/" + partial).json()["data"]
    assert (
        frozen["review"]["comments"] == ["已核实复查依据"] and len(frozen["effective_rows"]) == 32
    )
    assert {r["submitted_by"] for r in frozen["effective_rows"]} == {actor1, actor2}
    rows = client.get(ARCHIVES + "/" + last).json()["data"]["rows"]
    assert len(rows) == 1 and rows[0]["row_version"] == 3

    # A full archive on the same robot with a conflicting model stays in its own review scope.
    other_model = submit(
        ARCHIVES, "PC-03", "机型冲突", "2019-01-01T01:00:00Z", "不通过", model="28轴"
    )
    assert other_model.status_code == 201, other_model.text
    second_model = other_model.json()["data"]["id"]
    drain(engine, remote[0])
    with engine.connect() as conn:
        active = many(
            conn,
            "SELECT archive_id FROM mfg_approval_tasks WHERE kind='review' AND state='PENDING'",
        )
        assert {str(row["archive_id"]) for row in active} == {last, second_model}
    detail = client.get("/api/v1/units/000Syn").json()["data"]
    assert (
        detail["binding_state"] == "CONFLICT" and detail["latest"]["SYS-002"]["archive_id"] == last
    )
    filtered = client.get(
        ARCHIVES, params={"robot_id": meta["robot_id"], "serial_number": "000Syn"}
    )
    assert len(filtered.json()["data"]["items"]) == 4
    assert (
        client.get(ARCHIVES, params={"robot_id": "other", "serial_number": "000Syn"}).json()[
            "data"
        ]["items"]
        == []
    )


def test_non_feishu_person_submits_and_backend_creates_approval(
    business_app, sample_export, remote, monkeypatch
):
    import json
    import secrets

    admin, app, login = business_app
    login("MFG_ADMIN")
    pw = secrets.token_urlsafe(20)
    body = {
        "username": "operator.new",
        "password": pw,
        "name": "新测试员",
        "roles": ["MFG_OPERATOR"],
        "reason": "测试",
    }
    uid = admin.post("/api/v1/admin/users", json=body).json()["data"]["id"]
    native = TestClient(app, base_url="https://localhost")
    assert (
        native.post(
            "/api/v1/auth/login", json={"username": "operator.new", "password": pw}
        ).status_code
        == 200
    )
    native.headers["X-CSRF-Token"] = native.cookies["rp1_csrf"]
    archive = upload(native, sample_export)
    monkeypatch.setenv("MFG_APPROVAL_INITIATOR_USER_ID", "fixture-approved-proxy")
    drain(app.state.engine, remote[0])
    t = task(app.state.engine, "review")
    assert str(t["initiator_user_id"]) == uid and str(t["archive_id"]) == archive
    instance = fake_state.instances[t["instance_code"]]
    assert instance["user_id"] == "fixture-approved-proxy"
    form = {f["id"]: f["value"] for f in json.loads(instance["form"])}
    assert "新测试员" in form["widget_summary"]
    assert native.get(ARCHIVES + "/" + archive).json()["data"]["submitted_by"] == uid


def export_for(sample_export, sn):
    meta, raw, trace = sample_export
    return meta, raw.replace(b"000Syn", sn.encode()), trace


def subscribed(engine):
    with engine.connect() as conn:
        return one(conn, "SELECT detail FROM mfg_integration_state WHERE name='subscribed.review'")


@pytest.mark.parametrize("already_subscribed", [False, True])
def test_subscription_is_made_once_and_survives_restart(
    business_app, sample_export, remote, already_subscribed
):
    """T10: first subscription, an existing one (HTTP 400 / 1390007) and a restarted process."""
    client, app, login = business_app
    login("MFG_OPERATOR")
    service, external, _ = remote
    engine = app.state.engine
    code = service.code("review")
    if already_subscribed:
        # Subscribed earlier, e.g. by hand in the API console or by a previous release.
        fake_state.subscriptions.add(code)
    upload(client, export_for(sample_export, "000T10a"))
    drain(engine, service)
    assert task(engine, "review")["state"] == "PENDING"
    assert fake_state.subscribe_calls == [code]
    assert subscribed(engine) == {"detail": code}

    # The fake answers a repeat exactly like Feishu.
    repeat = external.post("/open-apis/approval/v4/approvals/" + code + "/subscribe")
    assert repeat.status_code == 400 and repeat.json()["code"] == 1390007
    fake_state.subscribe_calls.clear()

    # A restarted process has no in-memory expiry and reads the stored subscription.
    restarted = connected(external)
    upload(client, export_for(sample_export, "000T10b"))
    drain(engine, restarted)
    latest = task(engine, "review")
    assert latest["sn"] == "000T10b" and latest["state"] == "PENDING"
    assert fake_state.subscribe_calls == []
    assert len(fake_state.instances) == 2


def test_feishu_error_keeps_code_and_message_only(remote):
    from app.services.feishu.client import FeishuError

    service, _, _ = remote
    code = service.code("review")
    service.call("POST", "approvals/" + code + "/subscribe")
    with pytest.raises(FeishuError) as raised:
        service.call("POST", "approvals/" + code + "/subscribe")
    exc = raised.value
    assert (exc.code, exc.response_status) == ("feishu_unavailable", 400)
    assert (exc.feishu_code, exc.feishu_msg) == (1390007, "subscription existed")
    assert "test-app" not in repr(vars(exc)) and "Bearer" not in repr(vars(exc))


def test_cancel_uses_tenant_user_id(business_app, sample_export, remote):
    client, app, login = business_app
    login("MFG_OPERATOR")
    service, _, _ = remote
    engine = app.state.engine
    upload(client, sample_export)
    drain(engine, service)
    old = task(engine, "review")
    upload(client, sample_export)
    drain(engine, service)
    cancelled = fake_state.instances[old["instance_code"]]
    assert cancelled["status"] == "CANCELED"
    assert cancelled["task_list"][0]["user_id"] == cancelled["user_id"]
    with engine.connect() as conn:
        row = one(conn, "SELECT state,last_error FROM mfg_approval_tasks WHERE id=:id", id=old["id"])
    assert row == {"state": "SUPERSEDED", "last_error": None}


LOOKUP_URL = "http://api:8000/api/v1/internal/feishu-identities"


class Platform:
    """Stand-in for the platform's signed /api/v1/internal/feishu-identities (T15 item 7)."""

    def __init__(self, key):
        self.key = key
        self.accounts = {}
        self.fault = None

    def bind(self, feishu, *, enabled=True, review=True, release=True):
        uid = str(uuid4())
        self.accounts[feishu] = {
            "feishu_user_id": feishu,
            "user_id": uid,
            "username": feishu,
            "display_name": "平台审核人",
            "role": "FACTORY_REVIEWER",
            "enabled": enabled,
            "must_change_password": False,
            "mfg_roles": ["MFG_ADMIN"] if enabled else [],
            "permissions": {"review": enabled and review, "release": enabled and release},
        }
        return uid

    def __call__(self, request):
        import json
        import time

        import httpx
        from app.core.internal_hmac import REQUEST_HEADER, request_signature

        if self.fault == "down":
            raise httpx.ConnectError("refused", request=request)
        header = request.headers.get(REQUEST_HEADER, "")
        issued = int(header.split(".")[1])
        expected = request_signature(self.key, "POST", request.url.path, request.content, issued)
        if self.fault == "reject" or header != expected or abs(time.time() - issued) > 30:
            return httpx.Response(401, json={"error": {"code": "internal_signature_invalid"}})
        ids = json.loads(request.content)["feishu_user_ids"]
        items = [self.accounts[i] for i in ids if i in self.accounts]
        return httpx.Response(200, json={"data": {"items": items}})


@pytest.fixture
def platform(remote, monkeypatch, tmp_path):
    import httpx
    from app.core import internal_hmac
    from app.services import approver_directory

    key = uuid4().hex.encode()
    secret = tmp_path / "internal_identity_secret"
    secret.write_bytes(key + b"\n")
    monkeypatch.setenv("MFG_INTERNAL_IDENTITY_SECRET_FILE", str(secret))
    monkeypatch.setenv("MFG_APPROVER_LOOKUP_URL", LOOKUP_URL)
    settings.cache_clear()
    internal_hmac.secret.cache_clear()
    fake_platform = Platform(key)
    transport = httpx.MockTransport(fake_platform)
    monkeypatch.setattr(approver_directory, "client", httpx.Client(transport=transport))
    yield fake_platform
    internal_hmac.secret.cache_clear()


def decisions(engine):
    with engine.connect() as conn:
        return many(
            conn,
            "SELECT detail FROM mfg_audit WHERE action='approval.decision' ORDER BY id",
        )


def test_platform_binding_is_the_only_approver_source(
    business_app, sample_export, remote, platform
):
    client, app, login = business_app
    local_qa = "test-" + login("MFG_QA")
    login("MFG_OPERATOR")
    engine = app.state.engine
    reviewer = platform.bind("fs-reviewer")
    uid = upload(client, sample_export)
    drain(engine, remote[0])
    # A local MFG_QA row no longer authorizes anyone at the site.
    decide(remote, engine, task(engine, "review"), "approve", local_qa)
    failed = task(engine, "review")
    assert (failed["state"], failed["last_error"]) == ("FAILED", "approver_unbound")
    assert client.get(ARCHIVES + "/" + uid).json()["data"]["status"] == "PENDING"
    login("MFG_ADMIN")
    assert client.post("/api/v1/admin/approval-tasks/" + str(failed["id"]) + "/recreate").is_success
    drain(engine, remote[0])
    decide(remote, engine, task(engine, "review"), "approve", "fs-reviewer", "平台审核")
    assert client.get(ARCHIVES + "/" + uid).json()["data"]["status"] == "APPROVED"
    decide(remote, engine, task(engine, "release"), "approve", "fs-reviewer")
    assert client.get("/api/v1/units/000Syn").json()["data"]["release_state"] == "RELEASED"
    assert [d["detail"] for d in decisions(engine)] == [
        {"status": "APPROVED", "applied": False, "reason": "approver_unbound", "approver_accounts": []},
        {"status": "APPROVED", "applied": True, "reason": None, "approver_accounts": [reviewer]},
        {"status": "APPROVED", "applied": True, "reason": None, "approver_accounts": [reviewer]},
    ]
    with engine.connect() as conn:
        alert = one(conn, "SELECT payload FROM mfg_outbox WHERE kind='alert.approval_rejected_by_system'")
    assert alert["payload"]["reason"] == "approver_unbound"


@pytest.mark.parametrize(
    "grant,reason",
    [({"enabled": False}, "approver_disabled"), ({"review": False}, "approver_role_invalid")],
)
def test_platform_refuses_disabled_or_unpermitted_approvers(
    business_app, sample_export, remote, platform, grant, reason
):
    client, app, login = business_app
    login("MFG_OPERATOR")
    engine = app.state.engine
    platform.bind("fs-someone", **grant)
    uid = upload(client, sample_export)
    drain(engine, remote[0])
    decide(remote, engine, task(engine, "review"), "approve", "fs-someone")
    assert (task(engine, "review")["state"], task(engine, "review")["last_error"]) == ("FAILED", reason)
    assert client.get(ARCHIVES + "/" + uid).json()["data"]["status"] == "PENDING"


def test_platform_outage_records_nothing_and_retries(business_app, sample_export, remote, platform):
    client, app, login = business_app
    login("MFG_OPERATOR")
    engine = app.state.engine
    service, external, events = remote
    platform.bind("fs-reviewer")
    uid = upload(client, sample_export)
    drain(engine, service)
    t = task(engine, "review")
    external.post(
        "/_fake/approvals/" + t["instance_code"] + "/decide",
        json={"decision": "approve", "user_id": "fs-reviewer", "comment": ""},
    )
    # Wrong secret: the compensation poll fails and alerts at once (configuration error).
    platform.fault = "reject"
    with engine.begin() as conn:
        query(conn, "UPDATE mfg_approval_tasks SET updated_at=now()-interval '10 minutes'")
        schedule(conn)
    drain(engine, service)
    with engine.connect() as conn:
        assert one(conn, "SELECT 1 AS n FROM mfg_outbox WHERE kind='alert.approver_lookup_rejected'")
    # Platform down: the event waits in the inbox with the error code.
    platform.fault = "down"
    events.tick(engine)
    while inbox_one(engine, service):
        pass
    with engine.connect() as conn:
        inbox = one(conn, "SELECT processed_at,error FROM mfg_feishu_inbox")
        assert one(conn, "SELECT count(*) AS n FROM mfg_approval_decisions")["n"] == 0
    assert inbox == {"processed_at": None, "error": "approver_lookup_unavailable"}
    assert task(engine, "review")["state"] == "PENDING"
    assert client.get(ARCHIVES + "/" + uid).json()["data"]["status"] == "PENDING"
    # Back again: the retried event applies the decision once.
    platform.fault = None
    with engine.begin() as conn:
        query(conn, "UPDATE mfg_feishu_inbox SET next_at=now()")
        query(conn, "UPDATE mfg_outbox SET next_at=now() WHERE done_at IS NULL AND failed_at IS NULL")
    while inbox_one(engine, service):
        pass
    drain(engine, service)
    assert client.get(ARCHIVES + "/" + uid).json()["data"]["status"] == "APPROVED"
    with engine.connect() as conn:
        assert one(conn, "SELECT count(*) AS n FROM mfg_approval_decisions")["n"] == 1
