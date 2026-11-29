import logging
import signal
from threading import Event

from app.config import settings
from app.services.business_db import one, query
from app.services.production import recompute
from sqlalchemy import create_engine


def run_one(engine):
    with engine.begin() as conn:
        event = one(
            conn,
            """SELECT id,payload FROM mfg_outbox WHERE kind='unit.recompute' AND done_at IS NULL AND
            failed_at IS NULL AND next_at<=now() ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1""",
        )
        if not event:
            return False
        recompute(conn, event["payload"]["sn"])
        query(conn, "UPDATE mfg_outbox SET done_at=now() WHERE id=:id", id=event["id"])
        return True


def main():
    stopped = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.set())
    engine = create_engine(settings().database_url.get_secret_value(), pool_pre_ping=True)
    try:
        while not stopped.is_set():
            try:
                if run_one(engine):
                    continue
            except Exception:
                logging.getLogger("mfg.worker").exception("worker.tick_failure")
            stopped.wait(1)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()


def wait_for_shutdown():
    """Keep the scaffold connector's graceful shutdown until it is configured."""
    stopped = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.set())
    stopped.wait()
