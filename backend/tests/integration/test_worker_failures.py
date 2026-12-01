import pytest
from app.services import alerts, approvals
from app.services.business_db import enqueue, one, query
from app.workers import mfg_worker, site_projection
from app.workers.mfg_worker import MAX_ATTEMPTS, inbox_one, record_crash, run_one, tick


@pytest.fixture
def crashing_recompute(monkeypatch):
    calls = []

    def recompute(conn, sn):
        calls.append(sn)
        if sn == "BAD":
            # Partial work must be rolled back together with the failed handler.
            query(conn, "INSERT INTO mfg_integration_state(name,detail) VALUES('t1-partial','x')")
            raise RuntimeError("boom token=secret-payload")

    monkeypatch.setattr(mfg_worker, "recompute", recompute)
    return calls


def put(engine, sn):
    with engine.begin() as conn:
        enqueue(conn, "unit.recompute", "t1:" + sn, {"sn": sn})
        return one(conn, "SELECT id FROM mfg_outbox WHERE dedupe_key=:k", k="t1:" + sn)["id"]


def state(engine, event_id):
    with engine.connect() as conn:
        return one(
            conn,
            """SELECT attempts,last_error,done_at,failed_at,
            extract(epoch FROM next_at-now()) AS wait FROM mfg_outbox WHERE id=:id""",
            id=event_id,
        )


def make_due(engine, event_id):
    with engine.begin() as conn:
        query(conn, "UPDATE mfg_outbox SET next_at=now() WHERE id=:id", id=event_id)


def test_crashing_event_backs_off_without_blocking_later_events(business_app, crashing_recompute):
    _, app, _ = business_app
    engine = app.state.engine
    bad, good = put(engine, "BAD"), put(engine, "GOOD")

    assert run_one(engine)
    first = state(engine, bad)
    assert (first["attempts"], first["last_error"], first["failed_at"]) == (1, "RuntimeError", None)
    assert 0 < first["wait"] <= 2
    with engine.connect() as conn:
        assert one(conn, "SELECT 1 AS x FROM mfg_integration_state WHERE name='t1-partial'") is None

    # The failing event waits for its backoff, so the next one is handled.
    assert run_one(engine)
    assert state(engine, good)["done_at"] is not None

    for n in range(2, MAX_ATTEMPTS + 1):
        make_due(engine, bad)
        assert run_one(engine)
        row = state(engine, bad)
        delay = min(1800, 2**n)
        assert row["attempts"] == n and row["last_error"] == "RuntimeError"
        assert delay - 5 < row["wait"] <= delay
        assert (row["failed_at"] is not None) == (n == MAX_ATTEMPTS)

    with engine.connect() as conn:
        alert = one(conn, "SELECT * FROM mfg_outbox WHERE kind='alert.worker_task_failed'")
    assert alert["dedupe_key"] == f"error:{bad}:RuntimeError"
    assert alert["payload"] == {"event": "unit.recompute", "sn": "BAD", "error": "RuntimeError"}

    # A failed event is never claimed again; the queue drains to the alert follow-ups.
    make_due(engine, bad)
    for _ in range(10):
        if not run_one(engine):
            break
    else:
        pytest.fail("工作队列未清空")
    row = state(engine, bad)
    assert row["attempts"] == MAX_ATTEMPTS and row["done_at"] is None
    assert crashing_recompute.count("BAD") == MAX_ATTEMPTS
    assert "secret" not in row["last_error"]
    with engine.connect() as conn:
        group = one(conn, "SELECT * FROM mfg_alert_groups WHERE kind='alert.worker_task_failed'")
    assert group["target"] == "BAD"


def test_stale_crash_record_does_not_double_count(business_app, crashing_recompute):
    _, app, _ = business_app
    engine = app.state.engine
    bad = put(engine, "BAD")
    with engine.connect() as conn:
        stale = one(conn, "SELECT * FROM mfg_outbox WHERE id=:id", id=bad)
    assert run_one(engine)
    record_crash(engine, stale, RuntimeError())
    assert state(engine, bad)["attempts"] == 1


def test_projection_crash_backs_off_without_blocking(business_app, crashing_recompute):
    _, app, _ = business_app
    engine = app.state.engine
    bad, good = put(engine, "BAD"), put(engine, "GOOD")
    assert site_projection.project_one(engine)
    assert state(engine, bad)["attempts"] == 1
    assert site_projection.project_one(engine)
    assert state(engine, good)["done_at"] is not None
    assert not site_projection.project_one(engine)


def test_inbox_crash_backs_off_without_blocking(business_app, monkeypatch):
    _, app, _ = business_app
    engine = app.state.engine
    applied = []
    monkeypatch.setattr(approvals, "apply", lambda conn, service, code: applied.append(code))
    with engine.begin() as conn:
        query(
            conn,
            """INSERT INTO mfg_feishu_inbox(event_id,event_type,received_at,payload) VALUES
            ('bad','approval_instance',now()-interval '1 minute','{}'),
            ('good','approval_instance',now(),'{"instance_code":"I-1"}')""",
        )
    assert inbox_one(engine, None)
    with engine.connect() as conn:
        bad = one(conn, "SELECT * FROM mfg_feishu_inbox WHERE event_id='bad'")
    assert (bad["attempts"], bad["error"], bad["processed_at"]) == (1, "KeyError", None)
    assert inbox_one(engine, None)
    assert applied == ["I-1"]
    assert not inbox_one(engine, None)


def test_failing_scan_does_not_block_queue(business_app, monkeypatch, crashing_recompute):
    _, app, _ = business_app
    engine = app.state.engine

    def broken(conn, now=None, **kwargs):
        raise RuntimeError("scan failed")

    monkeypatch.setattr(alerts, "detect", broken)
    good = put(engine, "GOOD")
    assert tick(engine, None)
    assert state(engine, good)["done_at"] is not None
