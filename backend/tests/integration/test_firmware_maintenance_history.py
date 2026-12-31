"""Only simulated receipts. The update trace remains an original, never a check."""

import json
from copy import deepcopy
from uuid import uuid4

import pytest
from app.core.errors import AppError
from app.services import ledger_core as core
from app.services import motor_receipts as motor
from app.services.business_db import digest
from receipt_fixture import motor_body
from test_wireless_contract import END, ROBOT, SN


def inspect(monkeypatch, dof, *, defect="", standalone=False):
    key, cid = "SYS-003", SN + "#1"
    body = motor_body(SN, dof)
    observed = body["result"]["observed_at"]
    old = "2025-12-03T00:00:00+00:00"
    if defect == "newer":
        old = "2026-01-03T00:00:00+00:00"
    if defect == "concurrent":
        old = observed
    addresses = [r["address"] for r in body["result"]["rows"]]
    reads = [
        dict(address=a, before=dict(source="firmware_string", version="1.2.3")) for a in addresses
    ]
    flash = dict(operation="update", request_id=str(uuid4()), robot_id=ROBOT, dof=dof)
    maintenance = dict(sn=SN, request=flash, result=dict(flash, state="completed", rows=reads))
    actual = motor._motor_summary(body["result"], dof, parameters=False)
    if standalone:
        req = dict(flash, operation="check", request_id=str(uuid4()))
        body = dict(sn=SN, request=req, result=dict(req, state="completed", rows=reads))
        actual = f"固件读取 {dof}/{dof} 台 · 保存时间 {observed}。\n" + "；".join(
            f"{a}：1.2.3" for a in addresses
        )
    if defect == "wrong_version":
        actual = actual.replace("1.2.3", "2.0.0", 1)
    if defect == "operation":
        body["request"]["operation"] = "update"
    if defect == "wrong_robot":
        body["request"]["robot_id"] = "different"
    if defect == "duplicate":
        actual += "\n" + actual.splitlines()[1]
    trace = f"\n固件维护：刷写流程回执已返回 · 保存时间 {old}。\n" + "；".join(
        f"{a}：1.2.3 → 1.2.4" for a in addresses
    )
    if defect == "multiple_logs":
        trace += trace
    if defect == "invalid_time":
        trace = trace.replace(old, "missing")
    tables = dict(attachments=[], report_source_history=[], report_edit_history=[])
    docs = [(tables, dict(files=[]))]
    blocks = {}
    for data, saved, firmware in [(maintenance, old, True), (body, observed, standalone)]:
        if saved == observed and defect == "no_read":
            continue
        name = (
            f"motor-firmware-{uuid4()}.json"
            if firmware
            else f"{uuid4()}-{data['request']['request_id']}.json"
        )
        raw = json.dumps(data).encode()
        sha = digest(raw)
        blocks[sha] = raw
        meta = dict(
            name=name, sha256=sha, bytes=len(raw), created_at=saved, attachment_id=sha, sn=SN
        )
        docs[0][1]["files"].append(
            dict(
                kind="attachment",
                ref=sha,
                name=name,
                sha256=sha,
                size=len(raw),
                item=1,
                parts=[sha],
            )
        )
        tables["attachments"].append(
            dict(sn=SN, item=1, attachment_id=sha, payload=json.dumps(meta))
        )
    monkeypatch.setattr(motor.backup, "block", lambda cycle, sha: blocks[sha])
    row = dict(
        row_key=key,
        robot_id=ROBOT,
        model_dof=dof,
        sample_id=SN,
        source_kind="ros2",
        verdict="通过",
        actual_result=actual + trace,
    )
    rid = motor.record_id(observed, row)
    entry = dict(row_key=key, row=row, observed_at=observed, record_id=rid)
    event = core.make_event(
        sn=SN,
        cycle_id=cid,
        row_key=key,
        origin="A",
        kind="measurement",
        verdict=row["verdict"],
        hlc=[10, 0, "A"],
        parents=[],
        summary=dict(entry=entry),
        legacy_record_id=rid,
    )
    states = core.project([event], cid)
    before = deepcopy((event, docs))
    texts, checks, originals = motor.inspect_motors(
        SN, cid, f"{dof}轴", ROBOT, [event], states, {key: row}, docs, END
    )
    motor.enforce(checks, states)
    assert (event, docs) == before
    assert texts[key] == actual
    assert checks[key]["addresses"] == dof and checks[key]["sha256"] == sha
    assert originals[key] == body["result"]
    assert motor.view(dict(motor_texts=texts, motor_checks=checks, motor_originals=originals))[
        "read"
    ].startswith("2026-01-02")


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("standalone", [True, False])
def test_flash_trace_cannot_supply_or_duplicate_addresses(monkeypatch, dof, standalone):
    inspect(monkeypatch, dof, standalone=standalone)


@pytest.mark.parametrize("standalone", [True, False])
@pytest.mark.parametrize(
    "defect",
    [
        "newer",
        "concurrent",
        "invalid_time",
        "no_read",
        "operation",
        "wrong_robot",
        "wrong_version",
        "duplicate",
        "multiple_logs",
    ],
)
def test_requires_a_later_complete_real_read(monkeypatch, standalone, defect):
    with pytest.raises((ValueError, AppError)):
        inspect(monkeypatch, 24, standalone=standalone, defect=defect)
