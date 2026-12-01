from uuid import uuid4

from sqlalchemy import text


def test_factory_snapshot_window_and_legacy_stations(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    for station, cadence, timeout in [("line-a", {"sharing_interval_seconds": 300}, 660), ("line-b", {}, 45)]:
        payload = {"station_name": station, "robots": [], **cadence}
        receipt = client.put("/api/v1/whole-machine/presence/" + str(uuid4()), json=payload)
        assert receipt.json()["data"]["offline_after_seconds"] == timeout
    with app.state.engine.begin() as db:
        db.execute(text("UPDATE mfg_stations SET last_seen_at=now()-interval '5 minutes 20 seconds'"))
    stations = client.get("/api/v1/factory/stations").json()["data"]["items"]
    assert {s["source_id"]: s["online"] for s in stations} == {"line-a": True, "line-b": False}
    assert client.get("/api/v1/dashboard").json()["data"]["online_stations"] == 1
    with app.state.engine.begin() as db:
        db.execute(text("UPDATE mfg_stations SET last_seen_at=now()-interval '11 minutes 1 second'"))
    assert client.get("/api/v1/dashboard").json()["data"]["online_stations"] == 0
