import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.services import alerts
from app.services.business_db import enqueue, many, one, query
from app.workers.mfg_worker import run_one
from test_approvals import decide, drain, task, upload
from test_approvals import remote as remote

from fake_feishu import approval as fake_state


def test_cards_end_to_end_and_no_duplicate_recipient(
    business_app, sample_export, remote, monkeypatch
):
    client, app, login = business_app
    for group in ("LINE", "QA", "ALERT"):
        monkeypatch.setenv("MFG_CHAT_" + group, "fake-" + group)
    fake_state.messages.clear()
    qa = "test-" + login("MFG_QA")
    login("MFG_OPERATOR")
    engine = app.state.engine
    uid = upload(client, sample_export)
    drain(engine, remote[0])
    decide(remote, engine, task(engine, "review"), "approve", qa)
    decide(remote, engine, task(engine, "release"), "approve", qa)
    rows = remote[1].get("/_fake/messages").json()["items"]
    assert [x["receive_id"] for x in rows][:1] == ["fake-QA"]
    assert sorted(x["receive_id"] for x in rows[1:]) == ["fake-LINE", "fake-QA"]
    assert (
        json.loads(rows[0]["content"])["header"]["title"]["content"]
        == "【模拟数据 simulated】整机测试待审核"
    )
    assert all(
        json.loads(x["content"])["header"]["title"]["content"].startswith("【模拟数据 simulated】")
        for x in rows[1:]
    )
    assert "/archives/" + uid in rows[0]["content"]
    with engine.begin() as conn:
        query(
            conn,
            "UPDATE mfg_outbox SET done_at=NULL WHERE kind IN ('message.deliver','card.released')",
        )
    drain(engine, remote[0])
    assert len(fake_state.messages) == 3


def test_detector_hours_offline_recovery_version_and_alert_group(business_app, remote, monkeypatch):
    client, app, login = business_app
    login("MFG_OPERATOR")
    engine = app.state.engine
    source = "S"
    client.put(
        "/api/v1/whole-machine/presence/" + str(uuid4()),
        json={
            "source_id": source,
            "station_name": "测试工位",
            "robots": [],
            "software_version": "1.0",
        },
    )
    now = datetime(2026, 1, 1, 22, 0, tzinfo=UTC)  # 06:00 in Shanghai
    monkeypatch.setenv("MFG_STATION_ALERT_HOURS", "08:00-22:00")
    with engine.begin() as conn:
        query(conn, "UPDATE mfg_stations SET last_seen_at=:at", at=now - timedelta(hours=2))
        alerts.detect(conn, now, min_version="2", free_bytes=0, backup_at=now - timedelta(hours=30))
        assert not one(conn, "SELECT id FROM mfg_outbox WHERE kind='card.station_offline'")
        now += timedelta(hours=3)
        alerts.detect(conn, now, min_version="2", free_bytes=0, backup_at=now - timedelta(hours=30))
        alerts.detect(
            conn,
            now + timedelta(minutes=2),
            min_version="2",
            free_bytes=0,
            backup_at=now - timedelta(hours=30),
        )
        query(conn, "UPDATE mfg_stations SET last_seen_at=:at", at=now + timedelta(minutes=3))
        alerts.detect(
            conn, now + timedelta(minutes=3), min_version="2", free_bytes=0, backup_at=now
        )
        for kind in ("card.station_offline", "card.station_online", "card.version_too_old"):
            assert (
                one(conn, "SELECT count(*) AS n FROM mfg_outbox WHERE kind=:kind", kind=kind)["n"]
                == 1
            )
        alerts.flush(conn, now + timedelta(hours=1))
        notices = many(conn, "SELECT payload FROM mfg_outbox WHERE kind='message.alert'")
        assert {r["payload"]["type"] for r in notices} >= {
            "alert.disk_low",
            "alert.connector_down",
            "alert.backup_stale",
        }
        assert any(r["payload"]["count"] >= 2 for r in notices)


def test_missing_chat_and_403_are_bounded(business_app, remote, monkeypatch):
    _, app, _ = business_app
    engine = app.state.engine
    fake_state.messages.clear()
    with engine.begin() as conn:
        enqueue(conn, "card.station_online", "no-group", {"station": "S", "minutes": 3})
    drain(engine, remote[0])
    assert not fake_state.messages
    monkeypatch.setenv("MFG_CHAT_LINE", "line")
    monkeypatch.setenv("MFG_CHAT_ALERT", "alert")
    fake_state.faults.add("message_403")
    with engine.begin() as conn:
        enqueue(conn, "card.station_online", "another", {"station": "S", "minutes": 3})
    drain(engine, remote[0])
    with engine.connect() as conn:
        assert (
            one(
                conn,
                "SELECT count(*) AS n FROM mfg_message_deliveries WHERE error='message_forbidden'",
            )["n"]
            == 2
        )
    assert not run_one(engine, remote[0])
