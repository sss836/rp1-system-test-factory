import json
from pathlib import Path

import pytest
from app.services.feishu.messages import TEMPLATES, render_card


@pytest.mark.parametrize("key", sorted(TEMPLATES))
def test_card_snapshot(key):
    ctx = {
        "sn": "0001",
        "station": "PC-01",
        "minutes": 12,
        "version": "1.0",
        "minimum": "2.0",
        "count": 2,
        "submitter": "测试用户",
        "submitter_id": "fake-id",
        "comments": ["请复测"],
        "approvers": ["QA"],
        "detail_url": "https://example.invalid/units/0001",
        "token": "secret-test-value",
        "details": "记录 /var/lib/private/file.sql，token=hidden",
        "fail_items": "长" * 700,
    }
    card = render_card("alert.test" if key == "alert" else key, ctx)
    assert card == json.loads((Path(__file__).with_name("card_snapshots.json")).read_text())[key]
    content = json.dumps(card, ensure_ascii=False)
    assert (
        "secret-test-value" not in content
        and "hidden" not in content
        and "/var/lib" not in content
        and "长" * 351 not in content
    )
