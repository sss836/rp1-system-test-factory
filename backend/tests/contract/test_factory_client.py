import io
import json
import tarfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.services.business_db import digest, one, query
from rp1_monitor.display_presence import DisplaySession
from rp1_monitor.factory_bridge import PlatformClient
from sqlalchemy.exc import DBAPIError

PATH = "/api/v1/factory/robot-result-archives"


def packed(meta, trace, trace_file=None):
    if trace_file is None:
        trace_file = trace
    report = b"%PDF-test-fixture"
    manifest = {
        "schema": "rp1.factory-evidence.v1",
        "sample_id": "000Syn",
        "csv_sha256": meta["sha256"],
        "trace_sha256": digest(trace),
        "software_version": "1.0",
        "created_at": datetime.now(UTC).isoformat(),
        "files": [
            {
                "path": "trace.json",
                "kind": "trace",
                "bytes": len(trace_file),
                "sha256": digest(trace_file),
                "source_kind": "simulated",
            },
            {
                "path": "report.pdf",
                "kind": "report_pdf",
                "sha256": digest(report),
                "bytes": len(report),
                "source_kind": "simulated",
            },
        ],
    }
    manifest = json.dumps(manifest).encode()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, content in (
            ("manifest.json", manifest),
            ("report.pdf", report),
            ("trace.json", trace_file),
        ):
            row = tarfile.TarInfo(name)
            row.size = len(content)
            tar.addfile(row, io.BytesIO(content))
    data = stream.getvalue()
    return data, {
        "bundle_bytes": len(data),
        "bundle_sha256": digest(data),
        "manifest_sha256": digest(manifest),
    }


def test_actual_client_export_receipts_presence_and_evidence(
    business_app, sample_export, tmp_path, monkeypatch
):
    client, app, login = business_app
    login("MFG_OPERATOR")
    meta, raw, trace = sample_export

    def transport(method, path, *, body, headers, **unused):
        response = client.request(method, path, content=body, headers=headers)
        assert response.is_success, response.text
        return response.json()

    native = PlatformClient("https://localhost")
    native.user = {"id": str(uuid4())}
    from http.cookiejar import Cookie

    for name, value in client.cookies.items():
        native.cookies.set_cookie(
            Cookie(
                0,
                name,
                value,
                None,
                False,
                "localhost",
                False,
                False,
                "/",
                True,
                True,
                None,
                True,
                None,
                None,
                {},
                False,
            )
        )
    monkeypatch.setattr(native, "request", transport)
    receipt = native.upload_result(meta, raw, "one")
    assert native.upload_result(meta, raw, "one") == receipt
    assert native.upload_trace(receipt["id"], trace, digest(trace))["trace_sha256"] == digest(trace)
    endpoint = PATH + "/" + receipt["id"]
    assert client.get(endpoint + "/file").content == raw
    detail = client.get(endpoint).json()["data"]
    assert len(detail["rows"]) == 32 and detail["trace_sha256"] == digest(trace)
    station = SimpleNamespace(
        user=native.user,
        generation=1,
        expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        base_url="https://localhost",
        cookies=native.cookies,
        csrf=native.csrf,
    )
    display = DisplaySession(station, tmp_path, ca_file=None, allow_http=False)
    monkeypatch.setattr(display.transport, "request", transport)
    assert display.send([{"robot_id": "synthetic", "online": True}])
    assert (
        native.publish_presence(
            {
                "protocol": "reliability_v1",
                "source_id": "PC-01",
                "source_kind": "simulated",
                "robots": [],
            }
        )["accepted"]
        == 0
    )
    data, metadata = packed(meta, trace)
    evidence = client.post(
        endpoint + "/evidence", json=metadata, headers={"Idempotency-Key": "bundle"}
    ).json()["data"]
    url = "/api/v1/factory/evidence/" + evidence["evidence_id"]
    assert (
        client.put(url + "/content?offset=0", content=data[:31]).json()["data"]["received_bytes"]
        == 31
    )
    assert (
        client.put(url + "/content?offset=0", content=data[:31]).json()["error"]["received_bytes"]
        == 31
    )
    assert client.put(url + "/content?offset=31", content=data[31:]).is_success
    assert client.post(url + "/complete").json()["data"]["state"] == "READY"
    assert client.get(url + "/files/report.pdf").content == b"%PDF-test-fixture"
    assert client.get(url + "/files/trace.json").content == trace
    original_tar = tmp_path / "archive" / "evidence" / (evidence["evidence_id"] + ".tar")
    original_tar.chmod(0o600)
    original_tar.write_bytes(data.replace(b"%PDF-test-fixture", b"%PDF-test-changed"))
    assert (
        client.get(url + "/files/report.pdf").json()["error"]["code"] == "archive_integrity_error"
    )
    mismatch, meta_mismatch = packed(meta, trace, b'{"wrong_revision": true}')
    wrong = client.post(
        endpoint + "/evidence", json=meta_mismatch, headers={"Idempotency-Key": "trace-mismatch"}
    ).json()["data"]
    wrong_url = "/api/v1/factory/evidence/" + wrong["evidence_id"]
    assert client.put(wrong_url + "/content?offset=0", content=mismatch).is_success
    assert client.post(wrong_url + "/complete").status_code == 422
    corrupt = data[:-1] + b"X"
    metadata["bundle_sha256"] = digest(corrupt)
    invalid = client.post(
        endpoint + "/evidence", json=metadata, headers={"Idempotency-Key": "bundle2"}
    ).json()["data"]
    bad = "/api/v1/factory/evidence/" + invalid["evidence_id"]
    assert client.put(bad + "/content?offset=0", content=corrupt).is_success
    assert client.post(bad + "/complete").status_code == 422
    assert client.get(bad).json()["data"]["state"] == "FAILED"
    assert (tmp_path / "archive" / "evidence" / (invalid["evidence_id"] + ".part")).exists()
    assert client.post(endpoint + "/review").json()["error"]["code"] == "review_in_feishu_only"
    with app.state.engine.begin() as conn:
        query(conn, "UPDATE mfg_stations SET last_seen_at=now()-interval '46 seconds'")
    assert all(
        not row["online"] for row in client.get("/api/v1/factory/stations").json()["data"]["items"]
    )


def test_archive_permissions_supersession_and_immutability(
    business_app, sample_export, tmp_path, monkeypatch
):
    from app.config import settings

    client, app, login = business_app
    meta, raw, _ = sample_export
    headers = {"Idempotency-Key": "one", "Content-Type": "text/csv"}

    def upload():
        return client.post(PATH, params=meta, content=raw, headers=headers)

    assert upload().status_code == 401
    login("MFG_VIEWER")
    assert upload().status_code == 403
    login("MFG_OPERATOR")
    monkeypatch.setenv("MFG_ACCEPT_SIMULATED", "false")
    settings.cache_clear()
    assert upload().json()["error"]["code"] == "simulated_not_accepted"
    monkeypatch.setenv("MFG_ACCEPT_SIMULATED", "true")
    settings.cache_clear()
    uid = upload().json()["data"]["id"]
    meta["reason"] = "再次核实"
    assert upload().status_code == 409
    headers["Idempotency-Key"] = "two"
    assert upload().status_code == 201
    assert client.get(PATH + "/" + uid).json()["data"]["status"] == "SUPERSEDED"
    with app.state.engine.connect() as conn:
        assert (
            one(conn, "SELECT count(*) AS n FROM mfg_outbox WHERE kind='approval.supersede'")["n"]
            == 1
        )
        assert one(conn, "SELECT max(row_version) AS n FROM mfg_result_rows")["n"] == 2
    for sql in (
        "DELETE FROM mfg_result_rows",
        "DELETE FROM mfg_result_archives",
        "UPDATE mfg_result_archives SET filename='x'",
        "UPDATE mfg_result_rows SET notes='x'",
        "UPDATE mfg_audit SET action='x'",
    ):
        with pytest.raises(DBAPIError), app.state.engine.begin() as conn:
            query(conn, sql)
    endpoint = PATH + "/" + uid
    original = next((tmp_path / "archive").rglob(uid + ".csv"))
    original.chmod(0o600)
    original.write_bytes(b"corrupt")
    assert client.get(endpoint + "/file").status_code == 500
    assert (
        client.post(PATH, params=meta, headers=headers, content=bytes(4194305)).status_code == 413
    )
