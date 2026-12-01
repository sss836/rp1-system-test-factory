"""In-memory simulator, mounted only on the separate fake-feishu application."""

import json
import os
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter()
instances = {}
events = []
by_uuid = {}
faults = set()
subscriptions = set()
# Calls per approval code, so tests can tell whether the platform subscribed again.
subscribe_calls = []


def feishu_error(status, code, msg):
    """Error shape returned by the real open platform: HTTP 4xx with code/msg in the body."""
    return JSONResponse({"code": code, "msg": msg, "data": {}}, status_code=status)


@router.put("/_fake/faults/{kind}")
def fault(
    kind: Literal["create", "429", "get_timeout", "missing_widget", "message_403"],
    enabled: bool = True,
):
    (faults.add if enabled else faults.discard)(kind)
    return {"enabled": enabled}


@router.get("/open-apis/approval/v4/approvals/{code}")
def definition(code: str):
    kind = (
        "review"
        if code == os.getenv("MFG_APPROVAL_CODE_REVIEW")
        else "release"
        if code == os.getenv("MFG_APPROVAL_CODE_RELEASE")
        else None
    )
    if not kind:
        raise HTTPException(404)
    fields = (
        "sn model work_order station archive_no summary fail_items versions detail_url"
        if kind == "review"
        else "sn model work_order basis detail_url"
    ).split()
    if "missing_widget" in faults:
        fields.pop()
    return {
        "code": 0,
        "data": {
            "form": json.dumps(
                [
                    {
                        "id": "widget_" + name,
                        "type": "textarea"
                        if name in {"summary", "fail_items", "basis"}
                        else "input",
                    }
                    for name in fields
                ]
            )
        },
    }


@router.post("/open-apis/approval/v4/approvals/{code}/subscribe")
def subscribe(code: str):
    definition(code)
    subscribe_calls.append(code)
    # One subscription per app and definition; repeats fail like the real API.
    if code in subscriptions:
        return feishu_error(400, 1390007, "subscription existed")
    subscriptions.add(code)
    return {"code": 0, "data": {}}


@router.post("/open-apis/approval/v4/instances")
def create(payload: dict):
    if "create" in faults or "429" in faults:
        raise HTTPException(429 if "429" in faults else 503)
    instance = by_uuid.get(payload["uuid"])
    if not instance:
        instance = str(uuid4())
        by_uuid[payload["uuid"]] = instance
        instances[instance] = payload | {
            "instance_code": instance,
            "status": "PENDING",
            "task_list": [],
            "timeline": [],
        }
    return {"code": 0, "data": {"instance_code": instance}}


@router.get("/open-apis/approval/v4/instances/{instance}")
def get_instance(instance: str):
    if "get_timeout" in faults:
        raise HTTPException(504)
    if instance not in instances:
        raise HTTPException(404)
    return {"code": 0, "data": instances[instance]}


def decision(instance, status, user, comment):
    if instance not in instances:
        raise HTTPException(404)
    instances[instance].update(
        status=status,
        end_time=int(datetime.now(UTC).timestamp() * 1000),
        task_list=[{"status": status, "user_id": user}],
        timeline=[{"comment": comment, "user_id": user}],
    )
    events.append(
        {"uuid": str(uuid4()), "event": {"type": "approval_instance", "instance_code": instance}}
    )
    return {"code": 0, "data": {}}


@router.post("/open-apis/approval/v4/instances/cancel")
def cancel(payload: dict, user_id_type: str = "open_id"):
    # The real API defaults to open_id; a tenant user_id sent without user_id_type is rejected.
    if user_id_type != "user_id" or str(payload.get("user_id", "")).startswith("ou_"):
        return feishu_error(400, 1390001, "param is invalid")
    return decision(payload["instance_code"], "CANCELED", payload["user_id"], "")


class Decision(BaseModel):
    decision: Literal["approve", "reject", "cancel", "delete"]
    user_id: str
    comment: str = ""


@router.post("/_fake/approvals/{instance}/decide")
def decide(instance: str, p: Decision):
    return decision(
        instance,
        {"approve": "APPROVED", "reject": "REJECTED", "cancel": "CANCELED", "delete": "DELETED"}[
            p.decision
        ],
        p.user_id,
        p.comment,
    )


@router.get("/_fake/events")
def list_events(cursor: int = 0):
    items = events[cursor : cursor + 100]
    return {"items": items, "next_cursor": cursor + len(items)}


messages = {}


@router.post("/open-apis/im/v1/messages")
def send_message(payload: dict, receive_id_type: str):
    if "message_403" in faults:
        raise HTTPException(403)
    if receive_id_type != "chat_id" or payload.get("msg_type") != "interactive":
        raise HTTPException(422)
    data = messages.setdefault(payload["uuid"], payload | {"message_id": str(uuid4())})
    return {"code": 0, "data": {"message_id": data["message_id"]}}


@router.get("/_fake/messages")
def sent_messages():
    return {"items": list(messages.values())}
