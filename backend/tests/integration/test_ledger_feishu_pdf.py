import json
from types import SimpleNamespace

import pytest
import test_robot_ledger as t
from app.core.errors import AppError
from app.services import robot_ledger as ledger
from app.services.business_db import digest, many, one
from app.services.feishu import ledger_pdf, messages
from app.services.feishu.client import FeishuError
from app.workers.mfg_worker import process_outbox


class Probe:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def tenant_token(self):
        return "mock"

    def request(self, method, path, **kw):
        self.calls.append((path, kw))
        assert method == "POST" and kw["retry_attempts"] == 1
        if path == "/open-apis/im/v1/files":
            if self.fail == "permission":
                raise FeishuError(403, 99991672, "hidden")
            if self.fail == "key":
                return {"data": {}}
            return {"data": {"file_key": "mock-upload"}}
        assert path == "/open-apis/im/v1/messages"
        if self.fail == "receipt":
            return {"data": {}}
        return {"data": {"message_id": "receipt", "msg_type": "file", "chat_id": "original"}}


@pytest.fixture
def pdf_case(business_app, monkeypatch):
    for group in ["LINE", "QA"]:
        monkeypatch.setenv("MFG_CHAT_" + group, "original")
    monkeypatch.setenv("MFG_LEDGER_PDF_CHAT_SHA256", digest(b"original"))
    client, app, login = business_app
    login("MFG_OPERATOR")
    t.as_station(app, client, "PC-01")
    assert t.post(
        client,
        [
            t.event(key, "不适用" if key == "SYS-011" else "通过", wall=i + 1000)
            for i, key in enumerate(t.ALL_ROWS)
        ],
    ).is_success
    rid = t.submit(client, t.read(client), []).json()["data"]["report_id"]
    with app.state.engine.begin() as conn:
        ledger.render_report(conn, rid)
        event = one(conn, "SELECT * FROM mfg_outbox WHERE kind='card.ledger_report'")
        yield conn, rid, event


def prepare(conn, source):
    process_outbox(conn, None, source)
    jobs = many(conn, "SELECT * FROM mfg_outbox WHERE kind='message.deliver'")
    assert len(jobs) == 1 and set(jobs[0]["payload"]) == {"delivery_id", "ledger_pdf"}
    return jobs[0]


def test_pdf_delivery_dedup_and_audit(pdf_case):
    conn, rid, event = pdf_case
    job = prepare(conn, event)
    assert prepare(conn, event)["id"] == job["id"]
    bot = SimpleNamespace(api=Probe())
    process_outbox(conn, bot, job)
    messages.send(conn, bot, job)
    first, second = bot.api.calls
    name, pdf, mime = first[1]["files"]["file"]
    assert first[1]["data"] == {"file_type": "pdf", "file_name": name}
    assert (
        t.SN in name
        and name.endswith(".pdf")
        and mime == "application/pdf"
        and pdf.startswith(b"%PDF-")
    )
    assert ledger.report_context(conn, rid)["sha256"] == digest(pdf)
    msg = second[1]["json"]
    assert msg["msg_type"] == "file" and json.loads(msg["content"]) == {"file_key": "mock-upload"}
    assert msg["receive_id"] == "original" and msg["uuid"] == job["payload"]["delivery_id"]
    assert ledger.notification(conn, rid)["state"] == "SENT"
    detail = one(conn, "select detail from mfg_audit where action='ledger.feishu_pdf_sent'")[
        "detail"
    ]
    assert detail["sha256"] == digest(pdf) and detail["confirmed_chat"] and detail["confirmed_type"]


@pytest.mark.parametrize("failure", ["permission", "key", "receipt"])
def test_failure_does_not_claim_sent_and_retry_uses_same_uuid(pdf_case, failure):
    conn, rid, event = pdf_case
    job = prepare(conn, event)
    bot = SimpleNamespace(api=Probe(failure))
    process_outbox(conn, bot, job)
    assert ledger.notification(conn, rid)["state"] != "SENT"
    assert one(conn, "SELECT sent_at FROM mfg_message_deliveries")["sent_at"] is None
    assert not one(conn, "SELECT id FROM mfg_audit WHERE action='ledger.feishu_pdf_sent'")
    bot.api.fail = None
    process_outbox(conn, bot, job)
    assert ledger.notification(conn, rid)["state"] == "SENT"
    assert {c[1]["json"]["uuid"] for c in bot.api.calls if c[0].endswith("/messages")} == {
        job["payload"]["delivery_id"]
    }


def test_only_real_report_and_original_chat(pdf_case, monkeypatch):
    conn, rid, event = pdf_case
    assert not ledger_pdf.file_delivery("card.ledger_retest", event["payload"], {"original"})
    assert not ledger_pdf.file_delivery(event["kind"], {"source_kind": "simulated"}, {"original"})
    monkeypatch.setenv("MFG_CHAT_QA", "changed")
    with pytest.raises(AppError, match="report_chat_changed"):
        messages.prepare(conn, event, event["kind"], event["payload"])
    assert not one(conn, "SELECT id FROM mfg_message_deliveries")
    monkeypatch.setenv("MFG_CHAT_QA", "original")
    job = prepare(conn, event)
    bot = SimpleNamespace(api=Probe())
    monkeypatch.setenv("MFG_LEDGER_PDF_CHAT_SHA256", digest(b"changed"))
    with pytest.raises(AppError, match="report_chat_changed"):
        messages.send(conn, bot, job)
    assert not bot.api.calls


def test_report_mismatch_rejected_before_upload(pdf_case):
    conn, rid, event = pdf_case
    for change in ({"sn": "other"}, {"source_kind": "simulated"}, {"expected_pdf_sha256": "bad"}):
        with pytest.raises(AppError):
            ledger_pdf.booklet(conn, event["payload"] | change)
