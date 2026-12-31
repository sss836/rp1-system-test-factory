"""Bind a motor projection to its own receipt. Never interpolate other motors or other runs."""

import hashlib
import json
import math
import re
from uuid import NAMESPACE_URL, UUID, uuid5

from app.core.errors import AppError
from app.core.record_limits import MAX_MOTOR_SUMMARY_BYTES
from app.services import ledger_backup as backup
from app.services.frozen_wireless import instant

ADDRESS = r"can[0-3]/[1-7]"
RANGES = ("KP", "KD", "POS", "SPD", "TOR")
EXT = r"(?:Kt|CUR|CAN_TIMEOUT|Pn[0-9A-Fa-f]{3})"
CUT = "…（摘要已截短）"

# Pure formatting and legacy projection from rp1-monitor-app 5b5feec9. The
# punctuation and non-compact JSON below are part of the old measurement ID.


def _display(value):
    if value is None or value == "" or isinstance(value, (dict, list)):
        return "未知"
    if type(value) in (int, float):
        if not math.isfinite(value):
            return "未知"
        text = str(value)
        return text[:-2] if text.endswith(".0") else text
    return str(value)


def _range(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return "未知"
    return f"{_display(value[0])} ～ {_display(value[1])}"


def _measured_value(reading):
    actual = reading.get("actual")
    return _range(actual) if isinstance(actual, list) else _display(actual)


def _motor_summary(result, dof, *, parameters):
    motors = result.get("rows") or []
    motors = (
        [motor for motor in motors if isinstance(motor, dict)] if isinstance(motors, list) else []
    )
    state = {
        "checked": "检查已返回",
        "requested": "已请求，等待结果",
        "updated": "已更新并读回，待复查",
        "partial": "部分更新",
        "unknown": "结果未知",
        "rejected": "操作未完成",
    }.get(result.get("state"), "未知")
    lines = [
        f"回执记录覆盖 {len(motors)}/{dof} 台；{state}；观察时间：{_display(result.get('observed_at'))}。"
    ]
    for motor in motors:
        line = f"{_display(motor.get('address'))}：型号 {_display(motor.get('model'))}；FW {_display(motor.get('firmware'))}；HW {_display(motor.get('hardware'))}；协议 {_display(motor.get('protocol'))}。"
        if parameters:
            values = motor.get("parameters") or {}
            values = values if isinstance(values, dict) else {}
            readings = []
            differences = []
            for key in ("KP", "KD", "POS", "SPD", "TOR"):
                value = values.get(key) or {}
                if not isinstance(value, dict) or not value:
                    readings.append(key + "未读取")
                    differences.append(key)
                else:
                    readings.append(
                        f"{key} 实际 {_range(value.get('actual'))}，期望 {_range(value.get('expected'))} {value.get('unit') or ''}".rstrip()
                    )
                    if value.get("matches") is not True or value.get("actual") != value.get(
                        "expected"
                    ):
                        differences.append(key)
            line += " 回执量程：" + "；".join(readings) + "。"
            if not differences:
                line += " KP/KD/POS/SPD/TOR一致。"
            line += (
                f" CAN_TIMEOUT {_display(motor.get('can_timeout_ms'))} ms（只读记录，未判定合规）。"
            )
        if motor.get("errors"):
            line += " 读取异常：" + "；".join(str(error) for error in motor["errors"])
        lines.append(line)
    if parameters and result.get("profile_version"):
        lines.insert(0, "工位参数版本 SHA256 " + result["profile_version"])
        for motor in motors:
            fields = motor.get("extended_parameters", {})
            if isinstance(fields, dict) and fields:
                items = [
                    f"{key}={_measured_value(value)}"
                    for key, value in fields.items()
                    if isinstance(value, dict)
                ]
                lines.append(f"{_display(motor.get('address'))} 扩展项实测：" + "；".join(items))
        for changed in result.get("changes", []):
            if not isinstance(changed, dict):
                continue
            reading = changed.get("readback") or {}
            state = "已核对" if changed.get("verified") else "未核验"
            lines.append(
                f"{_display(changed.get('address'))} {_display(changed.get('key'))} 写后实测 "
                f"{_measured_value(reading)}（{state}）"
            )
    if result.get("detail"):
        lines.append("回执说明：" + str(result["detail"]))
    return "\n".join(lines)


def _firmware_version(reading):
    if not isinstance(reading, dict) or reading.get("source") not in ("firmware_string", "numeric"):
        return None
    value = reading.get("version")
    return (
        value if isinstance(value, str) and 0 < len(value) <= 96 and value.isprintable() else None
    )


def legacy_summary_fields(fields):
    """Reproduce the original field projection, including its exact truncation marker."""
    data = dict(fields)
    for key, value in fields.items():
        limit = 4000 if key in {"actual_result", "criterion", "notes", "soc_summary"} else 256
        if isinstance(value, str) and len(value) > limit:
            data[key] = value[: limit - 10] + "…（摘要已截短）"
    return data


def record_id(stamp, row):
    return hashlib.sha256(
        json.dumps([stamp, row], sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()


def legacy_motor_id(entry):
    row = entry["row"]
    return record_id(entry["observed_at"], legacy_summary_fields(row))


def number(v):
    return type(v) in (float, int) and abs(v) < 1e50 and math.isfinite(v)


def pair(v):
    return isinstance(v, list) and len(v) == 2 and all(number(x) for x in v)


def field(value):
    return (
        isinstance(value, (int, str))
        and not isinstance(value, bool)
        and re.fullmatch(r"[A-Za-z0-9._+-]{1,96}", str(value))
    )


def expected_extensions(model):
    # Field names only, no default or nominal values are used as measurements.
    if str(model) not in {"0", "1", "2", "3"}:
        raise ValueError("未知型号")
    fields = {"Kt", "CUR", "CAN_TIMEOUT", "Pn401", "Pn402", "Pn403", "PnE79", "PnE7A", "PnE71"}
    if str(model) != "0":
        fields.update(("Pn407", "PnE05", "PnEB2"))
    if str(model) == "1":
        fields.update(("PnF09", "PnF0A"))
    return fields


def check_profile(profile):
    if (
        set(profile) != {"schema", "source_sha256", "models", "version"}
        or profile["schema"] != 1
        or set(profile["models"]) != {"0", "1", "2", "3"}
        or not re.fullmatch("[0-9a-f]{64}", profile["source_sha256"])
    ):
        raise ValueError("参数版本格式错误")
    data = {k: v for k, v in profile.items() if k != "version"}
    sha = hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    if sha != profile["version"]:
        raise ValueError("参数档案摘要错误")
    for model, params in profile["models"].items():
        if set(params) != expected_extensions(model) | set(RANGES) or not all(
            number(v) for v in params.values()
        ):
            raise ValueError("型号档案不完整")


def audit_rows(result, dof, profile):
    """Counts always refer to distinct motor addresses, not the coverage declaration."""
    missing = {}
    addresses = set()
    timeouts = ranges = 0
    for row in result["rows"]:
        address = row["address"]
        if (
            not isinstance(address, str)
            or not re.fullmatch(ADDRESS, address)
            or address in addresses
        ):
            raise ValueError("地址重复或无效")
        addresses.add(address)
        absent = [k for k in ("model", "firmware", "hardware", "protocol") if not field(row.get(k))]
        if row.get("errors") or row.get("status") in {"error", "mismatch", "failed"}:
            absent.append("读取错误或核对不符")
        params = row.get("parameters") or {}
        failed = []
        for name in RANGES:
            value = params.get(name) or {}
            if value.get("matches") is not True:
                absent.append(name + ".核对未通过")
            for side in ("actual", "expected"):
                if not pair(value.get(side)):
                    failed.append(name + "." + side)
        if not failed:
            ranges += 1
        absent += failed
        timeout = row.get("can_timeout_ms")
        if type(timeout) is int and 0 <= timeout <= 65535:
            timeouts += 1
        else:
            absent.append("CAN_TIMEOUT")
        extra = row.get("extended_parameters") or {}
        targets = profile.get("models", {}).get(str(row.get("model")), {})
        required = {k for k in targets if re.fullmatch(EXT, k)}
        if str(row.get("model")) in {"0", "1", "2", "3"}:
            required.update(expected_extensions(row["model"]))
        else:
            absent.append("未知型号")
        for key in sorted(required | set(extra)):
            value = extra.get(key) or {}
            actual = value.get("actual")
            if value.get("matches") is False:
                absent.append(key + ".核对未通过")
            if not re.fullmatch(EXT, key) or not (number(actual) or pair(actual)):
                absent.append(key + ".actual")
            if key == "CAN_TIMEOUT" and actual != timeout:
                absent.append("CAN_TIMEOUT 读数冲突")
        if absent:
            missing[address] = absent
    return dict(
        expected=dof,
        addresses=len(addresses),
        ranges=ranges,
        timeouts=timeouts,
        missing=missing,
        complete=len(addresses) == dof and not missing,
    )


def firmware_measurement(text):
    """The native desktop appends a previous flash log to the checked SYS-003 row."""
    current, marker, tail = text.partition("\n固件维护：")
    if not marker:
        return text, None
    history = re.fullmatch(
        r"(?:刷写流程回执已返回|已保存刷写前快照|刷写未执行|刷写结果待核对|结果待核对)"
        r" · 保存时间 ([0-9T:+.Z-]+)。",
        tail.partition("\n")[0],
    )
    if not history or marker in tail or "更新后请重新读取整机固件" in current or CUT in text:
        raise ValueError("固件维护与读取记录无法区分")
    return current, instant(history[1])


def receipt_files(documents, cid, sn, robot, dof, cutoff, texts):
    seen = set()
    for tables, m in documents:
        files = {f["ref"]: f for f in m["files"] if f["kind"] == "attachment" and f["item"] == 1}
        for rec in tables["attachments"]:
            if rec["item"] != 1:
                continue
            meta = json.loads(rec["payload"])
            name = meta["name"]
            firmware = name.startswith("motor-firmware-")
            if not re.fullmatch(r"(?:motor-firmware-|[0-9a-f-]{36}-)[0-9a-f-]{36}\.json", name):
                continue
            f = files[rec["attachment_id"]]
            original_sn = rec["sn"]
            if (
                original_sn not in {sn, *tables.get("_source_sns", ())}
                or meta["sn"] != original_sn
                or meta["attachment_id"] != f["ref"]
                or name != f["name"]
                or f["sha256"] != meta["sha256"]
                or f["size"] != meta["bytes"]
            ):
                raise ValueError("附件元数据不一致")
            if f["sha256"] in seen or instant(meta["created_at"]) > cutoff:
                continue
            seen.add(f["sha256"])
            body = json.loads(backup.content(cid, f, MAX_MOTOR_SUMMARY_BYTES))
            req, r = body["request"], body["result"]
            stamp = (
                "保存时间 " + meta["created_at"] + "。"
                if firmware
                else "观察时间：" + str(r.get("observed_at")) + "。"
            )
            if not any(stamp in v for v in texts.values()):
                continue
            if req.get("operation") != "check" or r.get("state") != (
                "completed" if firmware else "checked"
            ):
                raise ValueError("操作或检查状态不符")
            if not firmware and (req.get("selected") or req.get("expected_digest")):
                raise ValueError("检查不能携带写入指令")
            if req.get("profile"):
                check_profile(req["profile"])
            if (
                body.get("sn") != original_sn
                or body.get("simulated")
                or body.get("source_kind", "ros2") != "ros2"
                or req.get("robot_id") != robot
                or req.get("dof") != dof
                or str(UUID(req["request_id"])) != req["request_id"]
                or type(r.get("dof")) is not int
                or (not firmware and req["request_id"] not in name)
                or any(req[k] != r.get(k) for k in ("robot_id", "request_id", "dof"))
                or r.get("operation", "check") != "check"
                or r.get("sn", original_sn) != original_sn
                or r.get("simulated")
                or r.get("source_kind", "ros2") != "ros2"
                or req.get("profile", {}).get("version", r.get("profile_version"))
                != r.get("profile_version")
            ):
                raise ValueError("电机归属不匹配")
            if not firmware and instant(r["observed_at"]) > cutoff:
                raise ValueError("观察时间晚于提交时间")
            yield firmware, meta, body


def matching_history(tables, sha, body, code):
    for t, _ in tables:
        for h in t["report_source_history"]:
            if h["row_key"] != code:
                continue
            row = json.loads(h["snapshot"])
            inputs = row.get("evidence_inputs") or []
            if sha in inputs:
                if (
                    body not in inputs
                    or row.get("sample_id") != body["sn"]
                    or row.get("row_key") != code
                    or row.get("record_id") != h["record_id"]
                    or row.get("source_token") != h["source_token"]
                ):
                    raise ValueError("电机附件与来源历史不符")
                yield row


def firmware_readings(result, dof):
    rows = result["rows"]
    versions = {}
    for motor in rows:
        addr = motor["address"]
        if not re.fullmatch(ADDRESS, addr) or addr in versions:
            raise ValueError
        value = _firmware_version(motor.get("before"))
        if field(value):
            versions[addr] = value
    return versions


def recover(code, entry, receipts, documents, dof):
    """Require the same hardware instant and frozen row, not just an address or prefix."""
    row = entry["row"]
    text = row.get("actual_result", "")
    measurement = firmware_measurement(text)[0] if code == "SYS-003" else text
    prefix = measurement.removesuffix(CUT)
    matches = {}
    for firmware, meta, body in receipts:
        result = body["result"]
        if firmware:
            if code != "SYS-003" or "保存时间 " + meta["created_at"] + "。" not in measurement:
                continue
            values = firmware_readings(result, dof)
            if not all(addr + "：" + value in measurement for addr, value in values.items()):
                raise ValueError("固件读数冲突")
            generated = text
        else:
            if "观察时间：" + result["observed_at"] + "。" not in measurement:
                continue
            if (
                code == "SYS-004"
                and result.get("profile_version")
                and result["profile_version"] not in text
            ):
                raise ValueError("参数版本不符")
            generated = _motor_summary(result, dof, parameters=code == "SYS-004")
            begin = (
                "工位参数版本 SHA256 "
                if code == "SYS-004" and result.get("profile_version")
                else "回执记录覆盖 "
            )
            if begin not in prefix:
                continue
            # Native history stores the attachment hash and the entire receipt together.
            histories = list(matching_history(documents, meta["sha256"], body, code))
            candidates = [
                r["actual_result"]
                for r in histories
                if r["actual_result"].startswith(prefix) and CUT not in r["actual_result"]
            ]
            proposal = prefix[: prefix.index(begin)] + generated
            if text.endswith(CUT):
                if not proposal.startswith(prefix):
                    raise ValueError("截断前缀与原回执不符")
                generated = next((s for s in candidates if s.startswith(proposal)), proposal)
                full = dict(row, actual_result=generated)
                if (
                    legacy_motor_id(dict(entry, row=full)) != entry.get("record_id")
                    or legacy_summary_fields(full) != row
                ):
                    raise ValueError("不同次测量的旧摘要")
            elif not text.startswith(proposal):
                raise ValueError("回执与台账实测不符")
            else:
                generated = text
        matches[meta["sha256"]] = (generated, body, meta)
    if len(matches) > 1:
        raise ValueError("同次测量存在冲突原件")
    return next(iter(matches.values()), (text, None, None))


def restore_entry(entry, docs):
    """Another station may have the lossless entry without the original attachment."""
    if not entry["row"].get("actual_result", "").endswith(CUT):
        return entry
    found = {}
    for tables, _ in docs:
        for h in tables["report_source_history"]:
            if h["row_key"] != entry["row_key"]:
                continue
            for obj in json.loads(h["snapshot"]).get("evidence_inputs") or []:
                if (
                    isinstance(obj, dict)
                    and obj.get("observed_at") == entry["observed_at"]
                    and obj.get("row_key") == entry["row_key"]
                    and isinstance(obj.get("row"), dict)
                    and legacy_summary_fields(obj["row"]) == entry["row"]
                    and obj.get("record_id") == record_id(obj["observed_at"], obj["row"])
                    and legacy_motor_id(obj) == entry.get("record_id")
                    and CUT not in obj["row"]["actual_result"]
                ):
                    found[obj["record_id"]] = obj
    if len(found) > 1:
        raise ValueError("同次测量存在多份不一致的完整摘要")
    return next(iter(found.values()), entry)


def _completed_review(head, events, documents, body, sha, cutoff):
    """Prove a .7 lossless completion of a reviewed, truncated SYS-004 receipt.

    Only the server's verified attachment, local edit and exact three-event lineage
    can establish this link. A shared timestamp or truncated prefix cannot.
    """
    key = "SYS-004"
    if head.get("kind") != "measurement" or len(head["parents"]) != 1:
        return None
    old = events.get(head["parents"][0])
    if not old or len(old["parents"]) != 1:
        return None
    pending = events.get(old["parents"][0])
    if not pending:
        return None
    lineage = (pending, old, head)
    entries = []
    for event, verdict in zip(lineage, ("待复核", "通过", "通过")):
        entry = (event.get("summary") or {}).get("entry") or {}
        row = entry.get("row") or {}
        if (
            event["kind"] != "measurement"
            or event["row_key"] != key
            or event["verdict"] != verdict
            or body["sn"]
            not in (event["sn"], ((event.get("summary") or {}).get("sn_source") or {}).get("sn"))
            or event["cycle_id"] != head["cycle_id"]
            or entry.get("row_key") != key
            or row.get("verdict") != verdict
            or row.get("source_kind") != "ros2"
            or not entry.get("observed_at")
            or not entry.get("record_id")
            or entry["record_id"] != event.get("legacy_record_id")
            or entry["record_id"] != record_id(entry["observed_at"], row)
        ):
            return None
        entries.append(entry)
    initial, reviewed, full = entries
    text = full["row"]["actual_result"]
    stamp = body["result"]["observed_at"]
    if (
        not reviewed["row"].get("actual_result", "").endswith(CUT)
        or CUT in text
        or f"观察时间：{stamp}。" not in text
        or instant(initial["observed_at"]) != instant(stamp)
        or not instant(stamp) < instant(full["observed_at"]) <= cutoff
        or reviewed["observed_at"] != full["observed_at"]
        or legacy_summary_fields(full["row"]) != reviewed["row"]
        or legacy_motor_id(full) != reviewed["record_id"]
        or any(
            initial["row"].get(k) != reviewed["row"].get(k)
            for k in initial["row"].keys() | reviewed["row"].keys()
            if k not in {"notes", "verdict"}
        )
    ):
        return None
    tokens = {
        r["source_token"]
        for r in matching_history(documents, sha, body, key)
        if r.get("actual_result") == text and r.get("verdict") == "待复核" and r.get("source_token")
    }
    for tables, _ in documents:
        for edit in tables.get("report_edit_history", []):
            if (
                edit.get("sn") not in (head["sn"], body["sn"])
                or edit.get("row_key") != key
                or edit.get("origin") != "local_edit"
                or edit.get("source_token") not in tokens
                or instant(edit["changed_at"]) != instant(full["observed_at"])
            ):
                continue
            before, after = (json.loads(edit[k]) for k in ("before_json", "after_json"))
            if (
                before.get("verdict") == "待复核"
                and after.get("verdict") == "通过"
                and before.get("actual_result") == after.get("actual_result") == text
            ):
                return [e["event_id"] for e in lineage]
    return None


def _same_receipt_review(head, events, documents, body, sha, cutoff, *, firmware_saved_at=None):
    """A pending measurement and its direct, audited edit use one physical receipt."""
    from app.services.ledger_core import actual_time

    if head.get("kind") != "measurement" or len(head["parents"]) != 1:
        return None
    pending = events.get(head["parents"][0])
    if (
        not pending
        or pending["evidence"] != head["evidence"]
        or pending["origin"] != head["origin"]
    ):
        return None
    key = head["row_key"]
    result = body["result"]
    observed = result.get("observed_at")
    if observed is None:
        # The standalone firmware reader stamps the original at attachment save.
        # Never infer the measurement time from the edit or the upload.
        if (
            key != "SYS-003"
            or result.get("state") != "completed"
            or not firmware_saved_at
            or body.get("request", {}).get("operation") != "check"
        ):
            return None
        observed = firmware_saved_at
    stamp = instant(observed)
    entries = []
    for event, verdict in ((pending, "待复核"), (head, "通过")):
        entry = (event.get("summary") or {}).get("entry") or {}
        row = entry.get("row") or {}
        if (
            event["kind"] != "measurement"
            or event["row_key"] != key
            or event["sn"] != head["sn"]
            or event["cycle_id"] != head["cycle_id"]
            or body["sn"] not in (event["sn"], (event["summary"].get("sn_source") or {}).get("sn"))
            or event["verdict"] != verdict
            or row.get("verdict") != verdict
            or entry.get("row_key") != key
            or row.get("row_key") != key
            or row.get("source_kind") != "ros2"
            or not entry.get("observed_at")
            or not entry.get("record_id")
            or entry["record_id"] != event.get("legacy_record_id")
            or entry["record_id"] != record_id(entry["observed_at"], row)
            or actual_time(event) != stamp
        ):
            return None
        entries.append(entry)
    old, new = entries
    left, right = old["row"], new["row"]
    text = left.get("actual_result")
    changed = instant(new["observed_at"])
    if (
        not text
        or CUT in text
        or (result.get("observed_at") is None and f"保存时间 {observed}。" not in text)
        or not stamp < changed <= cutoff
        or any(
            left.get(k) != right.get(k)
            for k in left.keys() | right.keys()
            if k not in {"notes", "verdict", "tested_at"}
        )
    ):
        return None
    for tables, files in documents:
        tokens = {
            r["source_token"]
            for r in matching_history([(tables, files)], sha, body, key)
            if r.get("actual_result") == text
            and r.get("verdict") == "待复核"
            and r.get("source_token")
        }
        for edit in tables.get("report_edit_history", []):
            if (
                edit.get("sn") not in (head["sn"], body["sn"])
                or edit.get("row_key") != key
                or edit.get("origin") != "local_edit"
                or not str(edit.get("actor") or "").strip()
                or edit.get("source_token") not in tokens
                or instant(edit["changed_at"]) != changed
            ):
                continue
            before, after = (json.loads(edit[k]) for k in ("before_json", "after_json"))
            if (
                before.get("verdict") == "待复核"
                and after.get("verdict") == "通过"
                and before.get("actual_result") == after.get("actual_result") == text
            ):
                return [pending["event_id"], head["event_id"]]
    return None


def _robot_mirror(tables, sn, entry):
    """Verify both stored representations produced by robot_result_sync._remote_source."""
    key, rid = entry["row_key"], entry["record_id"]
    token = hashlib.sha256(("robot:" + rid).encode()).hexdigest()
    source_id = str(uuid5(NAMESPACE_URL, f"rp1-robot-result:{sn}:{key}:{rid}"))
    cached = [
        row
        for row in tables.get("robot_result_cache", [])
        if row["sn"] == sn and row["row_key"] == key
    ]
    if (
        len(cached) != 1
        or cached[0]["record_id"] != rid
        or cached[0]["observed_at"] != entry["observed_at"]
        or json.loads(cached[0]["payload"]) != entry
    ):
        return False
    for row in tables.get("report_source_history", []):
        if (row.get("sn"), row["row_key"], row.get("source_token"), row["record_id"]) != (
            sn,
            key,
            token,
            source_id,
        ):
            continue
        saved = json.loads(row["snapshot"])
        if (
            saved.get("record_id") == source_id
            and saved.get("source_token") == token
            and saved.get("edited") is False
            and saved.get("evidence_inputs") == [entry]
            and all(
                saved.get(k) == entry["row"][k]
                for k in ("row_key", "sample_id", "verdict", "actual_result", "source_kind")
            )
        ):
            return True
    return False


def _paired_firmware_review(sn, cid, robot, dof, lookup, states, documents, cutoff):
    """A mirrored pair proves the review lineage, never an attachment or an approval."""
    from app.services.ledger_core import actual_time

    head, params = (lookup.get(states.get(key, {}).get("head")) for key in ("SYS-003", "SYS-004"))
    if not head or not params or len(head["parents"]) != 1:
        return None
    pending = lookup.get(head["parents"][0])
    stamp = actual_time(head)
    if (
        not pending
        or not stamp
        or pending["evidence"] != head["evidence"]
        or not head.get("origin")
        or not stamp < cutoff
    ):
        return None
    entries = []
    for e, key, verdict in (
        (pending, "SYS-003", "待复核"),
        (head, "SYS-003", "通过"),
        (params, "SYS-004", "通过"),
    ):
        entry = (e.get("summary") or {}).get("entry") or {}
        row = entry.get("row") or {}
        if (
            e["kind"] != "measurement"
            or e["sn"] != sn
            or e["cycle_id"] != cid
            or e["origin"] != head["origin"]
            or e["verdict"] != verdict
            or e["row_key"] != key
            or entry.get("row_key") != key
            or row.get("row_key") != key
            or row.get("source_kind") != "ros2"
            or row.get("verdict") != verdict
            or row.get("robot_id") != robot
            or row.get("model_dof") != dof
            or row.get("sample_id") != sn
            or not row.get("actual_result")
            or CUT in row["actual_result"]
            or actual_time(e) != stamp
            or not entry.get("observed_at")
            or not entry.get("record_id")
            or entry["record_id"] != e.get("legacy_record_id")
            or entry["record_id"] != record_id(entry["observed_at"], row)
            or not stamp <= instant(entry["observed_at"]) <= cutoff
        ):
            return None
        entries.append(entry)
    old, new, paired = entries
    left, right = old["row"], new["row"]
    if (
        instant(old["observed_at"]) != stamp
        or instant(new["observed_at"]) <= stamp
        or any(
            left.get(k) != right.get(k)
            for k in left.keys() | right.keys()
            if k not in {"notes", "verdict", "tested_at"}
        )
    ):
        return None
    # Both projections must contain the same single observation, with all four
    # fields for each unique CAN address. A matching timestamp alone is insufficient.
    readings = []
    for entry in (new, paired):
        text = entry["row"]["actual_result"]
        times = re.findall(r"观察时间：([^。]+)。", text)
        if (
            len(times) != 1
            or instant(times[0]) != stamp
            or f"回执记录覆盖 {dof}/{dof} 台；检查已返回；观察时间：" not in text
        ):
            return None
        lines = re.findall(
            rf"^({ADDRESS}：型号 [^；\n]+；FW [^；\n]+；HW [^；\n]+；协议 [^。\n]+。)",
            text,
            re.MULTILINE,
        )
        if len(lines) != dof or len({line.split("：")[0] for line in lines}) != dof:
            return None
        readings.append(set(lines))
    if readings[0] != readings[1]:
        return None
    for tables, manifest in documents:
        if (
            manifest.get("cycle_id") == cid
            and manifest.get("robot_id") == robot
            and manifest.get("source_kind") == "ros2"
            and manifest.get("model") == f"{dof}轴"
            and _robot_mirror(tables, sn, new)
            and _robot_mirror(tables, sn, paired)
        ):
            return [pending["event_id"], head["event_id"]]
    return None


def inspect_motors(sn, cid, model, robot, events, states, rows, documents, cutoff):
    from app.services.report_details import motor_details

    dof = int(model[:2])
    lookup = {e["event_id"]: e for e in events}
    checks = {}
    texts = {k: rows.get(k, {}).get("actual_result", "") for k in ("SYS-003", "SYS-004")}
    # Restrict matching to the actual read. Keep the signed event and source history
    # intact for restore_entry, record_id and the operator review comparison.
    texts["SYS-003"], maintenance_at = firmware_measurement(texts["SYS-003"])
    originals = {}
    receipts = (
        list(receipt_files(documents, cid, sn, robot, dof, cutoff, texts))
        if any(texts.values())
        else []
    )
    address_sets = {}
    for code, raw in texts.items():
        state = states.get(code, {})
        if not raw and state.get("verdict") != "通过":
            continue
        event = lookup.get(state.get("head"), {})
        entry = (event.get("summary") or {}).get("entry", event.get("summary") or {})
        if not entry or not raw:
            checks[code] = dict(complete=False, reason=f"{code} 缺少可核验的原始实测")
            continue
        if entry.get("record_id") and (
            entry.get("row_key") != code
            or entry["row"].get("sample_id") != sn
            or entry["row"].get("robot_id") != robot
            or entry["row"].get("model_dof") != dof
            or entry["record_id"] != record_id(entry["observed_at"], entry["row"])
            or event.get("legacy_record_id")
            and event["legacy_record_id"] != entry["record_id"]
        ):
            raise ValueError("电机测量摘要或批次不一致")
        full, body, meta = recover(code, restore_entry(entry, documents), receipts, documents, dof)
        if len(full.encode()) > MAX_MOTOR_SUMMARY_BYTES:
            raise AppError("ledger_motor_size", code + " 单项电机摘要超过 2 MiB", 422)
        if code == "SYS-003" and maintenance_at is not None:
            full, history = firmware_measurement(full)
            # A log cannot establish a pass or hide a later write. Require a matching
            # read-only original, also for legacy summary-only firmware rows.
            if not body or history != maintenance_at or full != raw:
                raise AppError(
                    "ledger_motor_incomplete", "SYS-003 缺少维护后同次读取原件，请核对并同步", 409
                )
            standalone = meta["name"].startswith("motor-firmware-")
            read_at = meta["created_at"] if standalone else body["result"]["observed_at"]
            if not maintenance_at < instant(read_at) <= cutoff:
                raise AppError(
                    "ledger_motor_incomplete", "SYS-003 维护后尚未确认新的只读检查，请复查", 409
                )
        data = motor_details(
            full if code == "SYS-003" else "", full if code == "SYS-004" else "", []
        )
        if code == "SYS-003":
            fw = data["firmware"]
            if body and body["result"]["state"] == "completed":
                fw = firmware_readings(body["result"], dof)
            elif body:
                fw = {
                    m["address"]: m["firmware"]
                    for m in body["result"]["rows"]
                    if field(m.get("firmware"))
                }
            addresses = re.findall(r"(?:^|[；\n])(can[0-3]/[1-7])：", full)
            info = dict(
                expected=dof,
                addresses=len(fw),
                complete=len(fw) == len(addresses) == len(set(addresses)) == dof
                and "摘要已截短" not in full,
            )
            info["reason"] = f"SYS-003 有效固件实测 {len(fw)}/{dof} 台"
            data["firmware"] = fw
        else:
            params = data["params"]
            ranges = sum(all(k in p for k in RANGES) for p in params.values())
            timeouts = data["timeouts"]
            missing = {
                a: (
                    [k for k in RANGES if k not in p]
                    + (["CAN_TIMEOUT"] if p["timeout"] == "—" else [])
                )
                for a, p in params.items()
            }
            addresses = re.findall(r"^(can[0-3]/[1-7])：型号 ", full, re.M)
            info = dict(
                expected=dof,
                addresses=len(params),
                ranges=ranges,
                timeouts=timeouts,
                missing={k: v for k, v in missing.items() if v},
                complete=len(params)
                == len(addresses)
                == len(set(addresses))
                == ranges
                == timeouts
                == dof
                and "摘要已截短" not in full,
            )
            if body:
                info = audit_rows(body["result"], dof, body["request"].get("profile", {}))
            else:
                for addr in params:
                    vals = data["ext"].get(addr, {})
                    absent = sorted(expected_extensions(params[addr]["model"]) - vals.keys())
                    for key in RANGES:
                        span = params[addr].get(key)
                        if span and tuple(map(float, span[:2])) != tuple(map(float, span[2:])):
                            absent.append(key + " 核对不符")
                    if "CAN_TIMEOUT" in vals and params[addr]["timeout"] != vals["CAN_TIMEOUT"]:
                        absent.append("CAN_TIMEOUT 读数冲突")
                    if absent:
                        info["missing"].setdefault(addr, []).extend(absent)
                        info["complete"] = False
            info["reason"] = (
                f"SYS-004 量程 {info['ranges']}/{dof} 台，CAN_TIMEOUT {info['timeouts']}/{dof} 台"
            )
        address_sets[code] = set(addresses)
        info["recovered"] = raw != full
        if body:
            r = body["result"]
            info.update(
                sha256=meta["sha256"],
                request_id=r["request_id"],
                observed_at=r.get("observed_at"),
                profile_version=r.get("profile_version"),
            )
            originals[code] = r
            if info["complete"] and state.get("verdict") == "通过":
                pair_ids = _same_receipt_review(
                    event,
                    lookup,
                    documents,
                    body,
                    meta["sha256"],
                    cutoff,
                    firmware_saved_at=meta["created_at"]
                    if meta["name"].startswith("motor-firmware-")
                    else None,
                )
                if pair_ids:
                    info["same_receipt_review"] = pair_ids
            if code == "SYS-004" and info["complete"] and state.get("verdict") == "通过":
                review = _completed_review(event, lookup, documents, body, meta["sha256"], cutoff)
                if review:
                    info["completed_review"] = review
        if code == "SYS-004" and not info["complete"]:
            info["reason"] += f"，可核验唯一地址 {info['addresses']}/{dof} 台"
            if "摘要已截短" in full:
                info["reason"] += "，历史摘要已截短，未找到同次完整原件"
            if info["addresses"] < dof:
                info["reason"] += f"，缺 {dof - info['addresses']} 台完整型号、版本、量程及扩展参数"
        if not info["complete"] and info.get("missing"):
            info["reason"] += "，缺失 " + "、".join(
                f"{a} {'/'.join(names)}" for a, names in info["missing"].items()
            )
        checks[code] = info
        texts[code] = full
    if (
        len(address_sets) == 2
        and all(v["complete"] for v in checks.values())
        and address_sets["SYS-003"] != address_sets["SYS-004"]
    ):
        checks["SYS-004"].update(complete=False, reason="SYS-003、SYS-004 的实测电机地址集合不一致")
    if (
        "SYS-003" not in originals
        and documents
        and all(
            checks.get(k, {}).get("complete") and states.get(k, {}).get("verdict") == "通过"
            for k in ("SYS-003", "SYS-004")
        )
    ):
        pair = _paired_firmware_review(sn, cid, robot, dof, lookup, states, documents, cutoff)
        if pair:
            checks["SYS-003"]["robot_pair_review"] = pair
    return texts, checks, originals


def enforce(checks, states):
    issues = [
        info["reason"]
        for k, info in checks.items()
        if not info["complete"] and states.get(k, {}).get("verdict") == "通过"
    ]
    if issues:
        raise AppError(
            "ledger_motor_incomplete", "；".join(issues) + "。请同步同次原件或重新只读检查。", 409
        )


def view(facts):
    """Use structured readbacks directly, never format expected as measured."""
    from app.services.report_details import motor_details

    text = facts["motor_texts"]
    m = motor_details(text["SYS-003"], text["SYS-004"], [])
    originals = facts["motor_originals"]
    m["recovered"] = any(x.get("recovered") for x in facts["motor_checks"].values())
    firmware = originals.get("SYS-003")
    if firmware and firmware["state"] == "completed":
        m["firmware"] = firmware_readings(firmware, firmware["dof"])
    result = originals.get("SYS-004")
    if result:
        m["params"] = {}
        m["ext"] = {}
        for row in result["rows"]:
            addr = row["address"]
            p = {
                k: _display(row[v]) if field(row.get(v)) else "—"
                for k, v in (
                    ("model", "model"),
                    ("fw", "firmware"),
                    ("hw", "hardware"),
                    ("protocol", "protocol"),
                )
            }
            p["timeout"] = (
                _display(row["can_timeout_ms"]) if number(row.get("can_timeout_ms")) else "—"
            )
            p["errors"] = len(row.get("errors") or [])
            p["different"] = []
            for key in RANGES:
                values = (row.get("parameters") or {}).get(key) or {}
                if pair(values.get("actual")) and pair(values.get("expected")):
                    p[key] = tuple(_display(x) for x in values["actual"] + values["expected"])
                    if values.get("matches") is not True:
                        p["different"].append(key)
            m["params"][addr] = p
            m["ext"][addr] = {
                k: _measured_value(v)
                for k, v in (row.get("extended_parameters") or {}).items()
                if re.fullmatch(EXT, k)
                and isinstance(v, dict)
                and (number(v.get("actual")) or pair(v.get("actual")))
            }
    m["buses"] = list(dict.fromkeys([*m["firmware"], *m["params"], *m["ext"]]))
    m["extension_keys"] = list(dict.fromkeys(k for e in m["ext"].values() for k in e))
    m["timeouts"] = sum(p["timeout"] != "—" for p in m["params"].values())
    version = re.search(r"工位参数版本 SHA256 ([a-f0-9]{64})", text["SYS-004"])
    m["profile"] = version[1] if version else "—"
    return m


def _motion_review(head, pending, by_id, states):
    """Distinguish an operator review of a recording from an independent retest."""
    from app.services.ledger_core import actual_time

    key = head["row_key"]
    if key not in ("SYS-009", "SYS-010", "SYS-010/walking", "SYS-010/running", "SYS-011"):
        return False
    if (
        pending["verdict"] != "待复核"
        or head["parents"] != [pending["event_id"]]
        or head["evidence"] != pending["evidence"]
    ):
        return False
    when = actual_time(head)
    if not when or actual_time(pending) != when:
        return False
    before, after = (e["summary"]["entry"] for e in (pending, head))
    left, right = before["row"], after["row"]
    if (
        not left.get("actual_result")
        or not right.get("actual_result")
        or right.get("source_kind") != "ros2"
        or not right.get("robot_id")
        or instant(after["observed_at"]) <= instant(before["observed_at"])
    ):
        return False
    for e, entry in ((pending, before), (head, after)):
        if (
            not e["legacy_record_id"]
            or entry.get("record_id") != e["legacy_record_id"]
            or record_id(entry["observed_at"], entry["row"]) != e["legacy_record_id"]
        ):
            return False
    # An audited, direct edit retains the measurement, including any fixed legacy truncation.
    if head["origin"] == pending["origin"] and all(
        left.get(k) == right.get(k)
        for k in left.keys() | right.keys()
        if k not in {"notes", "verdict", "tested_at"}
    ):
        return True
    # The combined row can come from another PC. Its scope is provable independently
    # from the effective measured walking event and explicit no-running decision.
    note = "跑步不适用（当前无跑步策略）。"
    if key != "SYS-010" or right.get("notes") != note:
        return False
    walk, run = (
        by_id.get(states.get(k, {}).get("head")) for k in ("SYS-010/walking", "SYS-010/running")
    )
    if (
        not walk
        or not run
        or walk["kind"] != "measurement"
        or walk["verdict"] != "通过"
        or actual_time(walk) != when
        or run["kind"] != "manual"
        or run["verdict"] != "不适用"
    ):
        return False
    w, r = ((e.get("summary") or {}).get("entry") or {} for e in (walk, run))
    if not w.get("row") or not r.get("row"):
        return False
    return (
        w["row"].get("source_kind") == "ros2"
        and r["row"].get("source_kind") == "human"
        and note in r["row"].get("notes", "").splitlines()
        and instant(w["row"]["ended_at"]) == when
        and max(instant(w["observed_at"]), instant(r["observed_at"]))
        == instant(after["observed_at"])
        and all(
            left.get(k) == right.get(k) == w["row"].get(k) == r["row"].get(k)
            for k in ("robot_id", "sample_id", "model_dof")
        )
    )


def check_retests(events, states, *, motor_checks=None, motion_reviews=None):
    """Do not replace a newer non-pass using an older measurement with a later HLC.
    Explicit manual conflict decisions, voids and controlled board batches keep their rules.
    """
    from app.services.ledger_core import BOARD_GROUP, actual_time

    by_id = {e["event_id"]: e for e in events}
    voided = {p for e in events if e["kind"] == "void" for p in e["parents"]}
    review = (motor_checks or {}).get("SYS-004", {}).get("completed_review")

    def observed(e):
        entry = (e.get("summary") or {}).get("entry") or {}
        row = entry.get("row") or {}
        if "tested_at" in row:
            return actual_time(e)
        if e["row_key"] == "SYS-004":
            stamp = re.search(r"观察时间：([0-9T:+.Z-]+)。", row.get("actual_result", ""))
            if stamp:
                return instant(stamp[1])
        return instant(entry["observed_at"]) if entry.get("observed_at") else None

    for k, state in states.items():
        if k in ("SYS-003", "SYS-004") and state.get("status") == "冲突":
            raise AppError("ledger_stale_pass", k + " 实测身份或回执有冲突，请核对", 409)
        if k in BOARD_GROUP or state.get("verdict") != "通过":
            continue
        head = by_id.get(state.get("head"))
        if not head or head["kind"] != "measurement":
            continue
        pending = list(head["parents"])
        seen = set()
        while pending:
            p = pending.pop()
            if p in seen or p in voided:
                continue
            seen.add(p)
            other = by_id.get(p)
            if not other or other["row_key"] != k or other["kind"] != "measurement":
                continue
            pending.extend(other["parents"])
            if other["verdict"] == "通过":
                continue
            try:
                previous, current = observed(other), observed(head)
                if previous and previous == current and _motion_review(head, other, by_id, states):
                    continue
                motion = (motion_reviews or {}).get(k)
                if (
                    motion
                    and motion.get("added_history")
                    and previous
                    and previous == current
                    and other["verdict"] == "待复核"
                ):
                    approved = by_id.get(motion["reviewed"])
                    if (
                        motion["pending"] == p
                        and motion["head"] == head["event_id"]
                        and head["parents"] == [motion["reviewed"]]
                        and motion["reviewed"] not in voided
                        and approved
                        and approved["verdict"] == "通过"
                        and approved["row_key"] == k
                        and _motion_review(approved, other, by_id, states)
                    ):
                        # Exempt exactly one proven pending ancestor. Its own parents
                        # are still on the stack, including any independent failure.
                        continue
                proof = (motor_checks or {}).get(k, {})
                if (
                    k in ("SYS-003", "SYS-004")
                    and previous
                    and previous == current
                    and other["verdict"] == "待复核"
                    and head["parents"] == [p]
                    and proof.get("complete")
                    and (
                        proof.get("same_receipt_review") == [p, head["event_id"]]
                        or k == "SYS-003"
                        and proof.get("robot_pair_review") == [p, head["event_id"]]
                    )
                ):
                    continue
                if (
                    previous
                    and previous == current
                    and k == "SYS-004"
                    and other["verdict"] == "待复核"
                ):
                    # Only exempt this specific pending ancestor. Continue traversing
                    # its parents so independent, equal-time or newer failures still win.
                    if (
                        review
                        and review[0] == p
                        and review[2] == head["event_id"]
                        and not voided.intersection(review)
                    ):
                        continue
                    # .7 schema-1 mirrors an operator decision as another measurement
                    # carrying the same receipt. A later review is not a failed retest.
                    a = other["summary"]["entry"]
                    b = head["summary"]["entry"]
                    left, right = a["row"], b["row"]
                    if (
                        instant(a["observed_at"]) < instant(b["observed_at"])
                        and all(
                            left.get(field) and left[field] == right.get(field)
                            for field in (
                                "actual_result",
                                "sample_id",
                                "robot_id",
                                "model_dof",
                                "row_key",
                            )
                        )
                        and "观察时间：" in left["actual_result"]
                    ):
                        continue
                if previous and (not current or previous >= current):
                    raise AppError(
                        "ledger_stale_pass", k + " 有更新或同时的未通过实测，请核对复测记录", 409
                    )
            except (ValueError, TypeError, AttributeError, OverflowError):
                raise AppError("ledger_retest_time", k + " 复测时间无法核验", 409) from None
