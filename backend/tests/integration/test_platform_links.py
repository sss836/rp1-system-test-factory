"""T11: card buttons and approval detail links open pages of the deployed web front end."""

import json
import os
from urllib.parse import quote

import pytest
from app.config import settings
from app.services.feishu import messages
from app.services.feishu.messages import PLATFORM_OVERVIEW, link_for, render_card
from test_approvals import decide, drain, task, upload
from test_approvals import remote as remote

from fake_feishu import approval as fake_state

BASE = "https://10.43.17.214:8443"
ARCHIVE = "0b6c3d0e-8f6e-4f5a-9b3e-2f1c6a7d8e90"
SN = "SN 01/A"
REPORT = "5d0f2a7e-3c1b-4e8a-9f60-7b2d4c1e8a35"
PAYLOADS = {
    "archive_id": ARCHIVE,
    "sn": SN,
    "station": "PC-01",
    "type": "alert.disk_low",
    "report_id": REPORT,
}
LEDGER_REPORT = quote(SN, safe="") + "/reports/" + REPORT + ".pdf"
# Expected path per front end: the platform routes are handled by frontend/src/navigation.ts
# (native /archives/{id} and /units/{sn}) and the factory overview (?view=outgoing).
EXPECTED = {
    "platform": {
        "archive": "/archives/" + ARCHIVE,
        "unit": "/units/" + quote(SN, safe=""),
        "stations": PLATFORM_OVERVIEW,
        "integration": PLATFORM_OVERVIEW,
        "ledger_report": "/api/v1/factory/outgoing/ledger/" + LEDGER_REPORT,
    },
    "mfg": {
        "archive": "/archives/" + ARCHIVE,
        "unit": "/units/" + quote(SN, safe=""),
        "stations": "/stations",
        "integration": "/admin/integration",
        "ledger_report": "/api/v1/factory/robot-ledgers/" + LEDGER_REPORT,
    },
}
CARD_PAGES = {
    "card.review_pending": "archive",
    "card.fail_items": "archive",
    "card.review_rejected": "archive",
    "card.released": "unit",
    "card.station_offline": "stations",
    "card.station_online": "stations",
    "card.version_too_old": "stations",
    "card.ledger_report": "ledger_report",
    "card.ledger_retest": "unit",
    "alert.worker_task_failed": "integration",
}


@pytest.fixture(params=["platform", "mfg"])
def target(request, monkeypatch):
    if request.param == "platform":
        monkeypatch.setenv("MFG_LINK_TARGET", "platform")
    else:
        monkeypatch.delenv("MFG_LINK_TARGET", raising=False)
    monkeypatch.delenv("MFG_DETAIL_LINK_TEMPLATE", raising=False)
    monkeypatch.setenv("MFG_PUBLIC_BASE_URL", BASE)
    if "MFG_DATABASE_URL" not in os.environ:
        monkeypatch.setenv("MFG_DATABASE_URL", "postgresql+psycopg://unused@localhost/unused")
    settings.cache_clear()
    yield request.param
    settings.cache_clear()


def test_every_template_kind_is_covered():
    kinds = {k for k in messages.TEMPLATES if k != "alert"} | {"alert"}
    assert kinds == {k if k.startswith("card.") else "alert" for k in CARD_PAGES}


@pytest.mark.parametrize("kind", CARD_PAGES)
def test_card_button_links(target, kind):
    url = BASE + EXPECTED[target][CARD_PAGES[kind]]
    assert link_for(kind, PAYLOADS) == url
    card = render_card(kind, PAYLOADS | {"detail_url": url})
    buttons = [a for e in card["elements"] if e["tag"] == "action" for a in e["actions"]]
    assert [b["url"] for b in buttons] == [url]


def test_link_template_still_wraps_the_mapped_path(target, monkeypatch):
    monkeypatch.setenv("MFG_DETAIL_LINK_TEMPLATE", "https://gw.example{path}")
    assert link_for("card.station_offline", PAYLOADS) == "https://gw.example" + (
        EXPECTED[target]["stations"]
    )


def form_values(instance):
    return {f["id"]: f["value"] for f in json.loads(instance["form"])}


def test_approval_and_card_links_end_to_end(
    business_app, sample_export, remote, monkeypatch, target
):
    client, app, login = business_app
    for group in ("LINE", "QA", "ALERT"):
        monkeypatch.setenv("MFG_CHAT_" + group, "chat-" + group)
    fake_state.messages.clear()
    qa = "test-" + login("MFG_QA")
    login("MFG_OPERATOR")
    engine = app.state.engine
    uid = upload(client, sample_export)
    drain(engine, remote[0])
    review = task(engine, "review")
    decide(remote, engine, review, "approve", qa)
    release = task(engine, "release")
    decide(remote, engine, release, "approve", qa)

    archive_url = BASE + "/archives/" + uid
    unit_url = BASE + "/units/000Syn"
    assert form_values(fake_state.instances[review["instance_code"]])["widget_detail_url"] == (
        archive_url
    )
    assert form_values(fake_state.instances[release["instance_code"]])["widget_detail_url"] == (
        unit_url
    )
    buttons = {
        json.loads(m["content"])["header"]["title"]["content"].removeprefix("【模拟数据 simulated】"): [
            a["url"]
            for e in json.loads(m["content"])["elements"]
            if e["tag"] == "action"
            for a in e["actions"]
        ]
        for m in fake_state.messages.values()
    }
    assert buttons == {"整机测试待审核": [archive_url], "整机已放行": [unit_url]}
