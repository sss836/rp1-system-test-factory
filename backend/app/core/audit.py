import json

from sqlalchemy import text


def audit(connection, action, target, *, actor=None, detail=None, request_id=None):
    connection.execute(
        text("""
        INSERT INTO mfg_audit(actor_user_id,action,target,detail,request_id)
        VALUES (:actor,:action,:target,CAST(:detail AS jsonb),:request_id)
    """),
        {
            "actor": actor,
            "action": action,
            "target": target,
            "detail": json.dumps(detail or {}, default=str),
            "request_id": request_id,
        },
    )
