"""Robot test ledger: shared records across desktops, final submission, report PDF and Feishu card."""

import json
from uuid import uuid4

import pytest
from app.core.auth import digest as session_digest
from app.services import ledger_core as core
from app.services import robot_ledger
from app.services.business_db import many, one, query
from app.services.ledger_report_pdf import report_text
from test_approvals import drain
from test_approvals import remote as remote

from fake_feishu import approval as fake_state

SN = "RP1LEDGER01"
CYCLE = SN + "#1"
BASE = "/api/v1/factory/robot-ledgers/"
ALL_ROWS = [code for code, _ in robot_ledger.PROJECT_ROWS]


def as_station(app, client, workstation):
    with app.state.engine.begin() as conn:
        query(
            conn,
            "UPDATE mfg_sessions SET workstation=:ws WHERE id_hash=:hash",
            ws=workstation,
            hash=session_digest(client.cookies["rp1_session"]),
        )


def event(row_key, verdict="通过", *, kind="measurement", wall=1000, origin="PC-01", parents=(), dof=28, cycle=CYCLE):
    return core.make_event(
        sn=SN,
        cycle_id=cycle,
        row_key=row_key,
        kind=kind,
        verdict=verdict,
        hlc=[wall, 0, origin],
        parents=list(parents),
        origin=origin,
        operator="" if kind == "measurement" else "执行者",
        summary={"row": {"model_dof": dof, "source_kind": "ros2", "actual_result": "原始实测摘要：电流异常"}},
    )


def post(client, events, sn=SN):
    return client.post(BASE + sn + "/events", json={"events": events})


def submit(client, ledger, acknowledged, key=None):
    return client.post(
        f"{BASE}{SN}/cycles/{ledger['cycle']['n']}/final-submissions",
        json={
            "basis_digest": ledger["basis_digest"],
            "event_count": ledger["event_count"],
            "acknowledged_rows": acknowledged,
            "ack_note": "执行者确认仍生成报告",
        },
        headers={"Idempotency-Key": key or uuid4().hex},
    )


def read(client, sn=SN):
    response = client.get(BASE + sn)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_any_desktop_reads_and_extends_the_same_records(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    as_station(app, client, "PC-01")
    first = [event("SYS-001"), event("SYS-007", "不通过", wall=1100)]
    response = post(client, first)
    assert response.status_code == 200, response.text
    assert response.json()["data"] | {"basis_digest": None} == {
        "cycle_id": CYCLE, "cycle_state": "OPEN", "accepted": 2, "duplicates": 0,
        "event_count": 2, "basis_digest": None,
    }

    # Another desktop, another operator: reads everything, re-sends what it holds, adds a retest.
    login("MFG_OPERATOR")
    as_station(app, client, "PC-02")
    ledger = read(client)
    assert {e["event_id"] for e in ledger["events"]} == {e["event_id"] for e in first}
    retest = event("SYS-007", "通过", wall=900, origin="PC-02", parents=[first[1]["event_id"]])
    response = post(client, first + [retest])
    assert response.json()["data"]["accepted"] == 1
    assert response.json()["data"]["duplicates"] == 2
    rows = {r["row_key"]: r for r in read(client)["rows"]}
    # The causal retest wins although its wall clock is earlier.
    assert rows["SYS-007"]["original"] == "通过"
    assert rows["SYS-011"]["display"] == "通过（不适用）"  # 28-axis model from the event summaries

    with app.state.engine.connect() as conn:
        progress = one(conn, "SELECT * FROM mfg_ledger_progress WHERE cycle_id=:c", c=CYCLE)
    assert (progress["passed"], progress["pending"], progress["last_station"]) == (2, 10, "PC-02")

    tampered = dict(first[0], verdict="不通过")
    response = post(client, [tampered])
    assert (response.status_code, response.json()["error"]["code"]) == (409, "ledger_integrity")
    response = client.post(BASE + SN + "/events", json={"events": first, "station_id": "PC-09"})
    assert response.json()["error"]["code"] == "workstation_mismatch"


def test_final_submission_report_and_feishu(business_app, remote, monkeypatch):
    client, app, login = business_app
    monkeypatch.setenv("MFG_CHAT_LINE", "fake-line")
    monkeypatch.setenv("MFG_CHAT_QA", "fake-qa")
    fake_state.messages.clear()
    login("MFG_OPERATOR")
    as_station(app, client, "PC-01")
    events = [event(code, "不适用" if code == "SYS-011" else "通过", wall=1000 + i) for i, code in enumerate(ALL_ROWS)]
    events[ALL_ROWS.index("SYS-007")] = event("SYS-007", "不通过", wall=5000)
    assert post(client, events).status_code == 200
    ledger = read(client)
    assert ledger["readiness"]["pending"] == [{"row_key": "SYS-007", "name": "远程急停", "verdict": "不通过"}]

    stale = submit(client, ledger | {"event_count": ledger["event_count"] - 1}, ["SYS-007"])
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "ledger_basis_stale")
    missing_ack = submit(client, ledger, [])
    assert (missing_ack.status_code, missing_ack.json()["error"]["code"]) == (422, "ledger_ack_mismatch")

    key = uuid4().hex
    response = submit(client, ledger, ["SYS-007"], key)
    assert response.status_code == 201, response.text
    receipt = response.json()["data"]
    assert receipt["overall"] == "部分功能待测试" and receipt["revision"] == 1
    shown = {row["row_key"]: row["display"] for row in receipt["report_rows"]}
    assert shown["SYS-007"] == "待测试" and shown["SYS-011"] == "通过（不适用）"
    assert "不通过" not in json.dumps(receipt["report_rows"], ensure_ascii=False)
    # Same key or same basis: the same receipt, no second revision.
    assert submit(client, ledger, ["SYS-007"], key).json()["data"] == receipt
    assert submit(client, ledger, ["SYS-007"]).json()["data"]["submission_id"] == receipt["submission_id"]

    engine = app.state.engine
    drain(engine, remote[0])
    with engine.connect() as conn:
        report = one(conn, "SELECT * FROM mfg_ledger_reports WHERE id=:id", id=receipt["report_id"])
        context = robot_ledger.report_context(conn, receipt["report_id"])
        submission = one(conn, "SELECT effective_rows FROM mfg_ledger_submissions WHERE id=:id", id=receipt["submission_id"])
    assert report["state"] == "RENDERED"
    # The snapshot keeps the original verdict; the printed text does not.
    assert submission["effective_rows"]["SYS-007"]["verdict"] == "不通过"
    printed = json.dumps(report_text(context), ensure_ascii=False)
    assert "不通过" not in printed and "部分功能待测试" in printed and "原始实测摘要" not in printed

    pdf = client.get(f"{BASE}{SN}/reports/{receipt['report_id']}.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert client.get(f"{BASE}OTHER/reports/{receipt['report_id']}.pdf").status_code == 404

    sent = remote[1].get("/_fake/messages").json()["items"]
    cards = [json.loads(m["content"]) for m in sent]
    titles = sorted(c["header"]["title"]["content"] for c in cards)
    assert titles == ["整机复测提醒", "整机测试报告已生成", "整机测试报告已生成"]
    report_cards = [c for c in cards if c["header"]["title"]["content"] == "整机测试报告已生成"]
    assert all("不通过" not in json.dumps(c, ensure_ascii=False) for c in report_cards)
    assert any(".pdf" in json.dumps(c) for c in report_cards)
    retest = next(c for c in cards if c["header"]["title"]["content"] == "整机复测提醒")
    assert "原结论：不通过" in json.dumps(retest, ensure_ascii=False)
    # The executor who submitted with pending items is @mentioned; report cards mention no one.
    with engine.connect() as conn:
        executor = one(
            conn,
            "SELECT u.feishu_user_id FROM mfg_ledger_submissions s JOIN mfg_users u ON u.id=s.executor_id WHERE s.id=:id",
            id=receipt["submission_id"],
        )["feishu_user_id"]
    assert executor and {"tag": "markdown", "content": f'<at id="{executor}"></at>'} in retest["elements"]
    assert all("<at " not in json.dumps(c) for c in report_cards)
    assert next(m for m in sent if "整机复测提醒" in m["content"])["receive_id"] == "fake-line"
    listing = client.get(f"{BASE}{SN}/reports").json()["data"]["items"]
    assert listing[0]["notification"]["state"] == "SENT"

    # Draining again never sends twice (outbox dedupe + Feishu uuid).
    drain(engine, remote[0])
    assert len(remote[1].get("/_fake/messages").json()["items"]) == 3
    login("MFG_QA")
    again = client.post(f"{BASE}reports/{receipt['report_id']}/resend", json={"reason": "群里没看到"})
    assert (again.status_code, again.json()["error"]["code"]) == (409, "ledger_already_sent")


def test_new_records_after_submission_need_a_new_revision(business_app, remote):
    client, app, login = business_app
    login("MFG_OPERATOR")
    as_station(app, client, "PC-01")
    events = [event(code, "不适用" if code == "SYS-011" else "通过", wall=1000 + i) for i, code in enumerate(ALL_ROWS)]
    post(client, events)
    first = submit(client, read(client), []).json()["data"]
    assert first["overall"] == "通过"
    late = event("SYS-001", "通过", wall=9000, origin="PC-03", parents=[events[0]["event_id"]])
    post(client, [late])
    state = client.get(BASE + "progress", params={"sn": SN}).json()["data"]["items"][0]
    assert state["submission_state"] == "NEW_RECORDS_AFTER_SUBMISSION"
    assert state["formal_statistics_eligible"] is False
    second = submit(client, read(client), []).json()["data"]
    assert second["revision"] == 2
    drain(app.state.engine, remote[0])
    with app.state.engine.connect() as conn:
        rendered = many(conn, "SELECT state FROM mfg_ledger_reports")
    assert [r["state"] for r in rendered] == ["RENDERED", "RENDERED"]


def test_conflicting_manual_verdicts_block_submission(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    a = event("SYS-002", "通过", kind="manual", origin="PC-01")
    b = event("SYS-002", "不通过", kind="manual", wall=1001, origin="PC-02")
    post(client, [a, b])
    ledger = read(client)
    assert ledger["readiness"]["hard_blockers"][0]["row_key"] == "SYS-002"
    pending = [row["row_key"] for row in ledger["readiness"]["pending"]]
    response = submit(client, ledger, pending)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "ledger_conflict")


def test_cycles_are_opened_online_by_managers_only(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    post(client, [event(code, "不适用" if code == "SYS-011" else "通过", wall=i) for i, code in enumerate(ALL_ROWS)])
    # Events for a cycle the platform never opened are refused.
    response = post(client, [event("SYS-001", cycle=SN + "#2")])
    assert response.json()["error"]["code"] == "ledger_cycle_unknown"
    assert client.post(BASE + SN + "/cycles", json={"reason": "返修复测"}).status_code == 403
    login("MFG_QA")
    response = client.post(BASE + SN + "/cycles", json={"reason": "返修复测"})
    assert response.json()["error"]["code"] == "ledger_cycle_open"
    login("MFG_OPERATOR")
    submit(client, read(client), [])
    login("MFG_ADMIN")
    response = client.post(BASE + SN + "/cycles", json={"reason": "返修复测"})
    assert response.status_code == 201 and response.json()["data"]["cycle_id"] == SN + "#2"
    login("MFG_OPERATOR")
    closed = post(client, [event("SYS-002", wall=77)])
    assert closed.json()["error"]["code"] == "ledger_cycle_closed"
    assert post(client, [event("SYS-002", cycle=SN + "#2")]).status_code == 200
    with app.state.engine.begin() as conn, pytest.raises(Exception):
        query(conn, "DELETE FROM mfg_ledger_events")


def test_identity_after_reimage_and_board_replacement(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    url = BASE + SN + "/identity"
    body = {"robot_id": "robot-1", "hw_fingerprint": "hw-a", "os_instance_id": "os-1", "archive_id": "arc-1"}
    assert client.post(url, json=body).json()["data"]["change"] == "BIND"
    found = client.get(BASE + "lookup", params={"hw_fingerprint": "hw-a"}).json()["data"]["items"]
    assert [x["sn"] for x in found] == [SN]
    # Reimaged robot: new OS instance and archive; compare-and-set on the archive the desktop saw.
    stale = client.post(url, json=body | {"os_instance_id": "os-2", "archive_id": "arc-2"})
    assert stale.json()["error"]["code"] == "ledger_identity_stale"
    reimaged = client.post(url, json=body | {"os_instance_id": "os-2", "archive_id": "arc-2", "expected_archive_id": "arc-1"})
    assert reimaged.json()["data"]["change"] == "OS_REIMAGED"
    swap = body | {"hw_fingerprint": "hw-b", "os_instance_id": "os-2", "archive_id": "arc-3", "expected_archive_id": "arc-2"}
    assert client.post(url, json=swap).json()["error"]["code"] == "ledger_reason_required"
    assert client.post(url, json=swap | {"reason": "更换主控"}).json()["data"]["change"] == "BOARD_REPLACED"
    other = client.post(BASE + "RP1OTHER/identity", json=body | {"hw_fingerprint": "hw-b"})
    assert other.json()["error"]["code"] == "ledger_hw_bound_elsewhere"
    with app.state.engine.connect() as conn:
        history = many(conn, "SELECT change FROM mfg_ledger_identity_history WHERE sn=:sn ORDER BY id", sn=SN)
    assert [h["change"] for h in history] == ["BIND", "OS_REIMAGED", "BOARD_REPLACED"]


def test_simulated_events_are_refused_in_production(business_app, monkeypatch):
    from app.config import settings

    client, app, login = business_app
    login("MFG_OPERATOR")
    monkeypatch.setenv("MFG_ACCEPT_SIMULATED", "false")
    settings.cache_clear()
    simulated = core.make_event(
        sn=SN, cycle_id=CYCLE, row_key="SYS-001", kind="measurement", verdict="通过",
        hlc=[1, 0, "PC"], origin="PC", summary={"row": {"source_kind": "simulated"}},
    )
    assert post(client, [simulated]).json()["error"]["code"] == "simulated_not_accepted"


def test_desktop_summaries_round_trip_byte_exact(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    as_station(app, client, "PC-01")
    # Desktops wrap their row result as {"entry": {...}}; numbers must survive storage unchanged.
    wrapped = core.make_event(
        sn=SN, cycle_id=CYCLE, row_key="SYS-002", kind="measurement", verdict="通过", hlc=[5, 0, "PC-01"],
        origin="PC-01",
        summary={"entry": {"record_id": "r1", "row": {"model_dof": 24, "source_kind": "ros2", "peak": 1e20,
                                                      "ratio": 0.1, "small": 1e-07}}},
    )
    assert post(client, [wrapped]).status_code == 200
    ledger = read(client)
    assert ledger["model"] == "24轴"
    stored, = ledger["events"]
    assert core.normalize(stored) == core.normalize(wrapped)
    slim = client.get(BASE + SN, params={"summaries": "false"}).json()["data"]
    assert slim["events"][0]["summary"] is None and slim["basis_digest"] == ledger["basis_digest"]
    assert core.normalize(slim["events"][0])["event_id"] == wrapped["event_id"]
