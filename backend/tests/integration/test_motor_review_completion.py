"""The full SYS-004 entry must be backed by the exact reviewed original."""

import json
from uuid import uuid4

import pytest
from app.core.errors import AppError
from app.services import ledger_core as core
from app.services import motor_receipts as motor
from app.services.business_db import digest
from receipt_fixture import motor_body
from test_wireless_contract import END, ROBOT, SN


def completion(monkeypatch, dof, defect=None, *, corrected=False):
    key, cid = "SYS-004", SN + "#1"
    body = motor_body(SN, dof)
    raw = json.dumps(body).encode()
    sha = digest(raw)
    result = body["result"]
    stamp = result["observed_at"]
    reviewed = "2026-01-02T00:00:23+00:00"
    text = motor._motor_summary(result, dof, parameters=True)
    name = str(uuid4()) + "-" + body["request"]["request_id"] + ".json"
    meta = dict(name=name, sha256=sha, bytes=len(raw), created_at=stamp, attachment_id="a", sn=SN)
    file = dict(
        kind="attachment", ref="a", name=name, sha256=sha, size=len(raw), item=1, parts=[sha]
    )
    monkeypatch.setattr(motor.backup, "block", lambda cid, key: raw)
    initial = dict(verdict="待复核", actual_result=text)
    passed = dict(verdict="通过", actual_result=text)
    source = dict(
        **initial,
        row_key=key,
        source_token="token",
        record_id="source",
        sample_id=SN,
        evidence_inputs=[sha, body],
    )
    edit = dict(
        sn=SN,
        row_key=key,
        origin="local_edit",
        source_token="token",
        changed_at=reviewed,
        before_json=json.dumps(initial),
        after_json=json.dumps(passed),
    )
    if defect == "altered_tail":
        edit["after_json"] = json.dumps(dict(passed, actual_result=text + "X"))
    if defect == "foreign_edit":
        edit["source_token"] = "foreign"
    if defect == "old_edit":
        edit["changed_at"] = stamp
    if defect == "missing_original":
        source["evidence_inputs"] = []
    tables = dict(
        attachments=[dict(sn=SN, item=1, attachment_id="a", payload=json.dumps(meta))],
        report_source_history=[
            dict(row_key=key, source_token="token", record_id="source", snapshot=json.dumps(source))
        ],
        report_edit_history=[edit],
    )
    docs = [(tables, dict(files=[file]))] if defect != "no_backup" else []
    row = dict(
        row_key=key,
        robot_id=ROBOT,
        model_dof=dof,
        sample_id=SN,
        source_kind="ros2",
        criterion_source="档案" * 300,
        **passed,
    )
    events = []

    def append(data, at):
        rid = motor.record_id(at, data)
        entry = dict(row_key=key, row=data, observed_at=at, record_id=rid)
        events.append(
            core.make_event(
                sn=SN,
                cycle_id=cid,
                row_key=key,
                origin="A",
                kind="measurement",
                verdict=data["verdict"],
                hlc=[10, len(events), "A"],
                parents=[events[-1]["event_id"]] if events else [],
                summary=dict(entry=entry),
                legacy_record_id=rid,
            )
        )

    short = motor.legacy_summary_fields(row)
    assert short["actual_result"].endswith(motor.CUT)
    if defect in ("concurrent_failure", "newer_failure"):
        failed = dict(short, verdict="不通过")
        if defect == "newer_failure":
            failed["actual_result"] = failed["actual_result"].replace(stamp, reviewed)
        append(failed, stamp)
    first = dict(short, verdict="待复核")
    if defect == "different_robot":
        first["robot_id"] = "foreign"
    if defect == "failed":
        first["verdict"] = "不通过"
    append(first, stamp)
    if defect != "no_review":
        append(dict(short, notes="different") if defect == "different_record" else short, reviewed)
    append(row, reviewed)
    current = SN
    if corrected:
        from rp1_monitor.sn_correction import project_originals

        current = "OFFICIAL-MOTOR"
        cid = current + "#1"
        tables["_source_sns"] = {SN}
        events = project_originals(events, SN, current, ROBOT, f"{dof}轴")
        row = dict(row, sample_id=current)
    states = core.project(events, cid)
    _, checks, _ = motor.inspect_motors(
        current, cid, f"{dof}轴", ROBOT, events, states, {key: row}, docs, END
    )
    return events, states, checks


@pytest.mark.parametrize("dof", [24, 28])
def test_lossless_completion_needs_pinned_evidence(monkeypatch, dof):
    assert_lossless_completion(monkeypatch, dof, corrected=False)


def assert_lossless_completion(monkeypatch, dof, *, corrected):
    events, states, checks = completion(monkeypatch, dof, corrected=corrected)
    with pytest.raises(AppError, match="SYS-004"):
        motor.check_retests(events, states)
    assert checks["SYS-004"]["completed_review"] == [e["event_id"] for e in events]
    motor.check_retests(events, states, motor_checks=checks)
    motor.enforce(checks, states)


@pytest.mark.parametrize(
    "defect",
    [
        "altered_tail",
        "foreign_edit",
        "old_edit",
        "missing_original",
        "different_record",
        "no_review",
        "no_backup",
        "different_robot",
        "failed",
        "concurrent_failure",
        "newer_failure",
    ],
)
def test_unproven_or_failed_retest_is_still_blocked(monkeypatch, defect):
    events, states, checks = completion(monkeypatch, 28, defect)
    with pytest.raises(AppError) as exc:
        motor.check_retests(events, states, motor_checks=checks)
    assert exc.value.code == "ledger_stale_pass"
