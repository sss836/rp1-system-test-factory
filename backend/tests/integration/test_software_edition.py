import json
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.core.errors import AppError
from app.services import installed_packages as packages
from app.services import robot_ledger as ledger
from app.services.business_db import digest, one
from app.services.illustrated_pdf import Print
from app.services.ledger_report_pdf import font
from app.workers.mfg_worker import process_outbox
from test_ledger_feishu_pdf import Probe, prepare
from test_unified import BASE, send
from test_unified import desk as desk  # noqa: F401


def inventory():
    payload = json.dumps(
        dict(
            robot_id="R1",
            source_kind="ros2",
            created_at="2026-12-29T08:43:06Z",
            details={
                "packages": [dict(name=name, version="2.0.1+ci.1-1") for name in packages.PURPOSE]
            },
        )
    )
    sha = digest(payload.encode())
    assess = json.dumps(dict(inputs=dict(RP005=sha)), sort_keys=True)
    batch = digest(assess.encode())
    return batch, dict(
        board_assessments=[dict(payload=assess, sha256=batch)],
        board_evidence=[dict(plugin_id="RP005", sha256=sha, payload=payload)],
    )


def test_exact_source():
    batch, tables = inventory()
    assert not packages.inventory(tables, "0" * 64, "R1")
    assert not packages.inventory(tables, batch, "R2")
    assert len(packages.inventory(tables, batch, "R1")["rows"]) == 19
    tables["board_evidence"][0]["payload"] += " "
    with pytest.raises(AppError):
        packages.inventory(tables, batch, "R1")


@pytest.mark.parametrize("number", [1, 19, 20, 39])
def test_package_pages(number):
    batch, tables = inventory()
    software = packages.inventory(tables, batch, "R1")
    software["rows"] = (software["rows"] * 3)[:number]
    software["total"] = number
    obj = Print(dict(software=software, sn="R1", cycle_n=1, revision=3), font(), "test", [], [], [])
    assert len(obj.chapters) == (number + 18) // 19
    for fn, args in obj.chapters:
        fn(*args)
    obj.c.save()
    text = subprocess.check_output(
        ["pdftotext", "-layout", "-", "-"], input=obj.out.getvalue()
    ).decode()
    assert text.count("2.0.1+ci.1-1") == number and text.count("已安装软件版本") == len(
        obj.chapters
    )


def test_admin_edition_never_changes_original_and_deduplicates(desk, business_app, monkeypatch):
    http, app, *_, body = desk
    for g in ["LINE", "QA"]:
        monkeypatch.setenv("MFG_CHAT_" + g, "original")
    monkeypatch.setenv("MFG_LEDGER_PDF_CHAT_SHA256", digest(b"original"))
    rid = send(http, body).json()["data"]["report_id"]
    path = BASE + "/reports/" + rid
    probe = Probe()
    bot = SimpleNamespace(api=probe)
    with app.state.engine.begin() as conn:
        ledger.render_report(conn, rid)
        event = one(conn, "SELECT * FROM mfg_outbox WHERE kind='card.ledger_report'")
        process_outbox(conn, bot, prepare(conn, event))
    orig = http.get(path + ".pdf").content
    payload = dict(
        reason="增加软件明细", confirmed=True, preview_sha256="0" * 64, original_sha256=digest(orig)
    )

    def send_copy():
        return http.post(
            path + "/software-edition", json=payload, headers={"Idempotency-Key": uuid4().hex}
        )

    assert send_copy().status_code == 403
    business_app[2]("MFG_ADMIN")
    assert send_copy().status_code == 409
    batch, tables = inventory()
    monkeypatch.setattr(
        packages,
        "inventory",
        lambda *_: dict(rows=[("roboparty-bms", "电池管理软件", "1.6.9-1")], total=1),
    )
    copy = http.get(path + ".pdf?view=software")
    assert copy.status_code == 200 and copy.content != orig
    payload["preview_sha256"] = digest(copy.content)
    first = send_copy()
    assert first.status_code == 200, first.text[:130]
    assert send_copy().json()["data"]["reused"]
    with app.state.engine.begin() as conn:
        source = one(
            conn, "SELECT * FROM mfg_outbox WHERE id=:id", id=first.json()["data"]["source_event"]
        )
        assert ledger.notification(conn, rid)["state"] == "SENT"
        process_outbox(conn, None, source)
        job = one(
            conn, "SELECT * FROM mfg_outbox WHERE kind='message.deliver' ORDER BY id DESC LIMIT 1"
        )
        process_outbox(conn, bot, job)
        assert len(probe.calls) == 4
        name, pdf, _ = probe.calls[2][1]["files"]["file"]
        assert "软件明细版" in name and pdf == copy.content
    assert http.get(path + ".pdf").content == orig
