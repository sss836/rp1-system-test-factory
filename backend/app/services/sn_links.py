"""Same-unit SN corrections. Originals and their hashes stay in the original namespace."""

from app.core.audit import audit
from app.core.errors import AppError
from app.services import ledger_core as core
from app.services.business_db import lock, many, one, query


def guard(conn, sn):
    if one(conn, "SELECT sn FROM mfg_ledger_sn_links WHERE source_sn=:sn", sn=sn):
        raise AppError("ledger_sn_retired", "该编号已更正，请连接实机，使用正式 SN 同步", 409)


def sources(conn, sn, cid):
    return [
        r["source_sn"]
        for r in many(
            conn,
            "SELECT source_sn FROM mfg_ledger_sn_links WHERE sn=:sn AND cycle_id=:cid ORDER BY source_sn",
            sn=sn,
            cid=cid,
        )
    ]


def unique_robot(conn, sn, robot):
    lock(conn, "ledger-robot:" + robot.upper())
    if one(
        conn,
        "SELECT sn FROM mfg_ledger_identity WHERE upper(robot_id)=upper(:robot) AND sn<>:sn LIMIT 1",
        robot=robot,
        sn=sn,
    ):
        raise AppError("ledger_robot_bound", "该机器人已有正式 SN，请在同步中核对同机更正", 409)


def confirm(conn, sn, body, user, station):
    from . import robot_ledger as ledger

    source = ledger.valid_sn(body.source_sn)
    ledger.valid_sn(sn)
    if sn == source or sn != body.nameplate or len(body.reason.strip()) < 2:
        raise AppError("invalid_request", "请核对正确铭牌并填写更正依据", 422)
    for name in sorted((source, sn)):
        lock(conn, "ledger:" + name)
    guard(conn, sn)
    current = ledger.identity(conn, sn)
    cycle = ledger.latest_cycle(conn, sn)
    if (
        not current
        or not cycle
        or cycle["state"] == "CLOSED"
        or cycle["cycle_id"] != body.cycle_id
        or cycle["n"] != 1
        or not current["archive_id"]
        or core.identity_digest(current) != body.identity_digest
        or current["robot_id"] != body.robot_id
        or not current["hw_fingerprint"]
        or not current["os_instance_id"]
        or ledger.identity(conn, source)
        or ledger.latest_cycle(conn, source)
        or ledger.model_of(conn, cycle, ledger.events_for(conn, cycle["cycle_id"]))
        not in (None, body.model)
        or one(
            conn,
            "SELECT 1 FROM mfg_result_archives WHERE serial_number=:source LIMIT 1",
            source=source,
        )
    ):
        raise AppError(
            "ledger_identity_stale", "机器人、铭牌、原始归档或轮次不符，不能自动更正", 409
        )
    hw_changed = current["hw_fingerprint"] != body.hw_fingerprint
    os_changed = current["os_instance_id"] != body.os_instance_id
    if hw_changed:
        choices = {"fingerprint_changed", "controller_replaced"}
    elif os_changed:
        choices = {"os_reimaged"}
    else:
        choices = {None}
    if body.identity_change not in choices:
        raise AppError("ledger_identity_stale", "主控或系统变化未核对，请重新连接并确认", 409)
    lock(conn, "ledger-hw:" + body.hw_fingerprint)
    unique_robot(conn, sn, body.robot_id)
    if one(
        conn,
        "SELECT 1 FROM mfg_ledger_identity WHERE hw_fingerprint=:hw AND sn<>:sn LIMIT 1",
        hw=body.hw_fingerprint,
        sn=sn,
    ):
        raise AppError("ledger_identity_stale", "主控身份有歧义，请人工核对", 409)
    prior = one(conn, "SELECT * FROM mfg_ledger_sn_links WHERE source_sn=:source", source=source)
    receipt = dict(
        sn=sn,
        source_sn=source,
        cycle_id=cycle["cycle_id"],
        robot_id=body.robot_id,
        source_archive=body.source_archive,
    )
    if (
        core.basis_digest(ledger.events_for(conn, cycle["cycle_id"]), cycle["cycle_id"])
        != body.basis_digest
    ):
        raise AppError("ledger_basis_stale", "确认期间已有新实测，请重新核对", 409)
    if prior:
        if any(prior[k] != v for k, v in receipt.items()):
            raise AppError("ledger_identity_stale", "原 SN 已关联其他档案", 409)
        if hw_changed or os_changed:
            raise AppError(
                "ledger_identity_stale", "已更正的档案又发生身份变更，请单独核对当前主控", 409
            )
        return receipt
    if hw_changed or os_changed:
        # Share the serial locks, actor, transaction and existing reimage audit.
        # Never rebind on a rejected source or after a concurrent retest.
        updated = ledger.bind_identity(
            conn,
            sn,
            dict(
                robot_id=body.robot_id,
                hw_fingerprint=body.hw_fingerprint,
                os_instance_id=body.os_instance_id,
                archive_id=body.source_archive,
                expected_archive_id=current["archive_id"],
                reason=body.reason,
                **(
                    dict(
                        controller_check=body.identity_change,
                        expected_identity_digest=body.identity_digest,
                        expected_cycle_id=body.cycle_id,
                    )
                    if hw_changed
                    else {}
                ),
            ),
            user,
            station,
        )
        receipt["confirmed_identity_digest"] = core.identity_digest(updated)
    query(
        conn,
        """INSERT INTO mfg_ledger_sn_links(source_sn,sn,robot_id,cycle_id,source_archive,original_identity,proof,reason,actor,station)
            VALUES(:source_sn,:sn,:robot_id,:cycle_id,:source_archive,:identity,:proof,:reason,:actor,:station)""",
        **receipt,
        identity=body.identity_digest,
        proof=body.proof,
        reason=body.reason.strip(),
        actor=user["id"],
        station=station,
    )
    audit(conn, "ledger.sn_link", sn, actor=user["id"], detail=receipt)
    return receipt
