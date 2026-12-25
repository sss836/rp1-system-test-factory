"""Cross-version transport and authorization, using only the test database."""

from app.services import ledger_backup as b
from app.services.business_db import json_value, query
from app.services.ledger_core import canonical, sha256_hex

SN = "RP1-0001"
URL = f"/api/v1/factory/robot-ledgers/{SN}"


def test_inventory_token_omits_only_matching_events(business_app):
    http, app, login = business_app
    login("MFG_OPERATOR")
    first = http.get(URL, params={"summaries": "false"}).json()["data"]
    assert first["inventory_digest"] == sha256_hex(canonical(first["events"]))
    assert first["block_batch_contract"] == 1
    params = {"summaries": "false", "inventory_digest": first["inventory_digest"]}
    again = http.get(URL, params=params).json()["data"]
    assert again.pop("inventory_unchanged") and "events" not in again
    for k in ("identity", "cycle", "basis_digest", "rows", "inspections", "submissions"):
        assert first[k] == again[k]
    params["inventory_digest"] = "f" * 64
    assert "events" in http.get(URL, params=params).json()["data"]
    assert "events" in http.get(URL).json()["data"]


def test_only_cycle_manifest_blocks_can_be_batched(business_app):
    from app.services import robot_ledger as ledger

    http, app, login = business_app
    user = login("MFG_OPERATOR")
    cid = SN + "#1"
    raw = [b"1" * b.BLOCK, b"tail", b"another file", b"unpublished"]
    keys = [b.digest(data) for data in raw]

    def file(data, parts):
        return {"sha256": b.digest(data), "parts": parts}

    f, g = file(raw[0] + raw[1], keys[:2]), file(raw[2], [keys[2]])
    with app.state.engine.begin() as conn:
        ledger.create_cycle(conn, SN, 1, "test", {"id": user}, "24轴")
        for key, data in zip(keys, raw):
            b.store_block(conn, cid, key, data, {"id": user})
        query(
            conn,
            """INSERT INTO mfg_ledger_backups(cycle_id,fingerprint,manifest,station,actor)
          VALUES(:c,:f,CAST(:m AS jsonb),'test',:a)""",
            c=cid,
            f="a" * 64,
            m=json_value({"files": [f, g]}),
            a=user,
        )
    url = URL + "/cycles/1/backup/batch"
    a, c = f["sha256"] + ":0", g["sha256"] + ":0"
    parts = [c, a, f["sha256"] + ":1"]
    result = http.get(url, params={"part": parts})
    assert result.status_code == 200, result.text[:200]
    assert result.content == raw[2] + raw[0] + raw[1]
    assert result.headers["content-type"] == "application/octet-stream"
    assert "no-store" in result.headers["cache-control"]
    assert http.get(url.replace("/1/", "/2/"), params={"part": a}).status_code == 404
    for group, status in [
        ([a, a], 422),
        ([a] * 9, 422),
        (["abc"], 422),
        ([a[:-1] + "7"], 404),
        ([keys[-1] + ":0"], 404),
        ([a[:-1] + "-1"], 422),
    ]:
        assert http.get(url, params={"part": group}).status_code == status
    login("MFG_VIEWER")
    assert http.get(url, params={"part": parts}).status_code == 403


def test_delta_verifies_complete_prefix_and_refreshes_selection(business_app, monkeypatch):
    from app.services import robot_ledger

    http, app, login = business_app
    login("MFG_OPERATOR")
    events = [{"event_id": "one"}, {"event_id": "two"}]

    def read(*args, **kwargs):
        return {"events": events.copy(), "selection_digest": str(len(events))}

    monkeypatch.setattr(robot_ledger, "read", read)
    prefix = http.get(URL, params={"summaries": "false"}).json()["data"]
    args = dict(summaries="false", inventory_count=2, inventory_digest=prefix["inventory_digest"])
    events.append({"event_id": "three"})
    more = http.get(URL, params=args).json()["data"]
    assert more["inventory_prefix"] == 2 and more["events"] == events[2:]
    assert more["selection_digest"] == "3"
    events.insert(0, {"event_id": "late"})
    reloaded = http.get(URL, params=args).json()["data"]
    assert reloaded["events"] == events and "inventory_prefix" not in reloaded
