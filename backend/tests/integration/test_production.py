import io
from datetime import UTC, datetime, timedelta

import pytest
from app.core.errors import AppError
from app.services.business_db import digest, one
from app.services.production import CATALOG_ROWS, compute_unit_summary, parse_plan_file
from app.workers.mfg_worker import run_one
from openpyxl import Workbook

BASE = "/api/v1"


def test_preview_confirm_and_plan(business_app):
    client, app, login = business_app
    login("MFG_PLANNER")
    wo = client.post(
        BASE + "/work-orders", json={"order_no": "ORD", "model": "24轴", "planned_qty": 5}
    ).json()["data"]
    path = BASE + "/work-orders/" + wo["id"] + "/sn-import"
    assert client.get(BASE + "/factory/sn-plan?sn=001a").json()["data"]["in_plan"] is False
    content = "SN,机型\n001a,24轴\n001a,24轴\n002,28轴\n,24轴\n003,24轴\n"
    b = client.post(path, files={"file": ("p.csv", content.encode())}).json()["data"]
    assert (b["total"], b["accepted"], len(b["rejected"])) == (5, 2, 3)
    assert not client.get(BASE + "/factory/sn-plan?sn=001a").json()["data"]["in_plan"]
    url = BASE + "/sn-import-batches/" + b["id"] + "/confirm"
    assert client.post(url).is_success and client.post(url).status_code == 409
    assert (
        client.get(BASE + "/factory/sn-plan?sn=001a").json()["data"]["work_order"]["order_no"]
        == "ORD"
    )
    wb = Workbook()
    wb.active.append(["sn"])
    wb.active.append(["001a"])
    wb.active.append(["004"])
    stream = io.BytesIO()
    wb.save(stream)
    b = client.post(path, files={"file": ("plan.xlsx", stream.getvalue())}).json()["data"]
    assert b["accepted"] == 1 and len(b["rejected"]) == 1
    assert client.post(BASE + "/sn-import-batches/" + b["id"] + "/discard").is_success
    login("MFG_OPERATOR")
    entry = {"sn": "offplan", "reason": "演练", "approved_by_name": "测试班长"}
    assert client.post(BASE + "/factory/sn-plan/exceptions", json=entry).is_success
    assert client.post(path, files={"file": ("p.csv", b"x")}).status_code == 403
    login("MFG_VIEWER")
    assert client.post(BASE + "/factory/sn-plan/exceptions", json=entry).status_code == 403
    with pytest.raises(AppError):
        parse_plan_file("plan.csv", b"a\n" * 5001)


@pytest.mark.parametrize("model,excluded", [("24轴", "SYS-013"), ("28轴", "SYS-011")])
def test_summary_by_latest_applicable_project(model, excluded):
    now = datetime.now(UTC)
    rows = [
        {"case_code": x["case_code"], "level": "项目", "verdict": "通过", "ended_at": now}
        for x in CATALOG_ROWS
    ]
    first = {"id": "1", "submitted_at": now, "status": "APPROVED", "rows": rows}
    child = rows[0] | {"level": "子项", "verdict": "不通过"}
    old = first | {"id": "0", "status": "SUPERSEDED", "rows": [rows[0] | {"verdict": "不通过"}]}
    data = compute_unit_summary([first | {"rows": rows + [child]}, old], CATALOG_ROWS, model)
    assert data["summary_state"] == "ALL_PASS" and data["counts"]["不适用"] == 1
    assert data["latest"][excluded]["verdict"] == "不适用"
    second = first | {
        "id": "2",
        "submitted_at": now + timedelta(seconds=1),
        "status": "PENDING",
        "rows": [rows[0] | {"verdict": "不通过", "ended_at": None}],
    }
    assert compute_unit_summary([first, second], CATALOG_ROWS, model)["summary_state"] == "HAS_FAIL"
    assert (
        compute_unit_summary([first | {"status": "PENDING"}], CATALOG_ROWS, model)["summary_state"]
        == "PENDING_REVIEW"
    )
    assert compute_unit_summary([], CATALOG_ROWS, model)["counts"]["未测试"] == 12


def test_rollup_conflicting_robot_and_dashboard(business_app, sample_export):
    client, app, login = business_app
    login("MFG_OPERATOR")
    meta, raw, _ = sample_export
    for i, sn in enumerate(("000Syn", "000Two")):
        data = raw.replace(b"000Syn", sn.encode())
        response = client.post(
            BASE + "/factory/robot-result-archives",
            params=meta | {"sha256": digest(data)},
            headers={"Idempotency-Key": str(i), "Content-Type": "text/csv"},
            content=data,
        )
        assert response.status_code == 201, response.text
        assert run_one(app.state.engine)
    for sn in ("000Syn", "000Two"):
        info = client.get(BASE + "/units/" + sn).json()["data"]
        assert info["binding_state"] == "CONFLICT" and len(info["projects"]) == 13
    result = client.get(BASE + "/dashboard").json()["data"]
    assert (
        result["throughput"] == 2
        and result["pending_review"] == 2
        and result["fpy"]["rate"] is None
    )
    assert result["station_submissions"] == [{"source_id": "PC-01", "submissions": 2}]
    assert len(client.get(BASE + "/units?q=Two").json()["data"]["items"]) == 1
    assert client.get(BASE + "/units/export.csv").content.startswith(b"\xef\xbb\xbf")
    with app.state.engine.connect() as conn:
        assert (
            one(conn, "SELECT count(*) AS n FROM mfg_outbox WHERE kind='alert.binding_conflict'")[
                "n"
            ]
            >= 1
        )


def test_first_pass_yield_counts_only_completed_units(business_app, sample_export):
    import csv

    client, app, login = business_app
    login("MFG_OPERATOR")
    meta, raw, _ = sample_export
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    for row in rows[1:]:
        row[15] = "不适用" if row[7] == "SYS-013" else "通过"
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    body = out.getvalue().encode("utf-8-sig")
    receipt = client.post(
        BASE + "/factory/robot-result-archives",
        params=meta | {"sha256": digest(body), "size_bytes": len(body)},
        headers={"Idempotency-Key": "pass", "Content-Type": "text/csv"},
        content=body,
    )
    assert receipt.status_code == 201
    assert run_one(app.state.engine)
    dash = client.get(BASE + "/dashboard").json()["data"]
    assert dash["fpy"] == {"completed": 1, "first_pass": 1, "rate": 1}
    assert dash["includes_simulated"] and dash["daily_throughput"][0]["count"] == 1
