from app.services.business_db import one, query


def test_retry_only_failed_local_recomputation(business_app):
    client, app, login = business_app
    with app.state.engine.begin() as db:
        tasks = {}
        for kind in ["unit.recompute", "message.deliver", "approval.instance.create", "unknown"]:
            tasks[kind] = one(
                db,
                """INSERT INTO mfg_outbox(kind,dedupe_key,payload,attempts,failed_at)
                VALUES(:kind,:kind,'{}',3,now()) RETURNING id""",
                kind=kind,
            )["id"]

    def retry(kind):
        return client.post(f"/api/v1/admin/outbox/{tasks[kind]}/retry")

    login("MFG_VIEWER")
    assert retry("unit.recompute").status_code == 403
    login("MFG_ADMIN")
    for kind in ["message.deliver", "approval.instance.create", "unknown"]:
        assert retry(kind).status_code == 409
    assert retry("unit.recompute").json()["data"]["state"] == "pending"
    assert retry("unit.recompute").status_code == 409
    with app.state.engine.connect() as db:
        assert (
            query(db, "SELECT count(*) FROM mfg_audit WHERE action='outbox.retry'").scalar_one()
            == 1
        )
