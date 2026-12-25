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
        # Never reuse measurements from the former controller / system instance.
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


def enforce(tag, states, facts, documents, *, identity=None):
    """Match the selected board and network records themselves, never backup/receipt times."""
    if not tag:
        return
    parent = states.get("SYS-001", {})
    wifi = facts["wireless_links"].get("SYS-014", {})
    for code, reference, table in (
        ("SYS-001", parent.get("board_batch"), "board_assessments"),
        ("SYS-014", wifi.get("measurement_id"), "wifi_tests"),
    ):
        tags = set()
        for doc in documents:
            for original in (doc, *doc.get("sn_history", ())):
                if not reference or not any(
                    r["sha256"] == reference for r in original["tables"][table]
                ):
                    continue
                for row in original.get("acquisitions", []):
                    if row["code"] != code or row["reference"] != reference:
                        continue
                    instance = row["instance"]
                    if original is not doc:
                        # instance_tag includes the original spelling of the SN.
                        if (
                            not identity
                            or core.instance_tag(doc["sn"], identity) != tag
                            or core.instance_tag(original["sn"], identity) != instance
                        ):
                            tags.add(None)
                            continue
                        instance = tag
                    tags.add(instance)
        if tags != {tag}:
            raise AppError("ledger_reimage_required", code + " 需在本次刷机后实测并同步原件", 409)
    if parent.get("verdict") not in ("通过", "不通过") or wifi.get("verdict") not in (
        "通过",
        "不通过",
    ):
        raise AppError("ledger_reimage_required", "请完成本次自检及 Wi-Fi 测试与复核", 409)
    if any(states.get(key, {}).get("verdict") not in ("通过", "不通过") for key in core.BOARD_ROWS):
        raise AppError("ledger_reimage_required", "本次自检缺项或尚未完成复核", 409)
