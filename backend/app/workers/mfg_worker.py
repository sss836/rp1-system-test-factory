import logging
import signal
from datetime import UTC, datetime
from functools import lru_cache
from threading import Event

from app.config import settings
from app.core.errors import AppError
from app.core.logging import configure
from app.core.schema_version import require_current
from app.services import alerts, approvals, robot_ledger
from app.services.business_db import enqueue, one, query
from app.services.feishu import messages
from app.services.feishu.approval import ApprovalService
from app.services.production import recompute
from sqlalchemy import create_engine

MAX_ATTEMPTS = 10
log = logging.getLogger("mfg.worker")

KINDS = [
    "message.deliver",
    "message.alert",
    "unit.recompute",
    "ledger.report.render",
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
    elif kind == "ledger.report.render":
        robot_ledger.render_report(conn, p["report_id"])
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
            service.fetch_definition(p["kind"], conn)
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


def backoff(attempts):
    return min(1800, 2**attempts)


def mark_task_error(conn, task, error, failed):
    query(
        conn,
        """UPDATE mfg_approval_tasks SET last_error=:err,state=CASE WHEN :failed AND state='PENDING_CREATE'
        THEN 'FAILED' ELSE state END,updated_at=now() WHERE id=:id""",
        err=error,
        failed=failed,
        id=task,
    )


def report_error(conn, event, error, failed):
    if event["kind"] == "ledger.report.render" and failed:
        query(
            conn,
            """UPDATE mfg_ledger_reports SET state='FAILED',error=:error
             WHERE id=:id AND state='PENDING'""",
            id=event["payload"]["report_id"],
            error=error,
        )


def record_crash(engine, event, exc):
    """Record a failure in a new transaction after the handler's work was rolled back.

    Only the AppError code or the exception type name is stored: messages and stack
    traces can carry SQL parameters or payload data.
    """
    error = exc.code if isinstance(exc, AppError) else type(exc).__name__
    attempts = event["attempts"] + 1
    failed = attempts >= MAX_ATTEMPTS
    payload = event["payload"] if isinstance(event["payload"], dict) else {}
    task = payload.get("task_id")
    with engine.begin() as conn:
        # The row lock ended with the rolled-back transaction; skip if another worker already moved on.
        updated = query(
            conn,
            """UPDATE mfg_outbox SET attempts=:n,last_error=:err,next_at=now()+make_interval(secs=>:delay),
            failed_at=CASE WHEN :failed THEN now() END
            WHERE id=:id AND attempts=:prev AND done_at IS NULL AND failed_at IS NULL""",
            id=event["id"],
            prev=event["attempts"],
            n=attempts,
            err=error,
            delay=backoff(attempts),
            failed=failed,
        ).rowcount
        if not updated:
            return
        report_error(conn, event, error, failed)
        if task:
            mark_task_error(conn, task, error, failed)
        # A failed alert.* event does not raise another alert, so alerts cannot chain; the log line remains.
        if failed and not event["kind"].startswith("alert."):
            details = {
                "event": event["kind"],
                "sn": payload.get("sn"),
                "task_id": task,
                "error": error,
            }
            enqueue(
                conn,
                "alert.worker_task_failed",
                f"error:{event['id']}:{error}",
                {key: value for key, value in details.items() if value},
            )
    log.warning(
        "worker.task_crashed id=%s kind=%s error=%s attempts=%s failed=%s",
        event["id"],
        event["kind"],
        error,
        attempts,
        failed,
    )


def active_kinds():
    """Outbox kinds this worker claims. With MFG_APPROVAL_CHANNEL=off, approval.* events stay
    queued untouched, so enabling a channel later still sends the archives that waited."""
    if settings().native_approvals:
        return KINDS
    return [kind for kind in KINDS if not kind.startswith("approval.")]


def run_one(engine, service=None):
    e = None
    try:
        with engine.begin() as conn:
            e = one(
                conn,
                """SELECT * FROM mfg_outbox WHERE (kind=ANY(:kinds) OR kind LIKE 'card.%' OR kind LIKE 'alert.%') AND done_at IS NULL AND failed_at IS NULL AND next_at<=now()
                ORDER BY (kind='unit.recompute') DESC,id FOR UPDATE SKIP LOCKED LIMIT 1""",
                kinds=active_kinds(),
            )
            if not e:
                return False
            process_outbox(conn, service, e)
            return True
    except Exception as exc:
        if e is None:
            raise
        record_crash(engine, e, exc)
        return True


def process_outbox(conn, service, e):
    """Run one claimed outbox event; AppError is recorded in the same transaction as before."""
    try:
        handle(conn, service or approval_service(), e)
    except AppError as exc:
        attempts = e["attempts"] + (exc.code != "rate_window_full")
        failed = attempts >= MAX_ATTEMPTS
        delay = 60 if exc.code == "rate_window_full" else backoff(attempts)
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
        report_error(conn, e, exc.code, failed)
        task = e["payload"].get("task_id")
        if task:
            mark_task_error(conn, task, exc.code, failed)
        if failed or exc.code in {
            "approval_definition_mismatch",
            "approval_definition_unconfigured",
            "approval_initiator_missing",
            # Configuration errors: no retry fixes these until the secret or URL is corrected.
            "approver_lookup_rejected",
            "approver_lookup_unconfigured",
        }:
            enqueue(
                conn,
                "alert." + exc.code,
                f"error:{e['id']}:{exc.code}",
                {"event": e["kind"], "task_id": task},
            )
        return
    query(
        conn,
        "UPDATE mfg_outbox SET done_at=now(),last_error=NULL WHERE id=:id AND failed_at IS NULL",
        id=e["id"],
    )


def inbox_backoff(attempts):
    return min(1800, 2 ** min(11, attempts))


def inbox_one(engine, service):
    e = None
    try:
        with engine.begin() as conn:
            e = one(
                conn,
                """SELECT * FROM mfg_feishu_inbox WHERE processed_at IS NULL AND next_at<=now() ORDER BY received_at
                FOR UPDATE SKIP LOCKED LIMIT 1""",
            )
            if not e:
                return False
            process_inbox(conn, service, e)
            return True
    except Exception as exc:
        if e is None:
            raise
        # Same rule as the outbox: roll back the handler, then record only the type name.
        error = type(exc).__name__
        with engine.begin() as conn:
            query(
                conn,
                """UPDATE mfg_feishu_inbox SET attempts=attempts+1,next_at=now()+make_interval(secs=>:d),error=:err
                WHERE event_id=:id AND attempts=:prev AND processed_at IS NULL""",
                id=e["event_id"],
                prev=e["attempts"],
                d=inbox_backoff(e["attempts"] + 1),
                err=error,
            )
        log.warning("worker.inbox_crashed event=%s error=%s", e["event_id"], error)
        return True


def process_inbox(conn, service, e):
    try:
        approvals.apply(conn, service, e["payload"]["instance_code"])
    except AppError as exc:
        query(
            conn,
            """UPDATE mfg_feishu_inbox SET attempts=attempts+1,next_at=now()+make_interval(secs=>:d),error=:err
            WHERE event_id=:id""",
            id=e["event_id"],
            d=inbox_backoff(e["attempts"] + 1),
            err=exc.code,
        )
        return
    query(
        conn,
        "UPDATE mfg_feishu_inbox SET processed_at=now(),error=NULL WHERE event_id=:id",
        id=e["event_id"],
    )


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
    # Never migrate on start; refuse to run against another schema revision.
    require_current(engine, log)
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
        for kind in ("review", "release") if settings().native_approvals else ():
            enqueue(
                conn,
                "approval.definition",
                "definition:" + kind + ":" + str(__import__("uuid").uuid4()),
                {"kind": kind},
            )
    try:
        while not stopped.is_set():
            if not tick(engine, service):
                stopped.wait(1)
    finally:
        engine.dispose()


def tick(engine, service):
    """Run one loop pass. Each phase fails on its own so a broken scan cannot block the queues."""
    try:
        with engine.begin() as conn:
            if settings().native_approvals:
                schedule(conn)
            alerts.detect(conn)
    except Exception:
        log.exception("worker.schedule_failure")
    busy = False
    for step in (run_one, inbox_one):
        try:
            busy = step(engine, service) or busy
        except Exception:
            log.exception("worker.tick_failure")
    return busy


if __name__ == "__main__":
    main()
