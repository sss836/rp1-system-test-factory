"""Site configuration without native Feishu approvals (MFG_APPROVAL_CHANNEL=off),
MFG_STATION_ALERTS_ENABLED and one Feishu group used for QA, LINE and ALERT."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.config import settings
from app.services import alerts
from app.services.business_db import enqueue, many, one, query
from app.services.feishu import messages
from app.workers.mfg_worker import active_kinds, run_one
from test_approvals import upload


def approvals_off(monkeypatch):
    monkeypatch.setenv("MFG_APPROVAL_CHANNEL", "off")
    monkeypatch.delenv("MFG_APPROVAL_FORMS_FILE", raising=False)
    settings.cache_clear()


def test_channel_off_keeps_archives_pending_and_approval_events_queued(
    business_app, sample_export, monkeypatch
):
    client, app, login = business_app
    approvals_off(monkeypatch)
    login("MFG_OPERATOR")
    engine = app.state.engine
    assert not any(kind.startswith("approval.") for kind in active_kinds())
    uid = upload(client, sample_export)
    for _ in range(20):
        if not run_one(engine):
            break
    with engine.connect() as conn:
        assert one(conn, "SELECT count(*) AS n FROM mfg_approval_tasks")["n"] == 0
        waiting = one(
            conn,
            "SELECT done_at,failed_at,attempts FROM mfg_outbox WHERE kind='approval.review.create'",
        )
        # Untouched, so enabling a channel later still sends this archive for review.
        assert waiting == {"done_at": None, "failed_at": None, "attempts": 0}
        assert one(conn, "SELECT done_at FROM mfg_outbox WHERE kind='unit.recompute'")["done_at"]
    assert client.get("/api/v1/factory/robot-result-archives/" + uid).json()["data"][
        "status"
    ] == "PENDING"
    now = datetime.now(UTC)
    with engine.begin() as conn:
        alerts.detect(conn, now, min_version=None, free_bytes=10**15, backup_at=now)
        kinds = {r["kind"] for r in many(conn, "SELECT kind FROM mfg_alert_groups")}
    # No connector runs without native approvals; waiting approval events are no backlog.
    assert "alert.connector_down" not in kinds and "alert.outbox_backlog" not in kinds


def test_station_alerts_switch(business_app, monkeypatch):
    client, app, login = business_app
    login("MFG_OPERATOR")
    engine = app.state.engine
    client.put(
        "/api/v1/whole-machine/presence/" + str(uuid4()),
        json={"source_id": "S1", "station_name": "工位", "robots": [], "software_version": "1.0"},
    )
    now = datetime.now(UTC)
    with engine.begin() as conn:
        query(conn, "UPDATE mfg_stations SET last_seen_at=:at", at=now - timedelta(hours=2))
    monkeypatch.setenv("MFG_STATION_ALERTS_ENABLED", "false")
    settings.cache_clear()
    with engine.begin() as conn:
        alerts.detect(conn, now, min_version="9", free_bytes=10**15, backup_at=now)
        assert not many(conn, "SELECT id FROM mfg_outbox WHERE kind LIKE 'card.%'")
    monkeypatch.setenv("MFG_STATION_ALERTS_ENABLED", "true")
    settings.cache_clear()
    with engine.begin() as conn:
        alerts.detect(conn, now + timedelta(minutes=2), min_version="9", free_bytes=10**15,
                      backup_at=now)
        kinds = {r["kind"] for r in many(conn, "SELECT kind FROM mfg_outbox WHERE kind LIKE 'card.%'")}
    assert kinds == {"card.station_offline", "card.version_too_old"}


def test_one_group_for_all_chats_gets_one_card(business_app, monkeypatch):
    _client, app, _login = business_app
    for group in ("QA", "LINE", "ALERT"):
        monkeypatch.setenv("MFG_CHAT_" + group, " oc_same ")
    engine = app.state.engine
    with engine.begin() as conn:
        enqueue(conn, "card.released", "released:dedupe", {"sn": "SN-1", "source_kind": "real"})
        event = one(conn, "SELECT * FROM mfg_outbox WHERE dedupe_key='released:dedupe'")
        messages.prepare(conn, event, "card.released", event["payload"])
        rows = many(conn, "SELECT chat_id FROM mfg_message_deliveries")
        deliveries = many(conn, "SELECT id FROM mfg_outbox WHERE kind='message.deliver'")
    # card.released goes to QA and LINE; both name the same group, so it is sent once.
    assert [r["chat_id"] for r in rows] == ["oc_same"] and len(deliveries) == 1
