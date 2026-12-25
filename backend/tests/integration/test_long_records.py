"""Synthetic data only. Exercise the actual ledger, protected exports and 17-column routes."""

import base64
import csv
import hashlib
import io
import json
import subprocess
import zipfile

import pytest
import test_partial_result_reports as results
import test_robot_ledger as t
from app.core.errors import AppError
from app.core.record_limits import MAX_MOTOR_FIELD_CHARS, MAX_MOTOR_SUMMARY_BYTES, MOTOR_KEYS
from app.services import ledger_backup, report_details, robot_ledger
from app.services import ledger_core as core
from app.services.result_csv import parse_result_csv
from app.services.trace import TRACE_FIELDS


def record(key, n, size):
    addresses = [f"can{i // 7}/{1 + i % 7}" for i in range(n)]
    if key == "SYS-003":
        measured = "\n".join(f"{bus}：V5.0.0.109" for bus in addresses)
    else:
        measured = f"回执记录覆盖 {n}/{n} 台\n" + "\n".join(
            f"{bus}：型号 2；FW 0.1.9；HW 0.1.0；协议 0.0.1.17。 KP 实际 0 ～ 500，期望 0 ～ 500；KD 实际 0 ～ 5，期望 0 ～ 5；POS 实际 -1 ～ 1，期望 -1 ～ 1；SPD 实际 -2 ～ 2，期望 -2 ～ 2；TOR 实际 -3 ～ 3，期望 -3 ～ 3。 CAN_TIMEOUT {i} ms\n"
            f"{bus} 扩展项实测：Kt=3；CUR=-90 ～ 90；Pn401=1；Pn402=1；Pn403=1；PnE79={i}；PnE7A=1；PnE71=1；Pn407=1；PnE05=1；PnEB2=1；PnA13={i}；CAN_TIMEOUT={i}\n{bus} PnE79 写后实测 {i}（已核对）"
            for i, bus in enumerate(addresses)
        )
    if size >= 200000:
        # The last motor and readback must be parsed even beyond the old byte boundary.
        measured = "说明" * 15000 + "\n" + measured
    row = dict(
        row_key=key,
        model_dof=n,
        source_kind="ros2",
        actual_result=measured,
        criterion="期望量程，逐台核对",
        criterion_source="回执",
        notes='首行🦾\n"末行"',
    )
    summary = {"entry": {"row": row}}
    padding = size - len(core.canonical(summary))
    row["notes"] = "测" * (padding // 3) + "a" * (padding % 3) + row["notes"]
    assert len(core.canonical(summary)) == size
    return {**t.event(key, dof=n), "summary": summary}


@pytest.mark.parametrize("key", ["SYS-003", "SYS-004", "SYS-001", "SYS-003/child"])
def test_exact_wire_bytes(key):
    size = MAX_MOTOR_SUMMARY_BYTES if key in MOTOR_KEYS else 65536
    e = core.make_event(**record(key, 28, size))
    assert core.normalize(e) == e
    with pytest.raises(core.LedgerError, match="2 MiB" if key in MOTOR_KEYS else "哈希"):
        core.make_event(**record(key, 28, size + 1))
    e["summary"]["entry"]["row"]["notes"] = "改"
    with pytest.raises(core.LedgerError, match="哈希"):
        core.normalize(e)


@pytest.mark.parametrize("n", [24, 28])
def test_ledger_report_backup_and_trace(business_app, n):
    client, app, login = business_app
    login("MFG_OPERATOR")
    t.as_station(app, client, "PC-01")
    motors = [
        core.make_event(**record(key, n, MAX_MOTOR_SUMMARY_BYTES)) for key in sorted(MOTOR_KEYS)
    ]
    events = motors + [
        t.event(
            key,
            "不适用" if key == ("SYS-011" if n == 28 else "SYS-013") else "通过",
            wall=2000 + i,
            dof=n,
        )
        for i, key in enumerate(t.ALL_ROWS)
        if key not in MOTOR_KEYS
    ]
    response = t.post(client, events)
    assert response.status_code == 200, response.text[:300]
    assert t.post(client, motors).json()["data"]["duplicates"] == 2
    ledger = t.read(client)
    base = t.BASE + t.SN
    selected = client.get(base, params={"summary_ids": [e["event_id"] for e in motors]}).json()[
        "data"
    ]
    assert sorted([e["summary_sha256"] for e in selected["events"]]) == sorted(
        e["summary_sha256"] for e in motors
    )
    backup = base + "/cycles/1/backup"
    got = client.get(backup + "/view").json()["data"]
    for e in motors:
        row = next(r for r in got["rows"] if r["row_key"] == e["row_key"])
        assert all(
            row[k] == robot_ledger.summary_row(e)[k]
            for k in ("criterion", "notes", "actual_result")
        )
    # Upload real blocks and fetch them after a simulated workstation reconnect.
    tables = "sn_models manual_sample_origin board_snapshots board_evidence board_assessments calibration_checks light_observations calibration_confirmations wifi_tests dexhand_checks estop_pairing_checks functional_checks soc_observations segments attachments results report_source_history report_edit_history robot_result_cache report_edits robot_sample_binding dexhand_capture_hashes"
    facts = core.canonical(
        dict(
            sn=t.SN,
            cycle_id=t.CYCLE,
            rows=[robot_ledger.summary_row(e) for e in motors],
            tables={table: [] for table in tables.split()},
        )
    )
    hashes = []
    for start in range(0, len(facts), ledger_backup.BLOCK):
        block = facts[start : start + ledger_backup.BLOCK]
        sha = core.sha256_hex(block)
        assert client.post(backup + "/blocks/" + sha, content=block).is_success
        hashes.append(sha)
    file = dict(
        sha256=core.sha256_hex(facts),
        kind="facts",
        size=len(facts),
        name="fact.json",
        ref="index",
        item=1,
        parts=hashes,
    )
    manifest = dict(
        version=1,
        cycle_id=t.CYCLE,
        robot_id="UNIT",
        source_kind="ros2",
        model=f"{n}轴",
        files=[file],
        missing=[],
    )
    saved = client.post(backup, json=manifest)
    assert saved.is_success, saved.text[:300]
    recovered = b"".join(
        base64.b64decode(client.get(f"{backup}/files/{file['sha256']}/{i}").json()["data"]["data"])
        for i in range(len(hashes))
    )
    assert recovered == facts
    result = t.submit(client, ledger, [])
    assert result.is_success, result.text[:300]
    rid = result.json()["data"]["report_id"]
    with app.state.engine.begin() as conn:
        robot_ledger.render_report(conn, rid)
    path = base + "/reports/" + rid
    pdf = client.get(path + ".pdf").content
    text = subprocess.check_output(["pdftotext", "-layout", "-", "-"], input=pdf).decode()
    assert "逐台电机写后读回" in text and "末行" not in text
    assert "PnA13" in text and "CAN_TIMEOUT" in text
    assert text.count("已核对") >= n and "can3/" + str(n - 21) in text
    with zipfile.ZipFile(io.BytesIO(client.get(path + "/trace.zip").content)) as z:
        for e in motors:
            data = z.read(f"ledger/motors/{e['row_key']}/{e['event_id']}.json")
            assert core.sha256_hex(data) == e["summary_sha256"]
            assert json.loads(data) == e["summary"]


def encode(rows):
    buf = io.StringIO(newline="")
    csv.writer(buf).writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def test_csv_full_length_and_trace(business_app, sample_export):
    client, _, login = business_app
    login("MFG_OPERATOR")
    meta, raw, original = sample_export
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    trace = json.loads(original)
    for row in rows[1:]:
        if row[7] in MOTOR_KEYS and row[6] == "项目":
            item = next(r for r in trace["rows"] if r["record_id"] == row[0])
            for i in (13, 14, 16):
                tail = f'"\n末尾{row[7]}-{i}'
                suffix = (
                    "\n数据来源：simulated（模拟数据，不代表实机验收）"
                    if i == 16 and item.get("source_kind") == "simulated"
                    else ""
                )
                item[TRACE_FIELDS[i]] = "测" * (MAX_MOTOR_FIELD_CHARS - len(tail + suffix)) + tail
                row[i] = item[TRACE_FIELDS[i]] + suffix
    data = encode(rows)
    assert len(data) > 32 * 1024**2
    trace["csv_sha256"] = hashlib.sha256(data).hexdigest()
    result = results.upload(client, meta, data, "large", full=True)
    assert result.status_code == 201, result.text[:300]
    uid = result.json()["data"]["id"]
    assert results.upload(client, meta, data, "large", full=True).json()["data"]["id"] == uid
    path = results.PATH + "/" + uid
    assert client.get(path + "/file").content == data
    content = core.canonical(trace)
    response = client.post(
        path + "/trace", content=content, headers={"Idempotency-Key": "long-trace"}
    )
    assert response.is_success, response.text[:300]
    assert response.json()["data"]["trace_sha256"] == core.sha256_hex(content)
    details = client.get(path).json()["data"]["rows"]
    compact = client.get(path, params={"cells_only": True}).json()["data"]
    assert "effective_rows" not in compact
    for row in rows[1:]:
        if row[7] in MOTOR_KEYS and row[6] == "项目":
            projected = next(r for r in compact["rows"] if r["record_id"] == row[0])
            assert projected["cells"] == row and "actual_result" not in projected
            saved = next(r for r in details if r["record_id"] == row[0])
            for i in (13, 14, 16):
                assert saved[TRACE_FIELDS[i]] == row[i]
    pdf = client.get(path + "/latest-report.pdf")
    assert (
        pdf.is_success
        and "2097152"
        in subprocess.check_output(["pdftotext", "-", "-"], input=pdf.content).decode()
    )


def test_large_mixed_identity_and_atomic_refusal(business_app):
    client, _, login = business_app
    login("MFG_OPERATOR")
    valid = core.make_event(**record("SYS-003", 24, 70000))
    other = core.make_event(**record("SYS-004", 24, MAX_MOTOR_SUMMARY_BYTES))
    other["summary"]["entry"]["row"]["notes"] += "!"
    other["summary_sha256"] = core.sha256_hex(core.canonical(other["summary"]))
    other["event_id"] = core.compute_id(other)
    assert t.post(client, [valid, other]).status_code == 422
    assert t.read(client)["event_count"] == 0
    for key, value in (("row_key", "SYS-001"), ("sample_id", "OTHER")):
        bad = record("SYS-004", 24, 70000)
        bad["summary"]["entry"]["row"][key] = value
        with pytest.raises(core.LedgerError):
            core.make_event(**bad)
    regular = core.make_event(**record("SYS-001", 24, 65536))
    assert t.post(client, [regular] * 65).status_code == 413


def test_csv_not_a_general_limit_increase(sample_export):
    meta, raw, _ = sample_export
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    for key, col, limit in (
        ("SYS-001", 13, 65536),
        ("SYS-003", 12, 65536),
        ("SYS-004", 14, MAX_MOTOR_FIELD_CHARS),
    ):
        row = next(r.copy() for r in rows[1:] if r[7] == key and r[6] == "项目")
        row[col] = "x" * (limit + 1)
        with pytest.raises(AppError):
            parse_result_csv(encode([rows[0], row]), meta["source_id"], meta["source_kind"])


def test_history_requires_same_record():
    row = dict(
        row_key="SYS-004",
        record_id="same",
        sample_id="A",
        station_id="W",
        verdict="通过",
        started_at="2026-12-17T11:33:47",
        ended_at="2026-12-17T11:34:00",
        robot_id="R",
    )
    assert report_details.same_motor_test(row, row, "A")
    for k in row:
        assert not report_details.same_motor_test(row, dict(row, **{k: "changed"}), "A")
    assert not report_details.same_motor_test(row, row, "B")
    m = report_details.motor_details(
        "", "can0/1：型号 2；FW 0.1.9；HW 0.1.0；协议 0.0.1.17。 CAN_…（摘要已截短）", []
    )
    assert m["truncated"] and m["timeouts"] == 0
    fw = report_details.motor_details("can0/1：型号 2；FW 0.1.9；HW 0.1.0；协议 0.0.1.17。", "", [])
    assert fw["firmware"] == {"can0/1": "0.1.9"} and not fw["params"]


def test_large_partial_keeps_previous_csv_and_same_test_fields(business_app, sample_export):
    client, _, login = business_app
    login("MFG_OPERATOR")
    meta, raw, _ = sample_export
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    item = next(r for r in rows[1:] if r[7] == "SYS-004" and r[6] == "项目")
    item[10:12] = ["2025-01-02T01:02:03Z", "2025-01-02T01:02:05Z"]
    item[15] = "待复核"
    item[13] = "CAN_…（摘要已截短）"
    before = encode([rows[0], item])
    first = results.upload(client, meta, before, "before")
    assert first.is_success
    old = results.PATH + "/" + first.json()["data"]["id"]
    item[13] = "CAN_TIMEOUT 0 ms\n" + "测" * 1600000 + "\ncan3/7 PnA13 写后实测 3（已核对）"
    complete = encode([rows[0], item])
    assert len(complete) > 4 * 1024**2
    assert results.upload(client, meta, complete, "before").status_code == 409
    response = results.upload(client, meta, complete, "new-revision")
    assert response.is_success, response.text[:300]
    current = results.PATH + "/" + response.json()["data"]["id"]
    assert client.get(old + "/file").content == before
    assert client.get(current + "/file").content == complete
    new = client.get(current, params={"cells_only": True}).json()["data"]
    assert new["status"] == "PENDING" and not new["formal_statistics_eligible"]
    original = client.get(old).json()["data"]
    assert original["status"] == "SUPERSEDED"
    assert original["rows"][0]["row_version"] == 1
    assert new["rows"][0]["row_version"] == 2
    assert new["rows"][0]["cells"] == item
    for col in (0, 1, 2, 3, 7, 10, 11, 15):
        assert new["rows"][0]["cells"][col] == original["rows"][0]["cells"][col]
