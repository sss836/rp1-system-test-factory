"""Small SQL helpers shared by transactional manufacturing services."""

import hashlib
import json
from datetime import date, datetime
from uuid import UUID

from app.core.errors import AppError
from sqlalchemy import text


def query(conn, sql, **params):
    return conn.execute(text(sql), params)


def one(conn, sql, **params):
    row = query(conn, sql, **params).mappings().first()
    return dict(row) if row is not None else None


def many(conn, sql, **params):
    return [dict(row) for row in query(conn, sql, **params).mappings()]


def need(row):
    if row is None:
        raise AppError("not_found", "记录不存在", 404)
    return row


def json_value(value):
    def encode(obj):
        if isinstance(obj, UUID):
            return str(obj)
        if isinstance(obj, (date, datetime)):
            return obj.isoformat()
        raise TypeError("unsupported JSON value")

    return json.dumps(
        value, default=encode, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def lock(conn, scope):
    query(conn, "SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))", scope=scope)


def enqueue(conn, kind, dedupe_key, payload):
    query(
        conn,
        """INSERT INTO mfg_outbox(kind,dedupe_key,payload) VALUES(:kind,:key,CAST(:payload AS jsonb))
        ON CONFLICT(dedupe_key) DO NOTHING""",
        kind=kind,
        key=dedupe_key,
        payload=json_value(payload),
    )


def idempotent(conn, user, key, identity, action):
    if not key:
        return action()
    lock(conn, f"idem:{user}:{key}")
    fingerprint = digest(json_value(identity).encode())
    prior = one(
        conn, "SELECT * FROM mfg_idempotency WHERE key=:key AND user_id=:user", key=key, user=user
    )
    if prior:
        if prior["request_sha256"] != fingerprint:
            raise AppError("idempotency_conflict", "该幂等键已用于其他请求", 409)
        return prior["response"]
    result = action()
    query(
        conn,
        "INSERT INTO mfg_idempotency(key,user_id,request_sha256,response) VALUES(:key,:user,:hash,CAST(:result AS jsonb))",
        key=key,
        user=user,
        hash=fingerprint,
        result=json_value(result),
    )
    return result
