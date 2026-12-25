"""Immutable, cycle-scoped process evidence. Only the final-submit transaction pins report inputs."""

import hashlib
import json
import os
from typing import Annotated, Literal
from uuid import uuid4

from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError
from app.core.record_limits import MOTOR_KEYS
from app.services import robot_ledger as ledger
from app.services.archive_files import path_for, publish, sync_directory
from app.services.business_db import digest, json_value, lock, many, one, query
from pydantic import BaseModel, ConfigDict, Field

BLOCK = 512 * 1024
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class File(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["facts", "segment", "chart", "attachment", "partial"]
    ref: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    name: str = Field(max_length=255)
    item: int = Field(ge=0, le=99)
    size: int = Field(ge=0, le=8 * 1024**3)
    sha256: Hash
    parts: list[Hash] = Field(max_length=16384)


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    cycle_id: str
    robot_id: str = Field(max_length=128)
    source_kind: Literal["ros2", "simulated", "unknown"]
    model: Literal["24轴", "28轴"]
    files: list[File] = Field(min_length=1, max_length=10000)
    missing: list[Annotated[str, Field(max_length=256)]] = Field(max_length=2000)


def scope(sn, n):
    ledger.valid_sn(sn)
    return ledger.core.cycle_id_for(sn, n)


def relative(cid, sha):
    return f"ledger-backup/{digest(cid.encode())}/{sha[:2]}/{sha}"


def block(cid, sha):
    path = path_for(relative(cid, sha))
    if path.is_file() and path.stat().st_size <= BLOCK:
        data = path.read_bytes()
        if digest(data) == sha:
            return data
    raise AppError("backup_damaged", "备份分块缺失或校验失败，请用原工位重新同步", 409)


def missing_blocks(cid, parts):
    missing = []
    for sha in dict.fromkeys(parts):
        try:
            block(cid, sha)
        except AppError as exc:
            if exc.code != "backup_damaged":
                raise
            missing.append(sha)
    return missing


def store_block(conn, cid, sha, data, user):
    """Only bytes matching the original address can be restored. Retain bad media verbatim."""
    if not data or digest(data) != sha:
        raise AppError("backup_digest", "分块校验失败", 422)
    lock(conn, "backup:" + cid + ":" + sha)
    name = relative(cid, sha)
    dest = path_for(name)
    if dest.is_file():
        if not missing_blocks(cid, [sha]):
            return
        held = dest.with_name(sha + ".damaged-" + uuid4().hex)
        os.link(dest, held)
        # Fully publish the repair before atomically switching readers.
        replacement = name + ".repair-" + uuid4().hex
        publish(replacement, data)
        os.replace(path_for(replacement), dest)
        sync_directory(dest.parent)
        audit(
            conn,
            "ledger.block_repair",
            cid,
            actor=user["id"],
            detail={"sha256": sha, "retained": held.name},
        )
    else:
        publish(name, data)


def stream(cid, f):
    total = 0
    h = hashlib.sha256()
    for key in f["parts"]:
        data = block(cid, key)
        if len(data) != min(BLOCK, f["size"] - total):
            raise AppError("backup_size", "分块长度不符", 422)
        h.update(data)
        total += len(data)
        yield data
    if h.hexdigest() != f["sha256"] or total != f["size"]:
        raise AppError("backup_digest", "备份原件校验失败", 422)


def content(cid, f, limit=None):
    if limit is None:
        limit = (192 if f["kind"] == "facts" else 64) * 1024**2
    if f["size"] > limit:
        raise AppError("backup_large", "请从上位机取回完整原件", 413)
    return b"".join(stream(cid, f))


def validate_facts(doc, manifest, sn, *, approved=(), nested=False):
    """Only names from the manufacturing store. No paths, credentials, SQL or whole indexes."""
    tables = doc["tables"]
    known = {
        "sn_models",
        "manual_sample_origin",
        "board_snapshots",
        "board_evidence",
        "board_assessments",
        "calibration_checks",
        "light_observations",
        "calibration_confirmations",
        "wifi_tests",
        "dexhand_checks",
        "estop_pairing_checks",
        "functional_checks",
        "soc_observations",
        "segments",
        "attachments",
        "results",
        "report_source_history",
        "report_edit_history",
        "robot_result_cache",
        "report_edits",
        "robot_sample_binding",
        "dexhand_capture_hashes",
    }
    if (
        set(tables) != known
        or not isinstance(doc["rows"], list)
        or not all(isinstance(r, dict) for r in doc["rows"])
    ):
        raise ValueError
    linked = set()
    for table, records in tables.items():
        if not isinstance(records, list):
            raise TypeError
        for row in records:
            if not isinstance(row, dict) or (
                table != "dexhand_capture_hashes" and row.get("sn", row.get("sample_id")) != sn
            ):
                raise ValueError
            if (
                table in {"board_evidence", "wifi_tests"}
                and digest(row["payload"].encode()) != row["sha256"]
            ):
                raise ValueError
            if table in {"segments", "attachments"}:
                kind = table[:-1]
                ref = row[kind + "_id"]
                info = json.loads(row["manifest" if kind == "segment" else "payload"])
                if info["sn"] != sn or info[kind + "_id"] != ref:
                    raise ValueError
                if kind == "segment" and (
                    info["robot_id"] != manifest["robot_id"]
                    or info["source_kind"] != manifest["source_kind"]
                ):
                    raise ValueError
                linked.add((kind, ref, info["sha256"], info["bytes"]))
    if nested:
        if doc.get("sn_history"):
            raise ValueError
        return linked
    seen = set()
    for old in doc.get("sn_history", []):
        source = old["sn"]
        if source not in approved or source in seen or old["robot_id"] != manifest["robot_id"]:
            raise ValueError
        seen.add(source)
        if any(r["robot_id"] != old["robot_id"] for r in old["tables"]["robot_sample_binding"]):
            raise ValueError
        if any(r["dof"] != int(manifest["model"][:2]) for r in old["tables"]["sn_models"]):
            raise ValueError
        if any(
            e["cycle_id"] != source + "#1" or e["sn"] != source
            for e in ledger.core.merge(old["events"]).values()
        ):
            raise ValueError
        linked.update(validate_facts(old, manifest, source, nested=True))
    listed = {
        (f["kind"], f["ref"], f["sha256"], f["size"])
        for f in manifest["files"]
        if f["kind"] in {"segment", "attachment"}
    }
    if listed - linked or (linked - listed and not manifest["missing"]):
        raise ValueError


def report_tables(doc, manifest, sn, *, approved=()):
    """Read the verified originals in one view. Keep every stored row and hash intact."""
    validate_facts(doc, manifest, sn, approved=approved)
    history = doc.get("sn_history", ())
    if not history:
        return doc["tables"]
    if doc["cycle_id"] != sn + "#1":
        raise ValueError("更正原件轮次不符")
    tables = {k: list(rows) for k, rows in doc["tables"].items()}
    for old in history:
        for name, rows in old["tables"].items():
            tables[name].extend(rows)
    tables["_source_sns"] = frozenset(old["sn"] for old in history)
    return tables


def verified_tables(conn, doc, manifest, sn, cid):
    from app.services import sn_links

    approved = sn_links.sources(conn, sn, cid) if doc.get("sn_history") else ()
    return report_tables(doc, manifest, sn, approved=approved)


def validate_chart(doc):
    if (
        not isinstance(doc["metrics"], dict)
        or not isinstance(doc["trends"], list)
        or not isinstance(doc["events"], list)
    ):
        raise TypeError
    for series in doc["trends"]:
        if (
            not isinstance(series["key"], str)
            or not isinstance(series["points"], list)
            or len(series["points"]) > 120
        ):
            raise ValueError
        if not isinstance(doc["metrics"].get(series["key"]), dict):
            raise TypeError
        for p in series["points"]:
            if (
                len(p) != 7
                or not isinstance(p[0], (int, float))
                or p[0] < 0
                or (p[1] is not None and not isinstance(p[1], (int, float)))
            ):
                raise ValueError
    if not all(isinstance(e, dict) and "detail" in e and "at" in e for e in doc["events"]):
        raise ValueError


def save(conn, sn, n, body, user, station):
    cid = scope(sn, n)
    if body.cycle_id != cid:
        raise AppError("backup_scope", "备份轮次不匹配", 409)
    lock(conn, "ledger:" + sn)
    from app.services import sn_links

    sn_links.guard(conn, sn)
    if body.robot_id:
        sn_links.unique_robot(conn, sn, body.robot_id)
    cycle = ledger.latest_cycle(conn, sn)
    if not cycle and n == 1:
        cycle = ledger.create_cycle(conn, sn, 1, "首份过程备份", user, body.model)
        ledger.refresh_progress(conn, cycle, [])
    if not cycle or cycle["cycle_id"] != cid or cycle["state"] == "CLOSED":
        raise AppError("ledger_cycle_closed", "该轮不可写入，请重新选择", 409)
    robot = (ledger.identity(conn, sn) or {}).get("robot_id")
    previous = many(
        conn,
        "SELECT DISTINCT manifest->>'robot_id' AS robot, manifest->>'source_kind' AS source,manifest->>'model' AS model FROM mfg_ledger_backups WHERE cycle_id=:c",
        c=cid,
    )
    if (
        robot
        and body.robot_id
        and body.robot_id != robot
        or cycle["model"]
        and body.model != cycle["model"]
        or any(
            (p["robot"] and body.robot_id and p["robot"] != body.robot_id)
            or p["model"] != body.model
            or "unknown" not in (p["source"], body.source_kind)
            and p["source"] != body.source_kind
            for p in previous
        )
    ):
        raise AppError("backup_identity", "机器人、机型或来源与本轮档案冲突", 409)
    if not cycle["model"]:
        recorded = ledger.model_of(conn, cycle, ledger.events_for(conn, cid))
        if recorded and recorded != body.model:
            raise AppError("backup_identity", "机型与实测记录不符", 409)
    manifest = body.model_dump()
    seen = set()
    for f in manifest["files"]:
        key = (f["kind"], f["ref"])
        if key in seen or len(f["parts"]) != (f["size"] + BLOCK - 1) // BLOCK:
            raise AppError("backup_invalid", "清单重复或原件长度异常", 422)
        seen.add(key)
        if f["kind"] in ("facts", "chart"):
            try:
                doc = json.loads(content(cid, f))
                if not isinstance(doc, dict) or doc.get("sn") != sn:
                    raise ValueError
                if f["kind"] == "facts" and (
                    doc.get("cycle_id") != cid or not isinstance(doc.get("tables"), dict)
                ):
                    raise ValueError
                if f["kind"] == "chart" and (
                    doc.get("segment_id") != f["ref"]
                    or not any(
                        s["kind"] == "segment"
                        and s["ref"] == f["ref"]
                        and s["sha256"] == doc.get("sha256")
                        for s in manifest["files"]
                    )
                ):
                    raise ValueError
                if f["kind"] == "facts":
                    validate_facts(
                        doc,
                        manifest,
                        sn,
                        approved=sn_links.sources(conn, sn, cid) if doc.get("sn_history") else (),
                    )
                    if f["size"] > 64 * 1024**2:
                        eligible = sum(
                            len(json.dumps(row[k]).encode()) - 2
                            for row in doc["rows"]
                            if isinstance(row.get("row_key"), str) and row["row_key"] in MOTOR_KEYS
                            for k in ("actual_result", "criterion", "notes")
                            if isinstance(row.get(k), str)
                        )
                        if f["size"] - eligible > 64 * 1024**2:
                            raise AppError("backup_large", "普通事实索引超过64 MiB", 413)
                else:
                    validate_chart(doc)
                if not settings().accept_simulated and (
                    body.source_kind == "simulated" or has_simulation(doc)
                ):
                    raise AppError("simulated_not_accepted", "正式环境拒绝模拟来源", 422)
            except (ValueError, RecursionError, TypeError, KeyError, AttributeError):
                raise AppError("backup_invalid", "备份内容与 SN、原件或轮次不一致", 422) from None
        else:
            for _ in stream(cid, f):
                pass
    if ("facts", "index") not in seen or sum(kind == "facts" for kind, _ in seen) != 1:
        raise AppError("backup_invalid", "缺少实测索引", 422)
    fingerprint = digest(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    )
    inserted = query(
        conn,
        """INSERT INTO mfg_ledger_backups(cycle_id,fingerprint,manifest,station,actor)
        VALUES(:c,:d,CAST(:m AS jsonb),:s,:u) ON CONFLICT DO NOTHING""",
        c=cid,
        d=fingerprint,
        m=json_value(manifest),
        s=station,
        u=user["id"],
    ).rowcount
    if inserted:
        audit(
            conn,
            "ledger.backup",
            cid,
            actor=user["id"],
            detail={"fingerprint": fingerprint, "files": len(seen)},
        )
    if not manifest["missing"]:
        # A retry of the same manifest after an event sync attests the new basis.
        # A subsequent station sync cannot extend the reviewed set in place.
        query(
            conn,
            """INSERT INTO mfg_ledger_backup_confirmations
          (cycle_id,fingerprint,basis_digest,identity_digest,fingerprints)
          SELECT :c,:f,:basis,:identity,array_agg(fingerprint ORDER BY recorded_at,fingerprint)
          FROM mfg_ledger_backups WHERE cycle_id=:c AND manifest->'missing'='[]'::jsonb
            AND manifest->>'robot_id'=:robot AND manifest->>'source_kind'=:source
            AND manifest->>'model'=:model ON CONFLICT DO NOTHING""",
            c=cid,
            f=fingerprint,
            robot=body.robot_id,
            source=body.source_kind,
            model=body.model,
            basis=ledger.core.basis_digest(ledger.events_for(conn, cid), cid),
            identity=ledger.core.identity_digest(ledger.identity(conn, sn)),
        )
    return {"fingerprint": fingerprint, "duplicate": not inserted}


def has_simulation(x):
    if isinstance(x, dict):
        return x.get("source_kind") == "simulated" or any(has_simulation(v) for v in x.values())
    if isinstance(x, list):
        return any(has_simulation(v) for v in x)
    if isinstance(x, str) and x.startswith("{") and "simulated" in x:
        try:
            return has_simulation(json.loads(x))
        except ValueError:
            pass
    return False


def search(conn, term):
    return many(
        conn,
        """SELECT c.sn,c.n,c.state,c.cycle_id,c.model,
      coalesce(max(nullif(b.manifest->>'robot_id','')),i.robot_id) AS robot_id,
      count(b.fingerprint) AS backups,max(b.recorded_at) AS latest
      FROM mfg_ledger_cycles c LEFT JOIN mfg_ledger_identity i ON i.sn=c.sn
      LEFT JOIN mfg_ledger_backups b USING(cycle_id)
      WHERE c.sn=:t OR i.robot_id=:t OR EXISTS(SELECT 1 FROM mfg_ledger_backups x
        WHERE x.cycle_id=c.cycle_id AND x.manifest->>'robot_id'=:t)
      GROUP BY c.cycle_id,i.robot_id ORDER BY c.sn,c.n DESC""",
        t=term,
    )


def inventory(conn, cid, report=None):
    return many(
        conn,
        """SELECT b.fingerprint,b.manifest,b.recorded_at,b.station FROM mfg_ledger_backups b
      WHERE b.cycle_id=:c """
        + (
            """AND EXISTS(SELECT 1 FROM mfg_ledger_report_backups r
      WHERE r.cycle_id=b.cycle_id AND r.fingerprint=b.fingerprint AND r.report_id=:r)"""
            if report
            else ""
        )
        + " ORDER BY b.recorded_at,b.fingerprint",
        c=cid,
        r=report,
    )


def batch_keys(conn, cid, parts):
    """Resolve only file positions published in this cycle. No arbitrary block lookup."""
    wanted = set(parts)
    if not 1 <= len(parts) <= 8 or len(wanted) != len(parts):
        raise AppError("backup_invalid", "原件分块请求无效", 422)
    files = many(
        conn,
        """SELECT item->>'sha256' AS sha, item->'parts' AS keys
        FROM mfg_ledger_backups b CROSS JOIN LATERAL
        jsonb_array_elements(b.manifest->'files') item
        WHERE cycle_id=:c AND item->>'sha256'=ANY(:hashes)""",
        c=cid,
        hashes=sorted({sha for sha, _ in parts}),
    )
    by_sha = {f["sha"]: f["keys"] for f in files}
    result = []
    for sha, index in parts:
        keys = by_sha.get(sha, [])
        if not 0 <= index < len(keys):
            raise AppError("backup_missing", "原件分块不存在", 404)
        result.append(keys[index])
    return result


def file_for(conn, cid, sha, display=False):
    f = one(
        conn,
        """SELECT item FROM mfg_ledger_backups b CROSS JOIN LATERAL
       jsonb_array_elements(b.manifest->'files') item WHERE cycle_id=:c AND item->>'sha256'=:d LIMIT 1""",
        c=cid,
        d=sha,
    )
    if not f or display and f["item"]["kind"] not in ("chart", "attachment"):
        raise AppError("backup_missing", "本轮没有该原件", 404)
    return f["item"]


def summarize(records):
    """History contains evidence only. Neither projection nor operator text can grant a pass."""
    rows = {}
    assets = {}
    seen = {}
    warnings = {}
    for snap in records:
        m = snap["manifest"]
        station = snap["station"] or "工位未登记"
        warnings[station] = m["missing"]
        for f in m["files"]:
            sha = f["sha256"]
            if (f["kind"], sha, f["ref"]) in seen:
                continue
            seen[f["kind"], sha, f["ref"]] = True
            if f["kind"] == "facts":
                facts = json.loads(content(m["cycle_id"], f))
                for row in facts.get("rows", []):
                    if not isinstance(row, dict):
                        continue
                    value = {
                        k: str(row.get(k) or "")
                        for k in (
                            "row_key",
                            "test_name",
                            "operator",
                            "started_at",
                            "ended_at",
                            "actual_result",
                            "criterion",
                            "criterion_source",
                            "notes",
                            "verdict",
                            "record_id",
                        )
                    }
                    identity = digest(
                        json.dumps([station, value], ensure_ascii=False, sort_keys=True).encode()
                    )
                    rows.setdefault(identity, dict(value, station=station))
            elif f["kind"] in ("attachment", "chart"):
                assets[(f["kind"], sha, f["ref"])] = dict(f, station=station)
    return {
        "rows": list(rows.values()),
        "files": list(assets.values()),
        "missing": [f"{s} · {w}" for s, items in warnings.items() for w in items],
    }


def details(conn, sn, n):
    cid = scope(sn, n)
    data = ledger.read(conn, sn, cid)
    snaps = inventory(conn, cid)
    result = summarize(snaps)
    robot = (data["identity"] or {}).get("robot_id")
    if (
        robot
        and data.get("model") == "28轴"
        and any(e["row_key"].startswith("SYS-013/") for e in data["events"])
    ):
        from app.services import hand_charts

        states = ledger.core.project(
            data["events"], cid, robot=robot, strict=True, reviewed=data["verified_reviews"]
        )
        result["hand_charts"] = hand_charts.read_charts(
            conn, sn, cid, ledger.core.effective_for_report(states), data["events"], snaps, robot
        )
    ids = {r["record_id"] for r in result["rows"] if r["record_id"]}
    for event in data["events"]:
        row = ledger.summary_row(event)
        if event["legacy_record_id"] in ids:
            # A short legacy copy must never mask the full event (or a different revision).
            if event["row_key"] not in MOTOR_KEYS or any(
                r["record_id"] == event["legacy_record_id"]
                and r["row_key"] == event["row_key"]
                and all(
                    r[k] == str(row.get(k) or "")
                    for k in (
                        "actual_result",
                        "criterion",
                        "criterion_source",
                        "notes",
                        "started_at",
                        "ended_at",
                    )
                )
                and r["verdict"] == event["verdict"]
                for r in result["rows"]
            ):
                continue
        result["rows"].append(
            {
                **{
                    k: str(row.get(k) or "")
                    for k in (
                        "test_name",
                        "operator",
                        "started_at",
                        "ended_at",
                        "actual_result",
                        "criterion",
                        "criterion_source",
                        "notes",
                    )
                },
                "record_id": event["event_id"],
                "row_key": event["row_key"],
                "verdict": event["verdict"],
                "station": event["origin"],
            }
        )
    return {**result, "projects": data["rows"], "sn": sn, "n": n}
