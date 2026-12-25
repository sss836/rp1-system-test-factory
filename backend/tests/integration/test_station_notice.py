"""Station labels are descriptive. Account, archive, serial and integrity checks are authoritative."""

import csv
import io
from uuid import uuid4

import pytest
import test_robot_ledger as ledger
import test_workstation_binding as ws
from app.services.business_db import digest, many, one


def evidence(app, kind, target):
    with app.state.engine.connect() as conn:
        return many(
            conn,
            "SELECT actor_user_id,detail FROM mfg_audit WHERE action=:action AND target=:target",
            action="upload.source." + kind,
            target=target,
        )


@pytest.mark.parametrize("suffix", ["", "/partial"])
def test_archive_sources_and_failed_uploads(business_app, sample_export, suffix):
    client, app, login = business_app
    login("MFG_OPERATOR")
    ws.bind_session(app, client, "LOGIN")
    inst = str(uuid4())
    assert ws.presence(client, inst).is_success
    meta, raw, _ = sample_export
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    rows[1][1] = "HISTORY"
    rows[2][1] = ""
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    raw = buf.getvalue().encode("utf-8-sig")
    params = {**meta, "source_id": "UPLOADER", "size_bytes": len(raw), "sha256": digest(raw)}
    key = uuid4().hex

    def post(k, **fields):
        return client.post(
            ws.ARCHIVES + suffix,
            params={**params, **fields},
            content=raw,
            headers={
                "Content-Type": "text/csv",
                "Idempotency-Key": k,
                "X-RP1-Installation-ID": inst,
            },
        )

    assert post(key, verified=False).status_code == 422
    assert post(key, sha256="0" * 64).status_code == 422
    response = post(key)
    assert response.status_code == 201, response.text
    out = response.json()["data"]
    assert post(key).json() == response.json()
    assert post(key, robot_id="OTHER").status_code == 409
    assert out["source_id"] == "UPLOADER" and out["status"] == "PENDING"
    assert out["formal_statistics_eligible"] is False and "工位编号不一致" in out["notice"]
    assert ws.station(app, "LOGIN")["installation_id"] == inst
    assert ws.station(app, "UPLOADER")["installation_id"] is None
    (item,) = evidence(app, "archive", out["id"])
    with app.state.engine.connect() as conn:
        archive = one(
            conn, "SELECT submitted_by,sha256 FROM mfg_result_archives WHERE id=:id", id=out["id"]
        )
        cell = one(
            conn,
            "SELECT cells FROM mfg_result_rows WHERE archive_id=:id AND record_id=:rid",
            id=out["id"],
            rid=rows[1][0],
        )
    assert cell["cells"][1] == "HISTORY"
    assert item["actor_user_id"] == archive["submitted_by"]
    d = item["detail"]
    assert d["login_station"] == "LOGIN" and d["client_station"] == "UPLOADER"
    assert d["registered_installation_id"] == inst and d["client_installation_id"] == inst
    assert d["csv_stations"] == sorted({r[1] for r in rows[1:]})
    assert d["archive_id"] == out["id"] and d["csv_sha256"] == archive["sha256"] == digest(raw)
    login("MFG_VIEWER")
    assert post("new").status_code == 403


def test_no_source_number_but_login_present(business_app, sample_export):
    client, app, login = business_app
    login("MFG_OPERATOR")
    ws.bind_session(app, client, "PC-01")
    meta, raw, _ = sample_export
    result = client.post(
        ws.ARCHIVES,
        params={**{k: v for k, v in meta.items() if k != "source_id"}},
        content=raw,
        headers={"Content-Type": "text/csv", "Idempotency-Key": "no-number"},
    )
    assert result.status_code == 201, result.text
    assert (
        result.json()["data"]["source_id"] == "PC-01"
        and "station_warning" not in result.json()["data"]
    )


def test_ledger_upload_and_report_link(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    ledger.as_station(app, client, "SESSION")
    base = ledger.BASE + ledger.SN
    station = {"station_id": "PC-UPLOAD"}
    identity = client.post(
        base + "/identity", json={**station, "robot_id": "robot-1", "archive_id": "device"}
    )
    assert identity.is_success and identity.json()["data"]["station_warning"]
    events = [
        ledger.event(k, "不适用" if k == "SYS-011" else "通过", origin="EVENT", wall=i + 200)
        for i, k in enumerate(ledger.ALL_ROWS)
    ]
    saved = client.post(base + "/events", json={**station, "events": events})
    assert saved.is_success and saved.json()["data"]["station_warning"]
    current = ledger.read(client)
    body = {
        **station,
        "event_count": len(events),
        "basis_digest": current["basis_digest"],
        "acknowledged_rows": [],
    }

    def submit(key, **fields):
        return client.post(
            base + "/cycles/1/final-submissions",
            json={**body, **fields},
            headers={"Idempotency-Key": key},
        )

    assert submit("bad", event_count=1).status_code == 409
    assert submit("foreign", archive_id=str(uuid4())).status_code == 422
    report = submit("ok")
    assert report.status_code == 201, report.text
    assert submit("ok").json() == report.json()
    data = report.json()["data"]
    assert "工位编号不一致" in data["notice"]
    (item,) = evidence(app, "submission", data["report_id"])
    assert item["detail"]["client_station"] == "PC-UPLOAD"
    assert item["detail"]["login_station"] == "SESSION"
    assert item["detail"]["report_id"] == data["report_id"]
    with app.state.engine.connect() as conn:
        event = one(
            conn, "SELECT received_by,origin,received_station FROM mfg_ledger_events LIMIT 1"
        )
        row = one(
            conn,
            "SELECT station_id,executor_id FROM mfg_ledger_submissions WHERE id=:id",
            id=data["submission_id"],
        )
    assert (
        event["origin"] == "EVENT" and event["received_station"] == row["station_id"] == "SESSION"
    )
    assert item["actor_user_id"] == event["received_by"] == row["executor_id"]
    again = submit("again").json()["data"]
    assert again["report_reused"] and again["report_id"] == data["report_id"]
    assert "沿用原冻结报告" in again["notice"] and "工位编号不一致" in again["notice"]


def test_installation_only_and_unattributed_csv(business_app, sample_export):
    client, app, login = business_app
    login("MFG_OPERATOR")
    ws.bind_session(app, client, None)
    meta, raw, _ = sample_export
    params = {k: v for k, v in meta.items() if k != "source_id"}
    headers = {"Content-Type": "text/csv", "Idempotency-Key": uuid4().hex}

    def send():
        return client.post(ws.ARCHIVES, params=params, content=raw, headers=headers)

    assert send().status_code == 422
    headers["X-RP1-Installation-ID"] = "invalid"
    assert send().status_code == 422
    installation = str(uuid4())
    headers["X-RP1-Installation-ID"] = installation
    response = send()
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["source_id"] == installation
    assert data["status"] == "PENDING" and data["formal_statistics_eligible"] is False
    assert send().json() == response.json()
    (item,) = evidence(app, "archive", data["id"])
    assert item["detail"]["client_installation_id"] == installation
    assert not item["detail"]["login_station"] and not item["detail"]["client_station"]
    assert not item["detail"]["registered_installation_id"]
