from uuid import uuid4

import pytest
from sqlalchemy import text


def report(client, station, installation=None, **cadence):
    payload = {"station_name": station, "robots": [], **cadence}
    return client.put(
        "/api/v1/whole-machine/presence/" + (installation or str(uuid4())), json=payload
    )


def online(client):
    stations = client.get("/api/v1/factory/stations").json()["data"]["items"]
    return {s["source_id"]: s["online"] for s in stations}


def age(app, seconds):
    with app.state.engine.begin() as db:
        db.execute(
            text("UPDATE mfg_stations SET last_seen_at=now()-:age * interval '1 second'"),
            {"age": seconds},
        )


@pytest.mark.parametrize("interval", [60, 300, 600])
def test_factory_snapshot_window_and_legacy_stations(business_app, interval):
    client, app, login = business_app
    login("MFG_OPERATOR")
    timeout = 2 * interval + 60
    receipt = report(client, "line-a", sharing_interval_seconds=interval)
    assert receipt.json()["data"]["offline_after_seconds"] == timeout
    assert report(client, "line-b").json()["data"]["offline_after_seconds"] == 45
    with app.state.engine.connect() as db:
        stored = db.execute(
            text("SELECT expected_interval_seconds FROM mfg_stations WHERE source_id='line-a'")
        ).scalar_one()
    assert stored == interval
    age(app, timeout - 5)
    assert online(client) == {"line-a": True, "line-b": False}
    assert client.get("/api/v1/dashboard").json()["data"]["online_stations"] == 1
    age(app, timeout + 1)
    assert client.get("/api/v1/dashboard").json()["data"]["online_stations"] == 0


def test_a_report_without_period_returns_to_the_legacy_window(business_app):
    client, app, login = business_app
    login("MFG_OPERATOR")
    installation = str(uuid4())
    assert report(client, "line-c", installation, sharing_interval_seconds=600).status_code == 200
    assert report(client, "line-c", installation).status_code == 200
    age(app, 50)
    assert online(client) == {"line-c": False}


@pytest.mark.parametrize("interval", [29, 601, 0, -1, 300.5, "300", True])
def test_out_of_range_periods_are_rejected(business_app, interval):
    client, app, login = business_app
    login("MFG_OPERATOR")
    assert report(client, "line-d", sharing_interval_seconds=interval).status_code == 422
