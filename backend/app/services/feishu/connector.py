import logging
import os
from threading import Event, Thread
from time import sleep

import httpx
from app.config import settings
from app.core.logging import configure
from app.core.schema_version import require_current
from app.services.business_db import json_value, query
from sqlalchemy import create_engine


def receive(engine, event_id, payload):
    instance = payload.get("instance_code")
    if not event_id or not isinstance(instance, str) or not 0 < len(instance) <= 256:
        return
    with engine.begin() as conn:
        query(
            conn,
            """INSERT INTO mfg_feishu_inbox(event_id,event_type,payload) VALUES(:id,'approval_instance',CAST(:payload AS jsonb))
            ON CONFLICT(event_id) DO NOTHING""",
            id=event_id,
            payload=json_value({"instance_code": instance}),
        )


def heartbeat(engine):
    with engine.begin() as conn:
        query(
            conn,
            "INSERT INTO mfg_integration_state(name) VALUES('connector') ON CONFLICT(name) DO UPDATE SET at=now()",
        )


class FakeEventSource:
    def __init__(self, client):
        self.client = client
        self.cursor = 0

    def tick(self, engine):
        res = self.client.get("/_fake/events", params={"cursor": self.cursor})
        res.raise_for_status()
        for e in res.json()["items"]:
            receive(engine, e["uuid"], e["event"])
        self.cursor = res.json()["next_cursor"]
        heartbeat(engine)

    def run(self, engine):
        while True:
            self.tick(engine)
            sleep(2)


class WsEventSource:
    def run(self, engine):
        import lark_oapi as lark

        cfg = settings()
        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p1_customized_event(
                "approval_instance", lambda event: receive(engine, event.uuid, event.event)
            )
            .build()
        )
        ws = lark.ws.Client(
            cfg.feishu_app_id,
            cfg.feishu_app_secret.get_secret_value(),
            event_handler=handler,
            log_level=lark.LogLevel.ERROR,
        )
        stopped = Event()

        def pulse():
            while not stopped.wait(30):
                if ws._conn is not None:
                    heartbeat(engine)

        thread = Thread(target=pulse, daemon=True)
        thread.start()
        try:
            ws.start()
        finally:
            stopped.set()


def main():
    cfg = settings()
    configure(cfg)
    engine = create_engine(cfg.database_url.get_secret_value(), pool_pre_ping=True)
    require_current(engine, logging.getLogger("mfg.connector"))
    fake = os.getenv("MFG_FEISHU_EVENT_SOURCE") == "fake" and cfg.env != "prod"
    try:
        while True:
            try:
                with engine.connect() as lease:
                    if query(lease, "SELECT pg_try_advisory_lock(7881294031)").scalar_one():
                        try:
                            if fake:
                                with httpx.Client(
                                    base_url=cfg.feishu_base_url, timeout=6
                                ) as client:
                                    FakeEventSource(client).run(engine)
                            else:
                                WsEventSource().run(engine)
                        finally:
                            query(lease, "SELECT pg_advisory_unlock(7881294031)")
            except Exception:
                logging.getLogger("mfg.connector").error("connector.disconnected")
            sleep(5)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
