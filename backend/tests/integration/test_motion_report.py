import csv
import io
import json
import shutil
import subprocess
import tarfile
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.services.business_db import digest
from app.services.result_pdf import _chart
from reportlab.graphics.shapes import Path as PlotPath
from test_partial_result_reports import PATH, csv_data, upload


def encoded(value):
    return json.dumps(value, ensure_ascii=False).encode()


def segment(test_type, **overrides):
    return {
        "segment_id": str(uuid4()),
        "sn": "000Syn",
        "robot_id": "robot-synthetic",
        "source_kind": "simulated",
        "test_type": test_type,
        "state": "sealed",
        "policy": "模拟记录",
        "sha256": digest(uuid4().bytes),
        "started_at": "2026-01-01T00:00:00Z",
        "ended_at": "2026-01-01T00:00:30Z",
        "sample_counts": {"motion": 5},
        "valid_counts": {"motion": 4},
    } | overrides


def upload_bundle(client, aid, meta, trace, items):
    members = [("trace.json", "trace", trace)]
    for identity, summary in items:
        prefix = "segments/" + identity["segment_id"] + "/"
        members.extend(
            [
                (prefix + "manifest.json", "segment_manifest", encoded(identity)),
                (prefix + "summary.json", "segment_key_summary", encoded(summary)),
            ]
        )
    manifest = encoded(
        {
            "schema": "rp1.factory-evidence.v1",
            "sample_id": "000Syn",
            "csv_sha256": meta["sha256"],
            "trace_sha256": digest(trace),
            "software_version": "1.0",
            "created_at": datetime.now(UTC).isoformat(),
            "files": [
                {
                    "path": path,
                    "kind": kind,
                    "source_kind": "simulated",
                    "bytes": len(raw),
                    "sha256": digest(raw),
                }
                for path, kind, raw in members
            ],
        }
    )
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for path, _, data in [("manifest.json", "", manifest)] + members:
            info = tarfile.TarInfo(path)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    data = stream.getvalue()
    res = client.post(
        f"{PATH}/{aid}/evidence",
        headers={"Idempotency-Key": "motion-evidence"},
        json={
            "bundle_bytes": len(data),
            "bundle_sha256": digest(data),
            "manifest_sha256": digest(manifest),
        },
    )
    assert res.is_success, res.text
    url = "/api/v1/factory/evidence/" + res.json()["data"]["evidence_id"]
    assert client.put(url + "/content?offset=0", content=data).is_success
    complete = client.post(url + "/complete")
    assert complete.json()["data"]["state"] == "READY", complete.text


@pytest.mark.skipif(not shutil.which("pdftotext"), reason="Poppler used for PDF content assertions")
def test_report_pins_original_trace_and_segment_through_partial_updates(
    business_app, sample_export, tmp_path, monkeypatch
):
    from app.config import settings
    monkeypatch.setattr(settings(),"running_test_enabled",True)
    client, _, login = business_app
    login("MFG_OPERATOR")
    meta, original, raw_trace = sample_export
    trace = json.loads(raw_trace)
    csv_rows = list(csv.reader(io.StringIO(original.decode("utf-8-sig"))))
    traced = {r["record_id"]: r for r in trace["rows"]}
    for r in csv_rows[1:]:
        if r[7] != "SYS-013" and r[8] != "running":
            r[15] = traced[r[0]]["verdict"] = "通过"
    sink = io.StringIO()
    csv.writer(sink).writerows(csv_rows)
    raw = sink.getvalue().encode("utf-8-sig")
    meta = meta | {"sha256": digest(raw), "size_bytes": len(raw)}
    trace["csv_sha256"] = meta["sha256"]
    fixed = segment("walking")
    unlinked = segment("walking")
    other = segment("walking", robot_id="another-robot")
    wrong_summary = segment("walking")
    stat = {
        "minimum": 1,
        "maximum": 4,
        "mean": 2.5,
        "observations": 5,
        "valid": 4,
        "missing": 1,
        "label": "关节位置",
        "unit": "rad",
    }

    def summary(identity, channel):
        return identity | {
            "report_schema": "rp1.motion-report.v1",
            "statistics_basis": "stored_samples",
            "duration_seconds": 30,
            "metrics": {channel: stat},
            "trends": [
                {
                    "key": channel,
                    "label": "关节位置",
                    "unit": "rad",
                    "points": [
                        [0, 1, 1, 1, 1, 1, False],
                        [1, 2, 1, 3, 2, 2, False],
                        [5, None, None, None, 0, 1, True],
                        [30, 4, 4, 4, 1, 1, True],
                    ],
                }
            ],
        }

    walk = next(r for r in trace["source_history"] if r["row_key"] == "SYS-010/walking")
    walk["snapshot"]["evidence_inputs"] = [[fixed, other, wrong_summary], None]
    trace["source_history"].append(
        walk
        | {
            "source_token": "outdated-source-token",
            "snapshot": walk["snapshot"] | {"evidence_inputs": [[unlinked], None]},
        }
    )
    aid = upload(client, meta, raw, "motion", full=True).json()["data"]["id"]
    tr = encoded(trace)
    attached = client.post(
        f"{PATH}/{aid}/trace", content=tr, headers={"Idempotency-Key": "motion-trace"}
    )
    assert attached.is_success, attached.text
    upload_bundle(
        client,
        aid,
        meta,
        tr,
        [
            (fixed, summary(fixed, "joint.17.position")),
            (other, summary(other, "wrongRobotMetric")),
            (unlinked, summary(unlinked, "oldRecordMetric")),
            (wrong_summary, summary(wrong_summary | {"sn": "different-SN"}, "wrongSNMetric")),
        ],
    )

    def pdf(name):
        res = client.get(f"{PATH}/{aid}/latest-report.pdf")
        assert res.is_success, res.text[:200]
        f = tmp_path / name
        f.write_bytes(res.content)
        return subprocess.check_output(["pdftotext", "-layout", f, "-"]).decode()

    login("MFG_OPERATOR")
    partial = csv_data(raw, "PC-02", {"SYS-007": ("复测急停", "通过")})
    assert upload(client, meta, partial, "another-project", source_id="PC-02").is_success
    merged = pdf("report-with-trend.pdf")
    cover = merged.split("\f")[0]
    for value in ("模拟数据", "待补测", "未测试", "SYS-010", "父子项结论待核实"):
        assert value in cover
    assert "全部通过" not in cover
    for value in (
        fixed["segment_id"],
        "joint.17.position",
        "低频趋势",
        "复测急停",
        "PC-01",
        "PC-02",
        "基础自检明细",
    ):
        assert value in merged
    for value in (
        unlinked["segment_id"],
        other["segment_id"],
        "wrongRobotMetric",
        "oldRecordMetric",
        "wrongSNMetric",
    ):
        assert value not in merged

    replacement = csv_data(
        raw,
        "PC-03",
        {
            "SYS-010": ("本次行走复核", "待复核"),
            "SYS-010/walking": ("人工结论", "通过"),
            "SYS-010/running": ("本次未测", "未测试"),
        },
    )
    assert upload(client, meta, replacement, "new-measurement", source_id="PC-03").is_success
    retried = pdf("report-after-retest.pdf")
    assert "本次未测" in retried and fixed["segment_id"] not in retried
    assert "joint.17.position" not in retried and "横轴为片段内秒数" not in retried


def test_chart_breaks_on_empty_partial_and_disconnected_buckets():
    points = [
        [0, 0, 0, 0, 1, 1, False],
        [1, 1, 1, 1, 1, 1, False],
        [2, 1, 1, 1, 1, 2, False],
        [3, 2, 2, 2, 1, 1, False],
        [4, None, None, None, 0, 1, False],
        [5, 4, 4, 4, 1, 1, False],
        [6, 5, 5, 5, 1, 1, True],
        [7, 6, 6, 6, 1, 1, False],
    ]
    plot = _chart({"points": points}, 195)
    line = next(s for s in plot.contents if isinstance(s, PlotPath) and s.strokeWidth == 0.85)
    assert line.operators.count(1) == 1  # One lineTo between the first two complete buckets.


def test_28_axis_selection_includes_worst_measured_axes_and_retains_all_source_metrics():
    from app.services.report_channels import report_channels

    metrics = {}
    for axis in range(28):
        for field in (
            "position",
            "velocity",
            "torque",
            "motor_temperature",
            "mos_temperature",
            "tracking_rms",
            "voltage",
            "fault_code",
            "policy_target",
        ):
            metrics[f"joint.{axis}.{field}"] = dict(
                valid=1, missing=0, minimum=-1, maximum=1, maximum_valid_gap_seconds=None
            )
    for key in (
        "battery.voltage",
        "battery.current",
        "battery.soc",
        *(f"imu.quaternion.{c}" for c in "wxyz"),
    ):
        metrics[key] = dict(valid=1, minimum=0, maximum=1, missing=0)
    metrics["joint.17.torque"]["minimum"] = -45
    metrics["joint.27.velocity"]["maximum"] = 23
    metrics["joint.2.position"]["maximum_valid_gap_seconds"] = 75
    metrics["joint.6.position"].update(valid=0, missing=50, minimum=None, maximum=None)
    metrics["joint.15.motor_temperature"]["maximum"] = 67
    series = [
        {"key": k, "points": [[0, 1, 1, 1, s["valid"], 1, False]]} for k, s in metrics.items()
    ]
    rows, graphs = report_channels(metrics, series)
    assert len(metrics) == 259 and len(series) == 259
    assert len(rows) == 12 and list(rows)[:3] == [
        "battery.voltage",
        "battery.current",
        "battery.soc",
    ]
    assert {
        "joint.17.torque",
        "joint.27.velocity",
        "joint.2.position",
        "joint.6.position",
        "joint.15.motor_temperature",
    } <= rows.keys()
    assert graphs == ["battery.voltage", "imu.quaternion.w", "joint.17.torque", "joint.27.velocity"]
