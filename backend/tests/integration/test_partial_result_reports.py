import csv
import io
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from app.services.business_db import digest, query
from app.services.production import recompute
from sqlalchemy.exc import DBAPIError

PATH = "/api/v1/factory/robot-result-archives"


def csv_data(raw, station, records):
    source = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    rows = [source[0]]
    for row in source[1:]:
        key = row[7] + ("/" + row[8] if row[6] == "子项" else "")
        if key in records:
            row[0], row[1], row[13], row[15] = uuid4().hex, station, *records[key]
            rows.append(row)
    stream = io.StringIO()
    csv.writer(stream).writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def upload(client, meta, data, key, *, full=False, **identity):
    return client.post(
        PATH if full else PATH + "/partial",
        params=meta | identity | {"size_bytes": len(data), "sha256": digest(data)},
        content=data,
        headers={"Idempotency-Key": key, "Content-Type": "text/csv"},
    )


def test_partial_cross_user_versions_project_sources_and_pdf(business_app, sample_export, tmp_path):
    client, app, login = business_app
    meta, raw, _ = sample_export
    actor1 = login("MFG_OPERATOR")
    base = upload(client, meta, raw, "full", full=True)
    assert base.status_code == 201, base.text
    first = base.json()["data"]["id"]
    actor2 = login("MFG_OPERATOR")
    updates = {"SYS-001": ("部分更新", "不通过"), "SYS-001/RP002": ("更新的子项", "不通过")}
    selected = csv_data(raw, "PC-02", updates)

    def submit():
        return upload(client, meta, selected, "subset", source_id="PC-02")

    response = submit()
    assert response.status_code == 201, response.text
    uid = response.json()["data"]["id"]
    assert submit().json()["data"]["id"] == uid
    detail = client.get(f"{PATH}/{uid}").json()["data"]
    selected_rows = {r["row_key"]: r for r in detail["effective_rows"]}
    assert detail["submission_mode"] == "partial" and len(detail["rows"]) == len(updates)
    assert len(selected_rows) == 32
    for key, row in selected_rows.items():
        if key in updates:
            assert row["source_archive_id"] == uid and row["submitted_by"] == actor2
            assert row["row_version"] == 2 and row["station"] == "PC-02"
        else:
            assert row["source_archive_id"] == first and row["submitted_by"] == actor1
    assert client.get(f"{PATH}/{first}/file").content == raw
    assert client.get(f"{PATH}/{uid}/file").content == selected
    assert (
        upload(
            client, meta, selected, "bad-robot", source_id="PC-02", robot_id="different"
        ).status_code
        == 409
    )
    assert upload(client, meta, raw, "subset", full=True).status_code == 409
    with app.state.engine.begin() as conn:
        recompute(conn, "000Syn")
    project = next(
        r
        for r in client.get("/api/v1/units/000Syn").json()["data"]["projects"]
        if r["case_code"] == "SYS-001"
    )
    assert project["verdict"] == "不通过" and project["archive_id"] == uid
    with pytest.raises(DBAPIError), app.state.engine.begin() as conn:
        query(conn, "DELETE FROM mfg_result_snapshots WHERE archive_id=:uid", uid=uid)
    with pytest.raises(DBAPIError), app.state.engine.begin() as conn:
        query(
            conn,
            "INSERT INTO mfg_result_snapshots SELECT * FROM mfg_result_snapshots WHERE archive_id=:uid",
            uid=uid,
        )
    login("MFG_VIEWER")
    assert submit().status_code == 403
    pdf = client.get(f"{PATH}/{first}/latest-report.pdf")
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF-") and str(uid) in pdf.headers["content-disposition"]
    if shutil.which("pdftotext"):
        file = tmp_path / "merged.pdf"
        file.write_bytes(pdf.content)
        text = subprocess.check_output(["pdftotext", "-layout", file, "-"]).decode()
        for value in (
            uid,
            first,
            "部分更新",
            "更新的子项",
            "模拟数据",
            "SYS-013",
            "PC-02",
            "PC-01",
        ):
            assert value in text


def test_concurrent_partial_submissions_keep_all_rows_and_frozen_history(
    business_app, sample_export
):
    client, _, login = business_app
    login("MFG_OPERATOR")
    meta, raw, _ = sample_export
    values = [("SYS-002", "灯板复测"), ("SYS-007", "急停复测")]

    def submit(value):
        key, message = value
        raw_csv = csv_data(raw, "PC-01", {key: (message, "通过")})
        response = upload(client, meta, raw_csv, key)
        assert response.status_code == 201, response.text
        return response.json()["data"]["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(submit, values))
    parts = [client.get(f"{PATH}/{i}").json()["data"] for i in ids]
    first, last = sorted(parts, key=lambda part: len(part["effective_rows"]))
    assert len(first["effective_rows"]) == 1 and first["status"] == "SUPERSEDED"
    assert last["status"] == "PENDING"
    assert {r["actual_result"] for r in last["effective_rows"]} == {v[1] for v in values}
