"""Server-owned version approvals and off-tool installation receipts. No device commands."""

from typing import Annotated, Literal
from uuid import UUID

from app.core.errors import AppError
from app.services.business_db import digest, json_value, lock, many, one, query
from pydantic import BaseModel, ConfigDict, Field, model_validator

Version = Annotated[int, Field(ge=1, le=65535)]


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: UUID
    side: Literal["left", "right"]
    hardware: str = Field(pattern=r"^[A-Z0-9]{1,24}$")
    reason: str = Field(min_length=2, max_length=240)
    previous: UUID | None = None


class Installation(Registration):
    serial: str = Field(pattern=r"^[0-9A-F]{21,24}$")
    version: Version
    operation: Literal["bind", "replace", "reflash", "upgrade"]
    robot_id: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def valid(self):
        if not int(self.serial, 16):
            raise ValueError("SN 不能全零")
        return self


class Rule(Registration):
    prefix: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    target: Version
    allowed: list[Version] = Field(min_length=1, max_length=50)
    filename: str = Field(max_length=59)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(gt=0, le=16 * 1024 * 1024)

    @model_validator(mode="after")
    def valid(self):
        from app.services.dexhand_proof import version

        side = self.side[0].upper()
        if (
            self.target not in self.allowed
            or len(set(self.allowed)) != len(self.allowed)
            or self.filename != f"DH116S{side}-CANFD-APP-{self.hardware}-{version(self.target)}.upd"
        ):
            raise ValueError("左右手、原名、目标版本或允许版本不符")
        return self


def current(conn, sn):
    from app.services import robot_ledger, sn_links

    unit = robot_ledger.identity(conn, sn) or {}
    sources = [sn, *sn_links.sources(conn, sn, sn + "#1")] if unit else [sn]
    policy = {"rules": {}, "installations": {}}
    for rec in many(
        conn,
        """SELECT DISTINCT ON (kind,side) kind,side,payload FROM mfg_hand_records
          WHERE (kind='rule' AND starts_with(:sn,scope))
          OR (kind='installation' AND scope=ANY(:sources) AND payload->>'robot_id'=:robot)
          ORDER BY kind,side,CASE WHEN kind='rule' THEN length(scope) ELSE 0 END DESC,seq DESC""",
        sn=sn,
        sources=sources,
        robot=unit.get("robot_id"),
    ):
        policy["rules" if rec["kind"] == "rule" else "installations"][rec["side"]] = rec["payload"]
    if policy["rules"] or policy["installations"]:
        policy["digest"] = digest(json_value(policy).encode())
    return policy


def register(conn, sn, record, user):
    from app.services import robot_ledger

    robot_ledger.valid_sn(sn)
    lock(conn, "ledger:" + sn)
    lock(conn, "hand-policy")
    data = record.model_dump(mode="json")
    kind = "rule" if isinstance(record, Rule) else "installation"
    scope = record.prefix if kind == "rule" else sn
    if kind == "rule" and not sn.startswith(scope):
        raise AppError("hand_scope", "所选 SN 与适用前缀不符", 422)
    if (
        kind == "installation"
        and (robot_ledger.identity(conn, sn) or {}).get("robot_id") != record.robot_id
    ):
        raise AppError("hand_identity", "请先核实平台机器人身份", 409)
    old = one(conn, "SELECT * FROM mfg_hand_records WHERE id=:id", id=record.id)
    if old:
        if old["payload"] != data or old["scope"] != scope or str(old["actor"]) != str(user["id"]):
            raise AppError("hand_duplicate", "任务编号已被其他记录使用", 409)
        return current(conn, sn)
    if kind == "rule":
        prior = one(
            conn,
            """SELECT payload FROM mfg_hand_records WHERE kind='rule' AND scope=:scope
            AND side=:side ORDER BY seq DESC LIMIT 1""",
            scope=scope,
            side=record.side,
        )
        previous = prior["payload"] if prior else None
    else:
        active = current(conn, sn)["installations"]
        previous = active.get(record.side)
        if any(
            side != record.side and item["serial"] == record.serial for side, item in active.items()
        ):
            raise AppError("hand_serial", "双手 SN 不能相同", 409)
        if record.operation == "bind" and previous:
            raise AppError("hand_changed", "已有安装记录，请选择更换或升级", 409)
        if record.operation != "bind" and not previous:
            raise AppError("hand_changed", "请先登记初始安装", 409)
        if previous and ((record.operation == "replace") == (previous["serial"] == record.serial)):
            raise AppError("hand_changed", "更换需新 SN，升级或重刷需相同 SN", 409)
        if (
            previous
            and record.operation in {"upgrade", "reflash"}
            and (
                previous["hardware"] != record.hardware
                or (record.operation == "upgrade" and record.version <= previous["version"])
                or (record.operation == "reflash" and record.version != previous["version"])
            )
        ):
            raise AppError("hand_changed", "硬件或版本与维护类型不符", 409)
    if (previous or {}).get("id") != data["previous"]:
        raise AppError("hand_changed", "登记版本已变化，请刷新核对", 409)
    query(
        conn,
        """INSERT INTO mfg_hand_records(id,actor,kind,scope,side,payload)
          VALUES(:id,:uid,:kind,:scope,:side,cast(:payload as jsonb))""",
        id=record.id,
        uid=user["id"],
        kind=kind,
        scope=scope,
        side=record.side,
        payload=json_value(data),
    )
    return current(conn, sn)


def enforce(conn, sn, model, body, states, events, cid, *, preview=False):
    from app.services import dexhand_proof as proof
    from app.services import ledger_core, report_details

    if model != "28轴":
        return {}
    if not preview:
        lock(conn, "hand-policy")
    policy = current(conn, sn)
    if body.get("hand_digest") != policy.get("digest"):
        raise AppError("ledger_basis_stale", "灵巧手安装或版本策略已变，请同步并重新确认", 409)
    if states.get("SYS-013", {}).get("verdict") != "通过":
        return policy
    _, rows = report_details.rows_at_submission(
        events, cid, ledger_core.effective_for_report(states)
    )
    parent = rows.get("SYS-013", {}).get("actual_result", "")
    for side in ("left", "right"):
        key = "SYS-013/" + side
        text = rows.get(key, {}).get("actual_result", "")
        issue = proof.check_summary(policy, side, text)
        if issue or (
            proof.PATTERN.search(text) and (text not in parent or states[key]["verdict"] != "通过")
        ):
            raise AppError(
                "hand_retest",
                ("左手" if side == "left" else "右手") + (issue or "与主项证据不一致"),
                409,
            )
    if ("DH116S " in parent or policy.get("digest")) and "backup_fingerprint" not in body:
        raise AppError("hand_retest", "灵巧手需使用统一提交核对原件", 409)
    return policy
