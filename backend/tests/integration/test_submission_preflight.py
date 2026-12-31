import pytest
from app.core.errors import AppError
from app.services import board_versions, report_details, report_freeze
from test_unified import URL, clean, send
from test_unified import desk as desk  # noqa: F401

CHECK = URL.replace("unified-submissions", "submission-preflight")


@pytest.mark.parametrize("desk", [24, 28], indirect=True)
def test_preflight_is_readonly_and_binding(desk):
    http, app, _, _, _, _, _, body = desk
    response = http.post(CHECK, json=body)
    assert response.status_code == 200, response.text[:250]
    result = response.json()["data"]
    assert result["state"] == "READY" and len(result["plan_digest"]) == 64
    assert http.post(CHECK, json=body).json()["data"] == result
    assert http.post(CHECK, json=body | {"event_count": 1 + body["event_count"]}).status_code == 409
    assert http.post(CHECK, json=body, headers={"X-CSRF-Token": "bad"}).status_code == 403
    request = body | {"plan_digest": result["plan_digest"]}
    assert send(http, request | {"tester_name": "王五"}).status_code == 409
    assert send(http, request | {"plan_digest": "0" * 64}).status_code == 409
    clean(app)
    sent = send(http, request)
    assert sent.status_code == 201, sent.text[:250]
    previous = http.post(CHECK, json=body).json()["data"]
    assert previous["state"] == "SUBMITTED"
    assert sent.json()["data"]["report_id"] == previous["report_id"]
    assert send(http, request).json()["data"]["report_reused"]


def test_receipt_failure_has_actionable_code(desk, monkeypatch):
    http, app, *_, body = desk

    def fail(*args):
        raise ValueError("private details")

    monkeypatch.setattr(report_freeze.motor_receipts, "inspect_motors", fail)
    for res in [http.post(CHECK, json=body), send(http, body)]:
        assert res.status_code == 409
        assert res.json()["error"]["code"] == "ledger_motor_incomplete"
        assert "private details" not in res.text
    clean(app)


def test_device_versions_only_from_observations():
    a = "已读取 19 个相关软件包\nroboparty-bms：1.6.9-1"
    b = "BMS 固件版本核对通过。\nBMS 固件版本 0x000B 符合允许版本。"

    def parse(a, b):
        return board_versions.observations(
            {"SYS-001/RP005": {"actual_result": a}, "SYS-001/RP022": {"actual_result": b}}
        )

    facts = parse(a, b)
    assert "BMS 服务版本 1.6.9，" in report_details.observation("RP005", a, facts)
    assert "电池固件版本 0X00000B" in report_details.observation("RP022", b, facts)
    assert parse("roboparty-bms：2.0.1", "固件版本：0X00aa") == {
        "format": 1,
        "bms_service": "2.0.1",
        "battery_firmware": "0X0000AA",
    }
    assert parse("roboparty-bms：1.6.9-alpha", "本次冻结标准：\n固件版本：0x002B") == {"format": 1}
    assert parse("", "固件版本：0x0000") == {"format": 1}
    with pytest.raises(AppError):
        parse(a, b + "\n固件版本：0xAA")
