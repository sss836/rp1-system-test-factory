"""Public report rows and the worker's Feishu summary use the frozen snapshot."""
from app.services.ledger_report_pdf import render, report_text
from app.services.robot_ledger import report_card


def snapshot(labels):
    rows = [{"row_key": f"SYS-{n:03}", "name": f"项目{n}", "display": label}
            for n, label in enumerate(labels, 1)]
    return dict(sn="DEMO-001", id="report-1", cycle_n=1, revision=1, event_count=4,
                overall="部分功能待测试", basis_digest="a" * 64, simulated=True,
                model="24轴", executor_name="测试员", station_id="模拟工位", report_rows=rows)


def test_mixed_snapshot_pdf_and_card_show_each_category():
    ctx = snapshot(["未测试", "需复测", "需复测", "待复核"])
    _, header, items, _ = report_text(ctx)
    summary = "未测试 1 项，需复测 2 项，待复核 1 项"
    assert dict(header)["整体结论"] == summary
    assert [item[-1] for item in items] == ["未测试", "需复测", "需复测", "待复核"]
    assert render(ctx).startswith(b"%PDF")
    card = report_card(ctx)
    assert card["counts"] == summary
    assert "SYS-001 项目1（未测试）" in card["pending_items"]
    assert "SYS-003 项目3（需复测）" in card["pending_items"]


def test_frozen_legacy_snapshot_keeps_original_wording():
    ctx = snapshot(["待测试"])
    _, header, items, _ = report_text(ctx)
    assert dict(header)["整体结论"] == "部分功能待测试"
    assert items[0][-1] == "待测试"
    assert report_card(ctx)["counts"] == "待测试 1 项"
