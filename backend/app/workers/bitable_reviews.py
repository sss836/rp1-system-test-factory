"""Site-only Feishu Base projection and verified review events, alongside the native-off worker."""

import logging
import signal
import sys
from datetime import timedelta
from threading import Event, Thread
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

from app.config import settings
from app.core.errors import AppError
from app.core.schema_version import require_current
from app.services import results
from app.services.business_db import lock, one, query
from app.services.feishu import bitable_decisions as decisions
from app.services.feishu.bitable_ledgers import sync_record
from app.services.feishu.bitable_reviews import ReviewDesk, publish_archive, review_fields
from app.services.feishu.client import FeishuError
from sqlalchemy import create_engine

LOG = logging.getLogger("mfg.bitable")


def problem(exc):
    if isinstance(exc, FeishuError):
        return f"feishu_{exc.response_status}_{exc.feishu_code}"
    return exc.code if isinstance(exc, AppError) else type(exc).__name__


class PublicationDesk(ReviewDesk):
    item_type = "整机放行"


def publish_inspection(conn, desk, archive_id):
    """Publish a versioned inspection request, retaining only delivery receipts locally."""
    archive = results.archive(conn, archive_id)
    lock(conn, "sn:" + archive["serial_number"])
    receipt = "bitable.inspection." + str(archive_id)
    if one(conn, "SELECT name FROM mfg_integration_state WHERE name=:k", k=receipt):
        return
    # Records already delivered by the former two-way worker keep their original Base row.
    prior = one(
        conn,
        """SELECT instance_code FROM mfg_approval_tasks WHERE archive_id=:a
        AND approval_code=:c AND instance_code IS NOT NULL LIMIT 1""",
        a=archive_id,
        c=desk.definition,
    )
    if prior:
        record = prior["instance_code"]
    else:
        if (
            archive["source_kind"] != "real"
            or results.latest_snapshot(conn, archive_id)["id"] != archive["id"]
        ):
            return
        task = uuid5(
            NAMESPACE_URL, "mfg-bitable-review:" + str(archive_id) + ":" + str(archive["revision"])
        )
        record = desk.publish(conn, archive, task)
    health(conn, receipt, record)


def work_one(engine, desk, *, facts_only=False):
    event = None
    try:
        with engine.begin() as conn:
            event = one(
                conn,
                """SELECT * FROM mfg_outbox WHERE kind IN
                      ('approval.review.create','bitable.review.edit','bitable.review.feedback')
                      AND (NOT :facts OR kind='approval.review.create')
                      AND done_at IS NULL AND failed_at IS NULL AND next_at<=now()
                      ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1""",
                facts=facts_only,
            )
            if not event:
                return False
            payload = event["payload"]
            if event["kind"] == "approval.review.create":
                from app.services.inspection import ready

                if not ready(conn, payload["archive_id"]):
                    query(
                        conn,
                        "UPDATE mfg_outbox SET next_at=now()+interval '30 seconds' WHERE id=:id",
                        id=event["id"],
                    )
                    return True
            if facts_only:
                publish_inspection(conn, desk, payload["archive_id"])
            elif event["kind"] == "approval.review.create":
                publish_archive(conn, desk, payload["archive_id"])
            elif event["kind"] == "bitable.review.edit":
                decisions.decide(conn, desk, payload)
            else:
                decisions.feedback(conn, desk, payload)
            query(
                conn,
                "UPDATE mfg_outbox SET done_at=now(),last_error=NULL WHERE id=:id",
                id=event["id"],
            )
        return True
    except Exception as exc:
        if event is None:
            raise
        LOG.error("desk.queue_failed id=%s error=%s", event["id"], problem(exc))
        with engine.begin() as conn:
            query(
                conn,
                """UPDATE mfg_outbox SET attempts=attempts+1,last_error=:err,
                  next_at=now()+make_interval(secs=>:delay) WHERE id=:id AND done_at IS NULL AND attempts=:prev""",
                id=event["id"],
                err=problem(exc),
                prev=event["attempts"],
                delay=min(300, 2 ** min(9, event["attempts"] + 1)),
            )
        return True


def reconcile_review(conn, desk, record_id):
    task = decisions.locked_task(conn, desk, record_id)
    if not task:
        return
    query(conn, "UPDATE mfg_approval_tasks SET last_polled_at=now() WHERE id=:id", id=task["id"])
    if task["state"] != "PENDING":
        decisions.feedback(conn, desk, {"record": record_id})
        return
    archive = results.archive(conn, task["archive_id"])
    if archive["revision"] != task["archive_revision"] or archive["status"] != "PENDING":
        decisions.invalidate(conn, desk, task)
        return
    remote = desk.get(record_id)
    fields = remote["fields"]
    if fields.get("审核结论"):
        # An uncorroborated choice must not become a decision just because another person
        # subsequently edited the row. Do not edit away the reviewer's last-modifier identity.
        return
    expected = review_fields(conn, archive, results.effective_rows(conn, archive["id"]), task["id"])
    repairs = {
        k: v
        for k, v in expected.items()
        if k in ("事项号", "类型", "SN", "机型", "风险等级", "数据版本", "结论摘要", "不通过项")
        and fields.get(k) != v
    }
    # With no decision selected, the display must not claim the review was applied.
    for key, value in {
        "处理状态": "待处理",
        "处理说明": None,
        "生效审核人": None,
        "生效时间": None,
    }.items():
        if fields.get(key) != value:
            repairs[key] = value
    if repairs:
        desk.request("PUT", f"{desk.path}/records/{record_id}", json={"fields": repairs})


def reconcile(engine, desk, *, facts_only=False):
    with engine.connect() as conn:
        last = one(
            conn, "SELECT at,detail FROM mfg_integration_state WHERE name='bitable.projection'"
        )
        sweep = one(conn, "SELECT at FROM mfg_integration_state WHERE name='bitable.full_scan'")
        now = query(conn, "SELECT now()").scalar_one()
        full = not sweep or (now - sweep["at"]).total_seconds() >= 86400
        since = (
            None
            if full or not last or last["detail"] != "ok"
            else last["at"] - timedelta(minutes=3)
        )
        archives = query(
            conn,
            """SELECT a.id FROM mfg_result_archives a
                    LEFT JOIN mfg_units u ON u.sn=a.serial_number
                    WHERE a.source_kind='real' AND (CAST(:s AS timestamptz) IS NULL OR
                    a.submitted_at>=:s OR u.updated_at>=:s OR EXISTS (
                    SELECT FROM mfg_ledger_submissions s JOIN mfg_ledger_reports r ON r.submission_id=s.id
                    WHERE s.archive_id=a.id AND s.backup_fingerprint IS NOT NULL AND r.rendered_at>=:s)
                    OR EXISTS (SELECT FROM mfg_evidence e WHERE e.archive_id=a.id AND e.completed_at>=:s))
                    ORDER BY a.submitted_at""",
            s=since,
        ).scalars()
        units = query(
            conn,
            """SELECT u.sn FROM mfg_units u WHERE CAST(:s AS timestamptz) IS NULL OR u.updated_at>=:s
                OR EXISTS(SELECT FROM mfg_ledger_submissions s JOIN mfg_ledger_reports r ON r.submission_id=s.id
                       WHERE s.sn=u.sn AND s.backup_fingerprint IS NOT NULL AND r.rendered_at>=:s)""",
            s=since,
        ).scalars()
        work = [("archive", k) for k in archives] + [("unit", k) for k in units]
        if not facts_only:
            pending = query(
                conn,
                """SELECT instance_code FROM mfg_approval_tasks WHERE approval_code=:c
                            AND state='PENDING' ORDER BY last_polled_at NULLS FIRST LIMIT 12""",
                c=desk.definition,
            ).scalars()
            terminal = query(
                conn,
                """SELECT instance_code FROM mfg_approval_tasks WHERE approval_code=:c
                           AND state IN ('APPROVED','REJECTED','SUPERSEDED')
                           AND (last_polled_at IS NULL OR last_polled_at<now()-interval '1 hour')
                           ORDER BY last_polled_at NULLS FIRST LIMIT 8""",
                c=desk.definition,
            ).scalars()
            work.extend(("review", k) for k in pending)
            work.extend(("review", k) for k in terminal)
    errors = 0
    for kind, key in work:
        try:
            with engine.begin() as conn:
                if kind == "review":
                    reconcile_review(conn, desk, key)
                else:
                    sync_record(conn, desk, kind, key, facts_only=facts_only)
        except Exception as exc:
            errors += 1
            LOG.error("desk.reconcile_failed kind=%s error=%s", kind, problem(exc))
    with engine.begin() as conn:
        health(conn, "bitable.projection", "ok" if errors == 0 else f"errors:{errors}")
        query(
            conn,
            "UPDATE mfg_integration_state SET at=:start WHERE name='bitable.projection'",
            start=now,
        )
        if full and not errors:
            health(conn, "bitable.full_scan", "ok")


def health(conn, key, value):
    query(
        conn,
        """INSERT INTO mfg_integration_state(name,detail) VALUES(:k,:v)
          ON CONFLICT(name) DO UPDATE SET at=now(),detail=excluded.detail""",
        k=key,
        v=value,
    )


def listen(engine, desk):
    import lark_oapi as lark

    data = desk.request("GET", desk.path + "/fields", params={"page_size": 100})
    field = next(f for f in data["items"] if f["field_name"] == "审核结论" and f["type"] == 3)
    options = {opt["id"]: opt["name"] for opt in field["property"]["options"]}

    def edited(message):
        with engine.begin() as conn:
            decisions.capture(conn, desk, message.header, message.event, field["field_id"], options)

    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_drive_file_bitable_record_changed_v1(edited)
        .build()
    )
    cfg = settings()
    client = lark.ws.Client(
        cfg.feishu_app_id,
        cfg.feishu_app_secret.get_secret_value(),
        event_handler=handler,
        log_level=lark.LogLevel.ERROR,
    )
    stop = Event()

    def heartbeat():
        while not stop.wait(20):
            if client._conn is not None:
                with engine.begin() as conn:
                    health(conn, "bitable.socket", "connected")

    Thread(target=heartbeat, daemon=True).start()
    try:
        client.start()
    finally:
        stop.set()


def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = settings()
    facts_only = sys.argv[1:2] == ["publish-only"]
    if config.native_approvals or (not facts_only and not config.approver_lookup_url):
        raise RuntimeError(
            "This site review worker requires native approvals off and the platform reviewer directory"
        )
    engine = create_engine(config.database_url.get_secret_value(), pool_pre_ping=True)
    require_current(engine, LOG)
    if "health" in sys.argv[1:]:
        keys = {"projection": "ok", "socket": "connected"}
        key = sys.argv[-1]
        with engine.connect() as conn:
            ok = query(
                conn,
                """SELECT detail=:detail AND at>now()-interval '5 minutes'
                        FROM mfg_integration_state WHERE name=:name""",
                name="bitable." + key,
                detail=keys[key],
            ).scalar()
        raise SystemExit(0 if ok else 1)
    desk = PublicationDesk() if facts_only else ReviewDesk()
    if sys.argv[1:] == ["listen"]:
        listen(engine, desk)
        return
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    project_at = subscribe_at = 0.0
    while not stop.is_set():
        try:
            if monotonic() >= project_at:
                project_at = monotonic() + 60
                reconcile(engine, desk, facts_only=facts_only)
            if not facts_only and monotonic() >= subscribe_at:
                subscribe_at = monotonic() + 600
                try:
                    desk.api.request(
                        "POST",
                        f"/open-apis/drive/v1/files/{desk.base}/subscribe",
                        params={"file_type": "bitable"},
                        retry_attempts=1,
                        headers={"Authorization": "Bearer " + desk.api.tenant_token()},
                    )
                    state = "subscribed"
                except Exception as exc:
                    state = problem(exc)
                    LOG.warning("desk.subscription %s", state)
                with engine.begin() as conn:
                    health(conn, "bitable.subscription", state)
            if not work_one(engine, desk, facts_only=facts_only):
                stop.wait(3)
        except Exception as exc:
            LOG.error("desk.cycle_failed %s", problem(exc))
            stop.wait(5)


if __name__ == "__main__":
    main()
