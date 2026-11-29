import logging
import signal
from datetime import UTC, datetime
from functools import lru_cache
from threading import Event

from app.config import settings
from app.core.errors import AppError
from app.core.logging import configure
from app.services import alerts, approvals
from app.services.business_db import enqueue, one, query
from app.services.feishu import messages
from app.services.feishu.approval import ApprovalService
from app.services.production import recompute
from sqlalchemy import create_engine

KINDS = [
    "message.deliver",
    "message.alert",
    "unit.recompute",
    "approval.review.create",
    "approval.supersede",
    "approval.instance.create",
    "approval.poll",
    "approval.definition",
]


@lru_cache
def approval_service():
    return ApprovalService()


def handle(conn, service, event):
    kind = event["kind"]
    p = event["payload"]
    if kind.startswith("card."):
        messages.prepare(conn, event, kind, p)
    elif kind.startswith("alert."):
        target = (
            p.get("sn") or p.get("target") or p.get("archive_id") or p.get("task_id") or "量产服务"
        )
        now = datetime.now(UTC)
        alerts.record(conn, kind, target, p.get("reason") or p.get("event") or kind, now)
        alerts.flush(conn, now)
    elif kind == "message.alert":
        messages.prepare(conn, event, "alert." + str(p["type"]).removeprefix("alert."), p)
    elif kind == "message.deliver":
        messages.send(conn, service, event)
    elif kind == "unit.recompute":
        recompute(conn, p["sn"])
        approvals.after_recompute(conn, p["sn"])
    elif kind == "approval.supersede":
        approvals.supersede(conn, service, p["archive_id"])
    elif kind == "approval.review.create":
        approvals.queue_review(conn, service, event)
    elif kind == "approval.instance.create":
        approvals.issue(conn, service, p["task_id"])
    elif kind == "approval.poll":
        approvals.take_slot(conn, "approval_poll", 60)
        approvals.apply(conn, service, p["instance"])
    elif kind == "approval.definition":
        label = "definition." + p["kind"]
        try:
            service.fetch_definition(p["kind"])
        except AppError as exc:
            definition_status(conn, label, exc.code)
            raise
        definition_status(conn, label, "ok")


def definition_status(conn, label, value):
    query(
        conn,
        """INSERT INTO mfg_integration_state(name,detail) VALUES(:name,:value) ON CONFLICT(name)
        DO UPDATE SET at=now(),detail=excluded.detail""",
        name=label,
        value=value,
    )


def run_one(engine, service=None):
    with engine.begin() as conn:
        e = one(
            conn,
            """SELECT * FROM mfg_outbox WHERE (kind=ANY(:kinds) OR kind LIKE 'card.%' OR kind LIKE 'alert.%') AND done_at IS NULL AND failed_at IS NULL AND next_at<=now()
            ORDER BY (kind='unit.recompute') DESC,id FOR UPDATE SKIP LOCKED LIMIT 1""",
            kinds=KINDS,
        )
        if not e:
            return False
        try:
            handle(conn, service or approval_service(), e)
        except AppError as exc:
            attempts = e["attempts"] + (exc.code != "rate_window_full")
            failed = attempts >= 10
            delay = 60 if exc.code == "rate_window_full" else min(1800, 2**attempts)
            query(
                conn,
                """UPDATE mfg_outbox SET attempts=:n,last_error=:err,next_at=now()+make_interval(secs=>:delay),
                failed_at=CASE WHEN :failed THEN now() END WHERE id=:id""",
                id=e["id"],
                n=attempts,
                err=exc.code,
                delay=delay,
                failed=failed,
            )
            task = e["payload"].get("task_id")
            if task:
                query(
                    conn,
                    """UPDATE mfg_approval_tasks SET last_error=:err,state=CASE WHEN :failed AND state='PENDING_CREATE'
                    THEN 'FAILED' ELSE state END,updated_at=now() WHERE id=:id""",
                    err=exc.code,
                    failed=failed,
                    id=task,
                )
            if failed or exc.code in {
                "approval_definition_mismatch",
                "approval_definition_unconfigured",
                "approval_initiator_missing",
            }:
                enqueue(
                    conn,
                    "alert." + exc.code,
                    f"error:{e['id']}:{exc.code}",
                    {"event": e["kind"], "task_id": task},
                )
            return True
        query(
            conn,
            "UPDATE mfg_outbox SET done_at=now(),last_error=NULL WHERE id=:id AND failed_at IS NULL",
            id=e["id"],
        )
        return True


def inbox_one(engine, service):
    with engine.begin() as conn:
        e = one(
            conn,
            """SELECT * FROM mfg_feishu_inbox WHERE processed_at IS NULL AND next_at<=now() ORDER BY received_at
            FOR UPDATE SKIP LOCKED LIMIT 1""",
        )
        if not e:
            return False
        try:
            approvals.apply(conn, service, e["payload"]["instance_code"])
        except AppError as exc:
            query(
                conn,
                """UPDATE mfg_feishu_inbox SET attempts=attempts+1,next_at=now()+make_interval(secs=>:d),error=:err
                WHERE event_id=:id""",
                id=e["event_id"],
                d=min(1800, 2 ** min(11, e["attempts"] + 1)),
                err=exc.code,
            )
            return True
        query(
            conn,
            "UPDATE mfg_feishu_inbox SET processed_at=now(),error=NULL WHERE event_id=:id",
            id=e["event_id"],
        )
        return True


def schedule(conn):
    # This gate is shared by all workers.
    tick = one(
        conn,
        """INSERT INTO mfg_integration_state(name) VALUES('poll') ON CONFLICT(name) DO UPDATE SET at=now()
        WHERE mfg_integration_state.at<now()-interval '2 minutes' RETURNING at""",
    )
    if not tick:
        return
    query(
        conn,
        """INSERT INTO mfg_outbox(kind,dedupe_key,payload)
        SELECT 'approval.poll','poll:'||id||':'||CAST(floor(extract(epoch FROM now())/120) AS text),jsonb_build_object('instance',instance_code)
        FROM mfg_approval_tasks WHERE state='PENDING' AND updated_at<now()-interval '5 minutes' ORDER BY last_polled_at NULLS FIRST,id LIMIT 120
        ON CONFLICT(dedupe_key) DO NOTHING""",
    )
    query(
        conn,
        "UPDATE mfg_approval_tasks SET last_polled_at=now() WHERE instance_code IN (SELECT payload->>'instance' FROM mfg_outbox WHERE kind='approval.poll' AND done_at IS NULL)",
    )


def main():
    stopped = Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stopped.set())
    engine = create_engine(settings().database_url.get_secret_value(), pool_pre_ping=True)
    configure(settings())
    service = approval_service()
    with engine.begin() as conn:
        # Repair cached states created before model and provenance scoped aggregation.
        query(
            conn,
            """INSERT INTO mfg_outbox(kind,dedupe_key,payload)
            SELECT 'unit.recompute','eligibility-v2:'||:environment||':'||a.serial_number,
            jsonb_build_object('sn',a.serial_number)
            FROM mfg_result_archives a LEFT JOIN mfg_plan_sns p ON p.sn=a.serial_number
            GROUP BY a.serial_number HAVING bool_or(a.source_kind='simulated') OR count(DISTINCT a.model)>1
            OR bool_or(p.model<>a.model) ON CONFLICT(dedupe_key) DO NOTHING""",
            environment=settings().env,
        )
        for kind in ("review", "release"):
            enqueue(
                conn,
                "approval.definition",
                "definition:" + kind + ":" + str(__import__("uuid").uuid4()),
                {"kind": kind},
            )
    try:
        while not stopped.is_set():
            try:
                with engine.begin() as conn:
                    schedule(conn)
                    alerts.detect(conn)
                handled = run_one(engine, service)
                received = inbox_one(engine, service)
                if handled or received:
                    continue
            except Exception:
                logging.getLogger("mfg.worker").exception("worker.tick_failure")
            stopped.wait(1)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
