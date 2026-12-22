"""Presence uses the session workstation. Archives preserve the submitted report."""

from uuid import uuid4

import httpx
import pytest
from app.core.auth import digest as session_digest
from app.services.business_db import digest, one, query

ARCHIVES = "/api/v1/factory/robot-result-archives"


def bind_session(app, client, workstation):
    with app.state.engine.begin() as conn:
        query(
            conn,
            "UPDATE mfg_sessions SET workstation=:ws WHERE id_hash=:hash",
            ws=workstation,
            hash=session_digest(client.cookies["rp1_session"]),
        )


def presence(client, installation, **body):
    return client.put(
        "/api/v1/whole-machine/presence/" + installation,
        json={"station_name": "工位", "robots": [], "sharing_interval_seconds": 300} | body,
    )


def upload(client, export, source, path=ARCHIVES):
    meta, raw, _ = export
    return client.post(
        path,
        params=meta | {"source_id": source, "sha256": digest(raw), "size_bytes": len(raw)},
        content=raw,
        headers={"Idempotency-Key": uuid4().hex, "Content-Type": "text/csv"},
    )


def station(app, source):
    with app.state.engine.connect() as conn:
        return one(conn, "SELECT * FROM mfg_stations WHERE source_id=:s", s=source)


def test_presence_cannot_claim_another_workstation(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    bind_session(app, client, "PC-01")
    response = presence(client, str(uuid4()), source_id="PC-02")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "workstation_mismatch"
    assert station(app, "PC-02") is None


@pytest.mark.parametrize("path", [ARCHIVES, ARCHIVES + "/partial"])
def test_operator_can_upload_another_stations_report(business_app, sample_export, path):
    client, app, login = business_app
    operator = login("MFG_OPERATOR")
    bind_session(app, client, "PC-02")
    response = upload(client, sample_export, "PC-01", path)
    assert response.status_code == 201, response.text
    receipt = response.json()["data"]
    assert receipt["source_id"] == "PC-01"
    assert "warning" not in receipt
    archive = ARCHIVES + "/" + receipt["id"]
    assert client.get(archive + "/file").content == sample_export[1]
    assert client.get(archive).json()["data"]["submitted_by"] == operator
    assert station(app, "PC-01")["installation_id"] is None
    # A mismatched query and CSV still mean the report itself is inconsistent.
    invalid = upload(client, sample_export, "PC-02", path)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_17_column_csv"


def test_second_installation_with_the_same_number_is_rejected(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    bind_session(app, client, "PC-01")
    first, second = str(uuid4()), str(uuid4())
    assert presence(client, first).status_code == 200
    taken = presence(client, second)
    assert taken.status_code == 409 and taken.json()["error"]["code"] == "workstation_taken"
    assert presence(client, second).status_code == 409
    assert presence(client, first).status_code == 200
    assert station(app, "PC-01")["installation_id"] == first
    with app.state.engine.connect() as conn:
        alerts = one(
            conn,
            "SELECT count(*) AS n, min(payload->>'target') AS target FROM mfg_outbox WHERE kind='alert.workstation_taken'",
        )
    # One alert per offending installation; repeats are deduplicated.
    assert alerts == {"n": 1, "target": "PC-01"}
    # Unbinding (administrator SQL from the batch report) lets the new installation take over.
    with app.state.engine.begin() as conn:
        query(conn, "UPDATE mfg_stations SET installation_id=NULL WHERE source_id='PC-01'")
    assert presence(client, second).status_code == 200


def test_normal_reports_use_the_session_workstation(business_app, sample_export):
    client, app, login = business_app
    login("MFG_OPERATOR")
    bind_session(app, client, "PC-01")
    installation = str(uuid4())
    assert presence(client, installation).json()["data"]["source_id"] == "PC-01"
    assert presence(client, installation, source_id="PC-01").status_code == 200
    assert upload(client, sample_export, "PC-01").status_code == 201
    row = station(app, "PC-01")
    assert row["installation_id"] == installation and row["last_seen_at"] is not None


def test_sessions_without_workstation_keep_the_body(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    assert presence(client, str(uuid4()), source_id="PC-07").json()["data"]["source_id"] == "PC-07"


def test_legacy_ten_second_bridge_is_unchanged(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    bind_session(app, client, "PC-01")
    body = {
        "protocol": "reliability_v1",
        "source_id": "PC-09",
        "source_kind": "simulated",
        "robots": [],
    }
    for _ in range(2):
        response = client.post("/api/v1/factory/robots/presence", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["offline_after_seconds"] == 45
    assert station(app, "PC-09")["installation_id"] is None


def test_site_user_copies_workstation_and_expiry(monkeypatch):
    from datetime import UTC, datetime

    from app import site_gateway
    from app.core.errors import AppError
    from starlette.requests import Request

    # Reads are cached per session since T5; start each case from an empty cache.
    monkeypatch.setattr(site_gateway, "_cache", type(site_gateway._cache)())

    def identity(body):
        def handler(request):
            return httpx.Response(200, json={"data": body})

        site_gateway._cache.clear()
        monkeypatch.setattr(
            site_gateway, "client", httpx.Client(transport=httpx.MockTransport(handler))
        )

    request = Request({"type": "http", "method": "GET", "headers": [(b"cookie", b"rp1_session=t")]})
    identity({"id": str(uuid4()), "name": "n", "mfg_roles": [], "workstation": "PC-01",
              "expires_at": "2026-12-01T12:00:00+00:00"})
    site_gateway.site_user(request)
    assert request.state.workstation == "PC-01"
    assert request.state.session_expires == datetime(2026, 12, 1, 12, tzinfo=UTC)
    identity({"id": str(uuid4()), "name": "n", "mfg_roles": [], "expires_at": "not-a-time"})
    with pytest.raises(AppError) as raised:
        site_gateway.site_user(request)
    assert raised.value.status == 503
