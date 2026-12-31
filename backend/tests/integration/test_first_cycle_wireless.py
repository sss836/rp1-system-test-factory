"""Frozen legacy companion recovery. No robot, production data or notifications."""

import io
import json
import tarfile
from datetime import UTC, datetime

import pytest
from app.services import first_cycle_wireless as first
from app.services import frozen_wireless as radio
from app.services.business_db import digest
from test_wireless_contract import END, ENV, IMAGE, ROBOT, SN, entry, projection, raw


@pytest.fixture
def legacy_case(tmp_path, monkeypatch):
    cycle = dict(sn=SN, cycle_id=SN + "#1", n=1, opened_at=datetime(2026, 1, 1, tzinfo=UTC))
    body = {"backup_fingerprint": "a" * 64}
    report = dict(
        sn=SN,
        robot_id=ROBOT,
        source_kind="ros2",
        report_id="new",
        factory_observations=dict(environment=ENV),
    )
    rp = dict(entry(report), plugin_id="RP002", report_id="new")
    assessment = entry(dict(inputs={"RP002": rp["sha256"]}))
    table = dict(board_evidence=[rp], board_assessments=[assessment], wifi_tests=[], segments=[])
    batch = assessment["sha256"]
    base = radio.resolve(SN, ROBOT, cycle, batch, [table], body, END)
    members = []
    bundle = tmp_path / "bundle.tar"
    with tarfile.open(bundle, "w") as tar:
        for uid in ("first", "second"):
            text = json.dumps(
                dict(
                    segment_id=uid,
                    sn=SN,
                    robot_id=ROBOT,
                    source_kind="ros2",
                    state="sealed",
                    ended_at="2026-01-01T04:00:00Z",
                )
            )
            data = text.encode()
            table["segments"].append(dict(sn=SN, segment_id=uid, manifest=text))
            meta = tarfile.TarInfo(f"segments/{uid}/manifest.json")
            meta.size = len(data)
            tar.addfile(meta, io.BytesIO(data))
            members.append(
                dict(
                    path=meta.name,
                    kind="segment_manifest",
                    bytes=len(data),
                    sha256=digest(data),
                    source_kind="real",
                )
            )
    archive = dict(
        id="aid",
        trace_sha256="1" * 64,
        manifest=dict(files=members),
        storage_path="bundle.tar",
        evidence_id="eid",
        submitted_at=datetime(2026, 1, 2, tzinfo=UTC),
    )

    def reading(*args, **kwargs):
        row = projection(raw(*args, **kwargs))
        return {
            k: v
            for k, v in row.items()
            if k not in ("sn", "source_kind", "robot_id", "report_id", "image", "sha256")
        }

    item = dict(
        id=archive["id"],
        serial_number=SN,
        source_kind="real",
        model="24轴",
        robot_id=ROBOT,
        submitted_at=archive["submitted_at"],
        state="就绪",
        applicability="适用",
        report_id="old",
        uuid=IMAGE["uuid"],
        factory=IMAGE["version"],
        build=IMAGE["build"],
        measurements=[
            reading("SYS-014"),
            reading("SYS-015"),
            reading("SYS-015", received=8000, stamp="2026-01-01T10:01:02Z"),
        ],
    )
    candidates = [archive]
    monkeypatch.setattr(first, "many", lambda *a, **kw: candidates)
    monkeypatch.setattr(first.inspection, "snapshots", lambda *a, **kw: [item])
    monkeypatch.setattr(first, "path_for", lambda *a: bundle)

    def recover():
        return first.recover(None, cycle, "24轴", ROBOT, batch, [table], body, END, base)

    return recover, base, cycle, body, item, table, candidates, bundle


def test_verified_companion_only_at_first_submission(legacy_case):
    recover, base, *_ = legacy_case
    result = recover()
    assert result == recover() and not base["wireless_history"]
    assert len(result["wireless_history"]) == 3 and not result["submitted_wireless"]
    assert result["wireless_links"]["SYS-014"]["origin"] == "archive"
    assert result["wireless_links"]["SYS-015"]["verdict"] == "不通过"
    assert result["wireless_links"]["SYS-015"]["report_id"] == "old"
    assert result["assessed_rp002"] == "new"
    proof = result["wireless_source_archive"]
    assert proof["archive_id"] == "aid" and proof["evidence_id"] == "eid"
    assert len(proof["segment_manifests"]) == 2 and len(proof["measurement_ids"]) == 3


@pytest.mark.parametrize(
    "case",
    [
        "other_round",
        "missing_start",
        "revision",
        "image",
        "build",
        "other_robot",
        "sn",
        "other_model",
        "simulated",
        "pending",
        "duplicate",
        "new_data",
        "direct",
        "previous",
        "missing",
        "before",
        "future",
        "unknown",
        "empty",
        "changed",
        "partial",
        "unverified",
        "mixed",
    ],
)
def test_unproven_companion_keeps_existing_facts(legacy_case, case):
    recover, base, cycle, body, item, table, candidates, _ = legacy_case
    old = candidates[0]
    if case == "other_round":
        cycle["n"] = 2
    if case == "missing_start":
        cycle.pop("opened_at")
    if case == "revision":
        body.clear()
    if case == "image":
        item["uuid"] = "different"
    if case == "build":
        item["build"] = "different"
    if case == "other_robot":
        item["robot_id"] = "other"
    if case == "sn":
        item["serial_number"] = "other"
    if case == "other_model":
        item["model"] = "28轴"
    if case == "simulated":
        item["source_kind"] = "simulated"
    if case == "pending":
        item["state"] = "待补传"
    if case == "duplicate":
        candidates.append(dict(old, id="other"))
    if case == "new_data":
        table["wifi_tests"].append({})
    if case == "direct":
        body["wireless_records"] = [{}]
    if case == "previous":
        base["wireless_history"] = [{}]
    if case == "missing":
        candidates.clear()
    if case == "before":
        item["measurements"][0]["saved"] = "2025-12-31T23:59:59Z"
    if case == "future":
        item["measurements"][0]["saved"] = "2026-01-03T00:00:00Z"
    if case == "unknown":
        base["wireless_image"] = None
    if case == "empty":
        old["manifest"]["files"] = []
    if case == "changed":
        table["segments"][0]["manifest"] += " "
    if case == "partial":
        table["segments"].pop()
    if case == "unverified":
        old["manifest"]["files"][0]["source_kind"] = "simulated"
    if case == "mixed":
        table["segments"][0]["sn"] = "other"
    assert recover() is base


def test_invalid_bundle_never_associates(legacy_case):
    recover, _, _, _, _, _, _, bundle = legacy_case
    data = bundle.read_bytes()
    bundle.write_bytes(data.replace(b"sealed", b"change", 1))
    with pytest.raises(ValueError, match="清单校验失败"):
        recover()
