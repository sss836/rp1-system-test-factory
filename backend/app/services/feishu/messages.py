import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import NAMESPACE_URL, uuid5

from app.config import settings
from app.core.logging import secrets
from app.services.business_db import enqueue, need, one, query
from app.services.feishu import ledger_pdf
from app.services.feishu.client import FeishuError

TEMPLATES = json.loads((Path(__file__).with_name("cards") / "templates.json").read_text())


def safe_text(value):
    if isinstance(value, list):
        value = "；".join(
            (
                " ".join(str(x.get(k, "")) for k in ("row_key", "test_name", "actual_result"))
                if isinstance(x, dict)
                else str(x)
            )
            for x in value[:5]
        )
    s = secrets.scrub(str(value if value is not None else "—"))
    s = re.sub(
        r"(?i)(?:file://|(?<!\w)/(?:home|var|tmp|etc|srv|mnt|root)/|[a-z]:\\)[^\s；，]*",
        "[路径已隐藏]",
        s,
    )
    return " ".join(s.split())[:350]


def render_card(kind, context):
    template = TEMPLATES["alert" if kind.startswith("alert.") else kind]
    elements = []
    for key, label in template["fields"].items():
        if context.get(key) is not None:
            elements.append(
                {
                    "tag": "div",
                    "text": {
                        "tag": "plain_text",
                        "content": label + "：" + safe_text(context[key]),
                    },
                }
            )
    # Cards that need the submitter (rejection) or the executor (retest reminder) to act
    # @mention that person in the group, so Feishu notifies them directly.
    mention = context.get("submitter_id")
    if (
        kind in ("card.review_rejected", "card.ledger_retest")
        and isinstance(mention, str)
        and mention != "all"
        and re.fullmatch("[A-Za-z0-9_-]{1,128}", mention)
    ):
        elements.append({"tag": "markdown", "content": f'<at id="{mention}"></at>'})
    actions = []
    for label, key in ((template["button"], "detail_url"), ("去审批", "approval_url")):
        link = context.get(key)
        if (
            isinstance(link, str)
            and len(link) <= 2000
            and urlsplit(link).scheme == "https"
            and urlsplit(link).hostname
            and not urlsplit(link).username
        ):
            actions.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": label},
                    "type": "default",
                    "url": link,
                }
            )
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "header": {
            "template": template["color"],
            "title": {
                "tag": "plain_text",
                "content": (
                    "【模拟数据 simulated】" if context.get("source_kind") == "simulated" else ""
                )
                + template["title"],
            },
        },
        "elements": elements,
    }


# Factory overview of the Reliability Platform web app (8443). It holds the workstation
# sharing table and is the closest page for integration alerts, which it has no page for.
PLATFORM_OVERVIEW = "/?view=outgoing&kind=whole&domain=FACTORY"


def page_url(page, ident=None):
    """Detail link for a page of the configured web front end.

    MFG_LINK_TARGET=platform (site deployment behind 8443) uses the platform's routes;
    the default keeps this repository's own front-end routes.
    """
    platform = os.getenv("MFG_LINK_TARGET", "mfg") == "platform"
    if page == "archive":
        path = "/archives/" + quote(str(ident), safe="")
    elif page == "unit":
        path = "/units/" + quote(str(ident), safe="")
    elif page == "ledger_report":
        # Browsers at the site carry no MFG header, so 8443 serves the PDF via its own proxy.
        sn, report = ident
        prefix = (
            "/api/v1/factory/outgoing/ledger/" if platform else "/api/v1/factory/robot-ledgers/"
        )
        path = prefix + quote(str(sn), safe="") + "/reports/" + quote(str(report), safe="") + ".pdf"
    elif page == "stations":
        path = PLATFORM_OVERVIEW if platform else "/stations"
    else:
        path = PLATFORM_OVERVIEW if platform else "/admin/integration"
    return os.getenv("MFG_DETAIL_LINK_TEMPLATE", "{public_base}{path}").format(
        public_base=settings().public_base_url.rstrip("/"), path=path
    )


def link_for(kind, p):
    if kind.startswith("alert."):
        return page_url("integration")
    if kind.startswith("card.station") or kind == "card.version_too_old":
        return page_url("stations")
    if kind == "card.released" or kind == "card.ledger_retest":
        return page_url("unit", p["sn"])
    if kind == "card.ledger_report":
        return page_url("ledger_report", (p["sn"], p["report_id"]))
    return page_url("archive", p["archive_id"])


def prepare(conn, event, kind, p):
    if "source_kind" not in p and p.get("archive_id"):
        original = one(
            conn, "SELECT source_kind FROM mfg_result_archives WHERE id=:id", id=p["archive_id"]
        )
        if original:
            p = p | original
    template = TEMPLATES["alert" if kind.startswith("alert.") else kind]
    # One delivery per distinct chat_id: QA, LINE and ALERT may all name the same group.
    recipients = {(os.getenv("MFG_CHAT_" + group) or "").strip() for group in template["groups"]}
    as_file = ledger_pdf.file_delivery(kind, p, recipients)
    for chat in sorted(recipients):
        if not chat:
            logging.getLogger("mfg.messages").warning("card.group_unconfigured")
            continue
        uid = uuid5(NAMESPACE_URL, f"mfg-message:{event['id']}:{chat}")
        query(
            conn,
            """INSERT INTO mfg_message_deliveries(id,source_event,chat_id) VALUES(:id,:event,:chat)
            ON CONFLICT DO NOTHING""",
            id=uid,
            event=event["id"],
            chat=chat,
        )
        payload = {"delivery_id": uid}
        if as_file:
            payload["ledger_pdf"] = p["report_id"]
        else:
            payload["card"] = render_card(kind, p | {"detail_url": link_for(kind, p)})
        enqueue(conn, "message.deliver", "message:" + str(uid), payload)


def send(conn, service, event):
    uid = event["payload"]["delivery_id"]
    delivery = need(
        one(
            conn,
            "SELECT *,queued_at<now()-interval '55 minutes' AS expired FROM mfg_message_deliveries WHERE id=:id FOR UPDATE",
            id=uid,
        )
    )
    if delivery["sent_at"] or delivery["error"]:
        return
    if delivery["expired"]:
        # Feishu's UUID deduplication window is one hour. Preserve uncertainty across prolonged outages.
        error = "message_window_expired"
    elif "ledger_pdf" in event["payload"]:
        mid = ledger_pdf.deliver(conn, service.api, delivery, event["payload"]["ledger_pdf"])
        query(
            conn,
            "UPDATE mfg_message_deliveries SET sent_at=clock_timestamp(),message_id=:message WHERE id=:id",
            message=mid,
            id=uid,
        )
        return
    else:
        try:
            data = service.api.request(
                "POST",
                "/open-apis/im/v1/messages",
                retry_attempts=1,
                params={"receive_id_type": "chat_id"},
                headers={"Authorization": "Bearer " + service.api.tenant_token()},
                json={
                    "receive_id": delivery["chat_id"],
                    "msg_type": "interactive",
                    "uuid": str(uid),
                    "content": json.dumps(event["payload"]["card"], ensure_ascii=False),
                },
            )
            query(
                conn,
                "UPDATE mfg_message_deliveries SET sent_at=now(),message_id=:message WHERE id=:id",
                id=uid,
                message=data.get("data", {}).get("message_id"),
            )
            return
        except FeishuError as exc:
            if exc.response_status != 403:
                raise
            error = "message_forbidden"
    query(conn, "UPDATE mfg_message_deliveries SET error=:err WHERE id=:id", err=error, id=uid)
    query(
        conn,
        "UPDATE mfg_outbox SET failed_at=now(),last_error=:err WHERE id=:id",
        err=error,
        id=event["id"],
    )
    logging.getLogger("mfg.messages").error(error)
    if delivery["chat_id"] != (os.getenv("MFG_CHAT_ALERT") or "").strip():
        enqueue(
            conn,
            "alert." + error,
            "message-failure:" + str(uid),
            {"target": "消息发送", "reason": error},
        )
