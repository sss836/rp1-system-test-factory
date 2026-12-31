"""Separate a confirmed OS replacement from reboot, archive reset or controller change."""

from app.core.errors import AppError
from app.services import ledger_core as core
from app.services.business_db import one


def current(conn, sn, identity):
    if not identity or not (tag := core.instance_tag(sn, identity)):
        return None
    change = one(
        conn,
        """SELECT before,after,change FROM mfg_ledger_identity_history
        WHERE sn=:sn AND change<>'ARCHIVE_RESET' ORDER BY id DESC LIMIT 1""",
        sn=sn,
    )
    if not change:
        return None
    before = change["before"] or {}
    after = change["after"] or {}
    if change["change"] == "BOARD_REPLACED":
        # A changed fingerprint can also be a change of the readable hardware source.
        # Keep the installation marker for traceability only.
        if (
            before.get("robot_id") == identity["robot_id"]
            and before.get("hw_fingerprint") != identity["hw_fingerprint"]
            and core.instance_tag(sn, after) == tag
        ):
            return tag
        return None
    if change["change"] != "OS_REIMAGED":
        return None
    if (
        not core.instance_tag(sn, before)
        or core.instance_tag(sn, change["after"]) != tag
        or any(before[k] != identity[k] for k in ("robot_id", "hw_fingerprint"))
        or before["os_instance_id"] == identity["os_instance_id"]
    ):
        return None
    return tag


def enforce(cycle, robot, states, events, documents, cutoff):
    """Only a confirmed product version upgrade can add retests to final submission."""
    from app.services import image_retest

    parent = states.get("SYS-001", {})
    params = states.get("SYS-004", {})
    head = next((e for e in events if e["event_id"] == params.get("head")), {})
    entry = (head.get("summary") or {}).get("entry") or {}
    row = entry.get("row") or {}
    observed = None
    if (
        head.get("kind") == "measurement"
        and row.get("robot_id") == robot
        and row.get("sample_id") == cycle["sn"]
        and row.get("row_key") == "SYS-004"
    ):
        observed = image_retest.parameter_time(row)
    change = image_retest.evaluate(
        cycle["sn"],
        robot,
        documents,
        parent.get("board_batch"),
        observed,
        opened=cycle.get("opened_at") if cycle["n"] > 1 else None,
        cutoff=cutoff,
    )
    if not change:
        return None
    if change["required"]:
        raise AppError(
            "ledger_reimage_required",
            f"实测镜像 {change['previous']} → {change['version']}，请补测 "
            + "、".join(change["required"])
            + " 并同步原件",
            409,
        )
    if parent.get("verdict") not in ("通过", "不通过") or any(
        states.get(key, {}).get("verdict") not in ("通过", "不通过") for key in core.BOARD_ROWS
    ):
        raise AppError("ledger_reimage_required", "请完成本版 SYS-001 自检及复核", 409)
    if params.get("verdict") not in ("通过", "不通过"):
        raise AppError("ledger_reimage_required", "请复核本版 SYS-004 电机参数", 409)
    return change
