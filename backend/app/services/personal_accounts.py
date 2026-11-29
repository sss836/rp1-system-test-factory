"""Personal account provisioning and password authentication, independent of Feishu."""

import hashlib
import hmac
import re
import secrets
from uuid import uuid4

from app.core.audit import audit
from app.core.auth import ROLE_MAP
from app.core.errors import AppError
from app.services.business_db import one, query
from sqlalchemy.exc import IntegrityError

USER_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,63}", re.ASCII)
SCHEME = "scrypt-32768-8-3"
# Unknown accounts perform the same work as a known account with a wrong password.
DUMMY = f"{SCHEME}${secrets.token_hex(16)}${secrets.token_hex(32)}"


def derive(password, salt):
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=32768, r=8, p=3, dklen=32, maxmem=64 * 1024**2
    )


def encode(username, password):
    if not USER_NAME.fullmatch(username):
        raise AppError(
            "invalid_username",
            "账号须为3到64位字母、数字、点、下划线或短横线，以字母或数字开头",
            422,
        )
    if not 12 <= len(password) <= 128 or password.isspace() or password.lower() == username:
        raise AppError(
            "invalid_password", "请设置12到128个字符的个人密码，不能仅为空白或与账号相同", 422
        )
    salt = secrets.token_bytes(16)
    return f"{SCHEME}${salt.hex()}${derive(password, salt).hex()}"


def matches(password, encoded):
    scheme, salt, expected = encoded.split("$")
    if scheme != SCHEME:
        raise ValueError("未知的密码哈希版本")
    return hmac.compare_digest(derive(password, bytes.fromhex(salt)), bytes.fromhex(expected))


def bucket(kind, text):
    return kind + ":" + hashlib.sha256(text.encode()).hexdigest()


def reserve(db, key, limit):
    return (
        one(
            db,
            """INSERT INTO mfg_password_login_limits(bucket,expires_at,attempts)
        VALUES(:key,now()+interval '10 minutes',1) ON CONFLICT(bucket) DO UPDATE SET
        attempts=CASE WHEN mfg_password_login_limits.expires_at<=now() THEN 1 ELSE mfg_password_login_limits.attempts+1 END,
        expires_at=CASE WHEN mfg_password_login_limits.expires_at<=now() THEN excluded.expires_at ELSE mfg_password_login_limits.expires_at END
        WHERE mfg_password_login_limits.expires_at<=now() OR mfg_password_login_limits.attempts<:limit
        RETURNING attempts""",
            key=key,
            limit=limit,
        )
        is not None
    )


def authenticate(db, username, password, peer):
    # Use the same bucket order across workers. Attempts commit even when verification fails.
    ip_key, user_key = bucket("ip", peer), bucket("name", username)
    if not reserve(db, ip_key, 100) or not reserve(db, user_key, 8):
        return None, "login_rate_limited"
    # Resets lock the user first, then replace credentials in that transaction. Re-read the
    # current password after taking the same user lock, including a concurrent username change.
    row = one(
        db,
        """SELECT u.id,u.active FROM mfg_users u WHERE id=(
        SELECT user_id FROM mfg_password_credentials WHERE username=:username) FOR UPDATE""",
        username=username,
    )
    credential = (
        one(
            db,
            """SELECT c.password_hash,EXISTS(SELECT FROM mfg_user_roles r WHERE r.user_id=c.user_id)
        AS authorized FROM mfg_password_credentials c WHERE c.user_id=:id AND c.username=:username""",
            id=row["id"],
            username=username,
        )
        if row
        else None
    )
    verified = matches(password, credential["password_hash"] if credential else DUMMY)
    if (
        not verified
        or not row
        or not row["active"]
        or not credential
        or not credential["authorized"]
    ):
        return None, "invalid_credentials"
    query(
        db,
        "UPDATE mfg_password_login_limits SET attempts=attempts-1 WHERE bucket=:bucket",
        bucket=ip_key,
    )
    query(db, "DELETE FROM mfg_password_login_limits WHERE bucket=:key", key=user_key)
    query(db, "UPDATE mfg_users SET last_login_at=now() WHERE id=:uid", uid=row["id"])
    return row["id"], None


def set_credentials(db, uid, username, password, actor, reason, request_id=None):
    username = username.strip().lower()
    hashed = encode(username, password)
    try:
        query(
            db,
            """INSERT INTO mfg_password_credentials(user_id,username,password_hash)
            VALUES(:id,:username,:hashed) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
            password_hash=excluded.password_hash,updated_at=now()""",
            id=uid,
            username=username,
            hashed=hashed,
        )
    except IntegrityError:
        raise AppError("username_taken", "该登录账号已被使用", 409) from None
    query(
        db,
        "UPDATE mfg_sessions SET revoked_at=now() WHERE user_id=:uid AND revoked_at IS NULL",
        uid=uid,
    )
    audit(
        db,
        "credentials.set",
        str(uid),
        actor=actor,
        request_id=request_id,
        detail={"username": username, "reason": reason.replace(password, "***")},
    )
    return {"id": str(uid), "username": username}


def create_account(
    db, *, username, password, name, roles, feishu_id, actor, reason, request_id=None
):
    if not roles or not set(roles) <= set(ROLE_MAP) or not name.strip() or not reason.strip():
        raise AppError("invalid_account", "请填写姓名、角色和操作原因", 422)
    uid = uuid4()
    try:
        query(
            db,
            """INSERT INTO mfg_users(id,name,feishu_user_id) VALUES(:id,:name,:fs)""",
            id=uid,
            name=name.strip(),
            fs=feishu_id,
        )
    except IntegrityError:
        raise AppError(
            "feishu_identity_taken", "该飞书人员已登记，请给已有用户分配登录凭据", 409
        ) from None
    for role in sorted(roles):
        query(
            db,
            """INSERT INTO mfg_user_roles(user_id,role,granted_by,source)
            VALUES(:id,:role,:actor,:source)""",
            id=uid,
            role=role,
            actor=actor,
            source="manual" if actor else "bootstrap",
        )
    result = set_credentials(db, uid, username, password, actor, reason, request_id)
    audit(
        db,
        "user.create",
        str(uid),
        actor=actor,
        request_id=request_id,
        detail={"roles": sorted(roles), "username": result["username"]},
    )
    return result
