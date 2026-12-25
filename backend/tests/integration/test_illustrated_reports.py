"""Copy beside test_robot_ledger.py for the site's isolated PostgreSQL suite."""

import hashlib
import io
import json
import subprocess
import zipfile

import pytest
import test_robot_ledger as t
from app.core.errors import AppError
from app.services import illustrated_inputs as inputs
from app.services import ledger_report_pdf, report_trace, robot_ledger


def test_illustrated_trace_roles_and_immutable_files(business_app, monkeypatch):
    client, app, login = business_app
    login("MFG_OPERATOR")
    t.as_station(app, client, "PC-01")
    events = [
        t.event(key, "不适用" if key == "SYS-011" else "通过", wall=i + 1000)
        for i, key in enumerate(t.ALL_ROWS)
    ]
    assert t.post(client, events).is_success
    data = t.submit(client, t.read(client), []).json()["data"]
    rid = data["report_id"]
    route = t.BASE + t.SN + "/reports/" + rid
    with app.state.engine.begin() as conn:
        robot_ledger.render_report(conn, rid)
        ctx = robot_ledger.report_context(conn, rid)
    original = client.get(route + ".pdf").content
    assert hashlib.sha256(original).hexdigest() == ctx["sha256"]
    assert client.get(route + ".pdf?view=illustrated").content == original
    # A later event must not be included in the zip or change the booklet.
    assert t.post(client, [t.event("SYS-009", "不通过", wall=9000)]).is_success
    bundle = client.get(route + "/trace.zip")
    assert bundle.status_code == 200
    with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
        assert archive.read("report/original.pdf") == original
        assert len(json.loads(archive.read("ledger/events.json"))) == len(events)
        for row in archive.read("SHA256SUMS").decode().splitlines():
            sha, path = row.split("  ")
            assert hashlib.sha256(archive.read(path)).hexdigest() == sha
    assert client.get(route.replace(t.SN, "OTHER") + "/trace.zip").status_code == 404
    login("MFG_VIEWER")
    assert client.get(route + "/trace.zip").status_code == 403
    assert client.get(route + ".pdf?view=original").content == original
    # Simulate a historical layout without changing its stored bytes.
    monkeypatch.setattr(inputs, "LAYOUT", "future-layout")
    derivative = client.get(route + ".pdf?view=illustrated").content
    assert derivative != original and b"%PDF" in derivative[:4]
    assert (
        client.get(route + ".pdf", headers={"X-RP1-Internal-Identity": "mock"}).content
        == derivative
    )
    assert client.get(route + ".pdf").content == original
    text = subprocess.check_output(
        ["pdftotext", "-layout", "-", "-"], input=derivative
    ).decode()
    assert "图文副本" in text and "未关联" in text and "原始实测摘要" not in text
    assert "SYS-014" in text and "SYS-015" in text and "不通过" not in text
    assert "软件归零测试" not in text
    with pytest.raises(AppError):
        report_trace.verified_events(ctx, events[:-1])
    with pytest.raises(AppError):
        report_trace.manifest_checked(
            ctx, {"fingerprint": "0" * 64, "manifest": {"cycle_id": t.CYCLE}}
        )
    with pytest.raises(AppError):
        report_trace.write_bundle(io.BytesIO(), ctx, [], events, b"wrong")


@pytest.mark.parametrize("axes", [24, 28])
def test_zero_summary_pins_effective_event_only(axes):
    rows = [{"row_key": "SYS-006", "head": "source"}]
    row = {
        "test_name": "软件归零与刻线核对",
        "actual_result": f"人工核对：通过，记录时间 2026-12-22T09:30:58+00:00。缓降前实测 · {axes}/{axes} 轴均在 ±0.5° 内，最大绝对偏差 0.35°。\n不可公开",
    }
    e = {
        "event_id": "source",
        "cycle_id": "X#1",
        "row_key": "SYS-006",
        "summary": {"row": row},
    }

    def check():
        return inputs.zero_summary(rows, [e], str(axes) + "轴", "X#1")

    assert check()["within"] == axes and check()["maximum"] == 0.35
    assert "不可公开" not in str(check())
    row["actual_result"] = "命令角 0.25°"
    assert "within" not in check() and "maximum" not in check()
    e["cycle_id"] = "X#2"
    assert not check()


def test_select_channels_without_filling_gaps():
    series = [
        {
            "key": k,
            "unit": "A",
            "points": [
                [0, 1, 1, 1, 1, 1, False],
                [1, None, None, None, 0, 1, False],
                [2, 2, 2, 2, 1, 1, True],
            ],
        }
        for k in ["battery.current", "private.field"]
    ]
    obj = {
        "metrics": {v["key"]: {"valid": 2} for v in series},
        "trends": series,
        "state": "interrupted",
        "test_type": "walking",
    }
    m = inputs.motion(obj)
    assert len(m["charts"]) == 1 and m["charts"][0]["points"] == series[0]["points"]
    assert "private.field" not in str(m) and m["state"] == "已中断"
    obj["metrics"]["battery.current"]["valid"] = 0
    assert not inputs.motion(obj)["charts"]


def test_long_report_paging_and_simulation():
    ctx = {
        "id": "abc",
        "report_rows": [
            {"row_key": k, "display": "未测试", "name": k} for k in t.ALL_ROWS if "/" not in k
        ],
        "overall": "部分功能待测试",
        "sn": "UNIT",
        "cycle_n": 1,
        "revision": 1,
        "event_count": 0,
        "basis_digest": "0" * 64,
        "simulated": True,
        "motions": [
            inputs.motion({"metrics": {}, "trends": [], "test_type": "walking"})
            for _ in range(7)
        ],
    }
    text = subprocess.check_output(
        ["pdftotext", "-layout", "-", "-"], input=ledger_report_pdf.render(ctx)
    ).decode()
    assert (
        text.count("模拟数据") == 10
        and "运动概览续表" in text
        and "部分功能待测试" in text
    )


def test_linked_zero_requires_matching_evidence(monkeypatch):
    from app.services import results, special_results

    rows = [{"row_key": "SYS-006", "head": "new"}]
    linked = {"id": "submitted", "robot_id": "R"}
    event = {
        "row_key": "SYS-006",
        "event_id": "new",
        "verdict": "通过",
        "summary": {"row": {"robot_id": "R", "record_id": "record"}},
    }

    def effective(conn, aid):
        assert aid == "submitted"
        return [
            {
                "row_key": "SYS-006",
                "record_id": "record",
                "source_archive_id": "origin",
                "verdict": "通过",
            }
        ]

    def checked(*args):
        return {
            "state": "就绪",
            "attempt": {
                "angles_deg": [0.168] * 28,
                "max_abs_deg": 0.168,
                "dof": 28,
                "reviewed_at": "2026-12-22T06:30:00Z",
                "decision": "通过",
                "run_id": "run",
                "result_id": "rid",
            },
        }

    monkeypatch.setattr(results, "effective_rows", effective)
    monkeypatch.setattr(special_results, "zero_for", checked)

    def fetch():
        return inputs.linked_zero(None, linked, rows, [event], {"measured": True})

    zero = fetch()
    assert (
        zero["within"] == 28
        and zero["maximum"] == 0.168
        and zero["source_archive_id"] == "origin"
    )
    event["summary"]["row"]["record_id"] = "other"
    assert fetch() == {"measured": True}
    event["summary"]["row"].update(record_id="record", robot_id="other")
    assert fetch() == {"measured": True}
