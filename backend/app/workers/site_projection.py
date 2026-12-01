"""Consume only local unit projections while Feishu is unconfigured at this site."""
import logging
import signal
from threading import Event

from app.config import settings
from app.core.logging import configure
from app.services.business_db import one, query
from app.workers.mfg_worker import handle, record_crash
from sqlalchemy import create_engine


def project_one(engine):
    event = None
    try:
        with engine.begin() as conn:
            event = one(conn, """SELECT * FROM mfg_outbox WHERE kind='unit.recompute' AND done_at IS NULL
                AND failed_at IS NULL AND next_at<=now() ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1""")
            if event is None:
                return False
            handle(conn, None, event)
            query(conn, "UPDATE mfg_outbox SET done_at=now() WHERE id=:id", id=event["id"])
            return True
    except Exception as exc:
        if event is None:
            raise
        # Back off the failing projection so later units are still projected.
        record_crash(engine, event, exc)
        return True


def main():
    cfg = settings()
    configure(cfg)
    engine = create_engine(cfg.database_url.get_secret_value(), pool_pre_ping=True, hide_parameters=True)
    stopped = Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopped.set())
    try:
        while not stopped.is_set():
            try:
                if project_one(engine):
                    continue
            except Exception:
                logging.getLogger("mfg.projection").exception("projection.failed")
            stopped.wait(2)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
