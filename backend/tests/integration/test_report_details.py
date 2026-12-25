"""Frozen publication boundary, with synthetic events and no hardware."""

from app.services import report_details as d


def test_basic_catalog_missing_fields_and_no_raw_output():
    key = "SYS-001/RP022"
    states = {key: {"status": "有效", "verdict": "待复核"}}
    rows = {
        key: {
            "actual_result": "固件版本：0x0008\n硬件版本：0x0001\n允许版本清单未提供\nsecret-note"
        }
    }
    data = d.basic_details(states, rows)
    assert len(data) == len({r[0] for r in data}) == 17
    assert sum(i[2] == "未测试" for i in data) == 16
    r = next(r for r in data if r[0] == "RP022")
    assert r[2] == "待复核" and "0x0008" in r[3] and "未提供" in r[3]
    assert "secret-note" not in str(data)
    assert "不通过" not in str(d.basic_details({key: {"verdict": "不通过"}}, rows))


def test_motor_never_fills_from_other_measurement_or_ambiguous_prefix():
    fw = "can0/1：V5.0.0.109；can0/2：V5.0.0.109"
    prefix = (
        "工位参数版本 SHA256 "
        + "a" * 64
        + "\n观察时间：2026-12-21T10:01:00Z。\n"
        + "x" * 520
        + "\n"
    )
    line = "can0/1：型号 2；FW 0.1.9；HW 0.1.0；协议 0.0.1.17。 KP 实际 0 ～ 500，期望 0 ～ 500"
    full = prefix + line
    short = prefix + "…（摘要已截短）"
    old = full.replace("10:01", "10:00")
    p = d.motor_details(fw, short, [full, old, full])
    assert len(p["buses"]) == 2 and p["params"]["can0/1"]["KP"] == (
        "0",
        "500",
        "0",
        "500",
    )
    assert not p["truncated"] and "can0/2" not in p["params"]
    for files in ([old], [full, full + "x"]):
        p = d.motor_details(fw, short, files)
        assert p["truncated"] and not p["params"]


def test_no_wireless_from_unbound_board_or_arbitrary_summary():
    from app.services.frozen_wireless import resolve
    from app.services.illustrated_inputs import wireless_view

    result = resolve("UNIT", "unit-A", dict(n=1), None, [], {}, "2026-12-21T10:00:00Z")
    assert all(v["reason"] for v in result["wireless_links"].values())
    assert wireless_view(
        [{"row_key": "SYS-001", "supplement": {"wireless": {"SYS-014": "需复测"}}}]
    ) == {"SYS-014": {"status": "需复测"}}


def test_zero_advisory_does_not_rewrite_manual_verdict():
    row = dict(
        test_name="软件归零测试",
        row_key="SYS-006",
        model_dof=28,
        actual_result="人工核对：通过，记录时间 2026-12-21T11:02:03Z。缓降前实测 · 1/28 轴超出 ±0.5°，角度仅供参考，按现场刻线核对结果人工判定。",
    )
    event = dict(row_key="SYS-006", event_id="x", cycle_id="UNIT#1", summary={"row": row})
    value = d.zero_summary([{"row_key": "SYS-006", "head": "x"}], [event], "28轴", "UNIT#1")
    assert value["within"] == 27 and value["manual"] == "通过" and value["maximum"] is None
