"""Read-only, credential-free projection of a single frozen RP002 companion."""

import hashlib
import json
import tarfile

from app.services import wireless_protocol
from app.services.archive_files import path_for
from app.services.inspection import require
from app.services.special_catalog import NAMES

STAGES = {
    "SYS-014": (("gateway", "网关"),),
    "SYS-015": (("idle", "空载"), ("up", "上行"), ("down", "下行"), ("recovery", "停压后")),
}


def stage(name, values):
    if not isinstance(values, dict):
        values = {}
    sent, received = values.get("sent"), values.get("received")
    valid = type(sent) is int and type(received) is int and sent > 0 and 0 <= received <= sent
    return {
        "name": name,
        "sent": sent if valid else None,
        "received": received if valid else None,
        "rate": 100 * received / sent if valid else None,
        "meets_target": received * 100 >= sent * 95 if valid else None,
        **{key: values.get(key) for key in ("avg_ms", "max_ms", "mbps")},
    }


def project_measurement(test):
    stages = [stage(name, test.get(key) or {}) for key, name in STAGES.get(test.get("code"), ())]
    result = wireless_protocol.verdict(test)
    return dict(test, stages=stages, verdict=result)


def measurements(tests):
    unique = {}
    for t in tests:
        key = t["measurement_id"]
        require(unique.setdefault(key, t) == t)
    return sorted(
        (project_measurement(t) for t in unique.values()),
        key=wireless_protocol.wireless_order,
        reverse=True,
    )


def projects(item):
    result = []
    for code, name in NAMES.items():
        entries = [m for m in item["measurements"] if m["code"] == code]
        status = item["state"]
        if status == "就绪":
            status = item["applicability"]
            if status == "适用":
                status = entries[0]["verdict"] if entries else "适用未测"
                if (
                    len(entries) > 1
                    and wireless_protocol.wireless_order(entries[0])[0]
                    == wireless_protocol.wireless_order(entries[1])[0]
                ):
                    status = "待复核"
        result.append({"code": code, "name": name, "verdict": status, "count": len(entries)})
    return result


def verify_board(board, data):
    require(
        board.get("report_id") == data["report_id"]
        and board.get("robot_id") == data["robot_id"]
        and board.get("source_kind") == "ros2"
    )
    env = board["factory_observations"]["environment"]
    for field, part, name in (
        ("factory", "image", "VERSION"),
        ("runtime", "runtime", "VERSION"),
        ("board", "image", "BOARD"),
        ("runtime_board", "runtime", "BOARD"),
        ("revision", "image", "REVISION"),
        ("runtime_revision", "runtime", "REVISION"),
        ("build", "image", "BUILD_REPOSITORY_COMMIT"),
    ):
        require(not data[field] or env[part].get(name) == data[field])
    require(not data["uuid"] or env["image"]["IMAGE_UUID"].lower() == data["uuid"])
    if data["applicability"] == "适用":
        require((env["image"].get("BUILD_REPOSITORY_COMMIT") or "") == data["build"])


def verify_original(row, data):
    """Check only relevant members of the already validated, immutable READY bundle."""
    manifest = row["manifest"]
    require(
        manifest["sample_id"] == row["serial_number"]
        and manifest["csv_sha256"] == row["sha256"]
        and manifest["trace_sha256"] == row["trace_sha256"]
    )
    with tarfile.open(path_for(row["bundle_path"]), "r:") as tar:
        for kind, sha in (("trace", row["trace_sha256"]), ("board_report", data["board_sha256"])):
            matches = [f for f in manifest["files"] if f["kind"] == kind and f["sha256"] == sha]
            require(len(matches) == 1 and matches[0]["source_kind"] == "real")
            member = tar.getmember(matches[0]["path"])
            require(member.isfile() and member.size == matches[0]["bytes"] <= 8 * 1024**2)
            with tar.extractfile(member) as stream:
                raw = stream.read()
            require(hashlib.sha256(raw).hexdigest() == sha)
            if kind == "board_report":
                verify_board(json.loads(raw), data)


def mark_history(items):
    latest = {}
    for item in items:
        scope = (item["robot_id"], item["model"], item["source_kind"])
        image = tuple(item.get(k) for k in ("uuid", "factory", "build"))
        first = latest.setdefault(scope, image)
        if image != first and any(image) and any(first):
            item["image_warning"] = "镜像已变更，旧记录仅供参考"
