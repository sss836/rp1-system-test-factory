"""Offline, explicit import of 060 factory facts using a read-only source snapshot."""

import argparse
import hashlib
import os
import sys
from collections import defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import create_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.core.audit import audit
from app.core.errors import AppError
from app.services.business_db import json_value, lock, many, one, query
from app.services.production import recompute
from app.services.result_csv import MAX_CSV_BYTES, parse_result_csv
from app.services.results import instant


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_bytes(folder, uid):
    path = folder / (str(UUID(str(uid))) + ".csv")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CSV_BYTES:
        raise ValueError("归档文件缺失、链接或超限")
    with path.open("rb") as stream:
        raw = stream.read(MAX_CSV_BYTES + 1)
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError("归档文件超限")
    return raw


def archives(src):
    return many(
        src,
        """SELECT id,public_id,source_id,robot_id,owner_id,protocol,source_kind,serial_number,model,
        filename,size_bytes,sha256,verified,completed,reason,columns,row_count,status,revision,previous_archive_id,created_at
        FROM integration.robot_result_archive a WHERE protocol='reliability_v1'
        AND COALESCE(to_jsonb(a)->>'data_domain','FACTORY') IN ('FACTORY','MFG')
        AND COALESCE(to_jsonb(a)->>'domain','FACTORY') IN ('FACTORY','MFG') ORDER BY id""",
    )


def facts(src, a):
    rows = many(
        src,
        """SELECT id,source_id,record_id,version,serial_number,model,suite,level,case_code,
        original_check_id,test_name,verdict,cell_values,row_sha256,created_at,
        encode(sha256(convert_to(cell_values::text,'UTF8')),'hex') AS checked_row_sha256
        FROM integration.robot_result_row WHERE archive_id=:id ORDER BY id""",
        id=a["id"],
    )
    review = one(
        src,
        """SELECT archive_id,revision,actor_id,decision,reason,created_at
        FROM integration.robot_result_review WHERE archive_id=:id""",
        id=a["id"],
    )
    station = one(
        src,
        "SELECT source_id,owner_id,created_at FROM integration.robot_result_source WHERE source_id=:source",
        source=a["source_id"],
    )
    binding = one(
        src,
        """SELECT source_id,robot_id,serial_number,model,station_name,source_kind,online,data_fresh,
        observed_at,last_seen_at FROM integration.factory_robot_presence WHERE source_id=:source AND robot_id=:robot""",
        source=a["source_id"],
        robot=a["robot_id"],
    )
    return dict(archive=a, rows=rows, review=review, source=station, binding=binding)


def validate(a, f, raw):
    if sha(raw) != a["sha256"] or len(raw) != a["size_bytes"]:
        raise ValueError("file_hash_mismatch")
    parsed = parse_result_csv(raw, a["source_id"], a["source_kind"])
    by_id = {r["record_id"]: r["values"] for r in parsed["rows"]}
    if (
        len(f["rows"]) != len(by_id)
        or a["row_count"] != len(by_id)
        or any(
            by_id.get(r["record_id"]) != r["cell_values"]
            or r["row_sha256"] != r["checked_row_sha256"]
            or r["suite"] != "SYS"
            or r["version"] < 1
            for r in f["rows"]
        )
        or parsed["columns"] != a["columns"]
        or parsed["serial_number"] != a["serial_number"]
        or parsed["model"] != a["model"]
        or not a["verified"]
        or not a["completed"]
        or not f["source"]
        or not f["binding"]
    ):
        raise ValueError("source_fact_mismatch")
    if (
        a["status"] in {"APPROVED", "REJECTED"}
        and (f["review"] or {}).get("decision")
        != {"APPROVED": "APPROVE", "REJECTED": "REJECT"}[a["status"]]
    ):
        raise ValueError("review_history_mismatch")


def scan(src, source_files, include_simulated):
    items, conflicts, simulated = [], [], 0
    models, pending = defaultdict(set), defaultdict(list)
    for a in archives(src):
        if a["source_kind"] == "simulated":
            simulated += 1
            if not include_simulated:
                continue
        uid = str(a["public_id"])
        f = facts(src, a)
        if any(r["suite"] != "SYS" for r in f["rows"]):
            continue
        item = {
            "archive_id": uid,
            "source_archive_id": a["id"],
            "sn": a["serial_number"],
            "model": a["model"],
            "sha256": a["sha256"],
            "source_kind": a["source_kind"],
            "facts_sha256": sha(json_value(f).encode()),
            "row_versions": [[r["id"], r["record_id"], r["version"]] for r in f["rows"]],
            "review": None
            if not f["review"]
            else {k: f["review"][k] for k in ("revision", "decision", "actor_id")},
            "source_id": a["source_id"],
            "robot_id": a["robot_id"],
            "error": None,
        }
        try:
            validate(a, f, file_bytes(source_files, uid))
        except (OSError, ValueError, AppError) as error:
            item["error"] = (
                str(error)
                if isinstance(error, ValueError)
                else getattr(error, "code", "file_unavailable")
            )
        models[a["serial_number"]].add(a["model"])
        if a["status"] == "PENDING":
            pending[a["serial_number"]].append(uid)
        items.append(item)
    for sn, values in sorted(models.items()):
        if len(values) > 1:
            conflicts.append({"sn": sn, "reason": "multiple_models"})
        if len(pending[sn]) > 1:
            conflicts.append({"sn": sn, "reason": "multiple_pending_archives"})
    return {
        "schema": "rp1.legacy-factory-import.v1",
        "include_simulated": include_simulated,
        "total": len(items),
        "simulated": simulated,
        "hash_mismatches": sum(i["error"] == "file_hash_mismatch" for i in items),
        "conflicts": conflicts,
        "items": items,
    }


def publish_copy(root, relative, raw):
    file = root / relative
    if file.resolve() != file or not file.is_relative_to(root):
        raise ValueError("目标归档路径无效")
    file.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=file.parent) as staging:
        staging.write(raw)
        staging.flush()
        os.fchmod(staging.fileno(), 0o440)
        os.fsync(staging.fileno())
        try:
            os.link(staging.name, file)
        except FileExistsError:
            if not file.is_file() or file.stat().st_size != len(raw) or file.read_bytes() != raw:
                raise ValueError("目标原件冲突")
    fd = os.open(file.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def legacy_actor(conn, original):
    # Disabled namespace preserves source database IDs without creating an active identity.
    name = "legacy:060:" + str(original)
    uid = str(uuid5(NAMESPACE_URL, "rp1-mfg:" + name))
    query(
        conn,
        """INSERT INTO mfg_users(id,open_id,name,active) VALUES(:id,:origin,:name,false)
        ON CONFLICT(id) DO NOTHING""",
        id=uid,
        origin=name,
        name="历史平台账号 " + str(original),
    )
    row = one(conn, "SELECT open_id,active FROM mfg_users WHERE id=:id", id=uid)
    if not row or row["open_id"] != name or row["active"]:
        raise ValueError("历史账号映射冲突")
    return uid


def import_one(conn, f, batch, digest, relative):
    a = f["archive"]
    station = f["source"]
    user = legacy_actor(conn, a["owner_id"])
    station_user = legacy_actor(conn, station["owner_id"])
    query(
        conn,
        """INSERT INTO mfg_stations(source_id,name,bound_user_id,first_seen_at)
        VALUES(:source,:name,:owner,:created) ON CONFLICT(source_id) DO NOTHING""",
        source=a["source_id"],
        name=f["binding"]["station_name"],
        owner=station_user,
        created=station["created_at"],
    )
    query(
        conn,
        """INSERT INTO mfg_result_archives(id,source_id,robot_id,serial_number,model,source_kind,
        filename,size_bytes,sha256,storage_path,submitted_by,submitted_at,reason,status,revision)
        VALUES(:public_id,:source_id,:robot_id,:serial_number,:model,:source_kind,:filename,:size_bytes,
        :sha256,:path,:owner,:created_at,:reason,:status,:revision)""",
        **a,
        path=relative,
        owner=user,
    )
    for row in f["rows"]:
        c = row["cell_values"]
        query(
            conn,
            """INSERT INTO mfg_result_rows(archive_id,record_id,row_key,case_code,level,source_id_col,test_name,
            started_at,ended_at,operator,actual_result,criterion,verdict,notes,row_version,cells)
            VALUES(:uid,:record,:key,:code,:level,:src,:name,:start,:end,:operator,:actual,:criterion,:verdict,:notes,:v,CAST(:cells AS jsonb))""",
            uid=a["public_id"],
            record=c[0],
            key=c[7] + ("/" + c[8] if c[6] == "子项" else ""),
            code=c[7],
            level=c[6],
            src=c[8],
            name=c[9],
            start=instant(c[10]),
            end=instant(c[11]),
            operator=c[12],
            actual=c[13],
            criterion=c[14],
            verdict=c[15],
            notes=c[16],
            v=row["version"],
            cells=json_value(c),
        )
    query(
        conn,
        """INSERT INTO mfg_legacy_records VALUES(:id,:batch,:original,:hash,CAST(:facts AS jsonb))""",
        id=a["public_id"],
        batch=batch,
        original=a["id"],
        hash=digest,
        facts=json_value(f),
    )


def execute(conn, src, source_files, root, report, checksum):
    if (
        root == source_files
        or root.is_relative_to(source_files)
        or source_files.is_relative_to(root)
    ):
        raise ValueError("新旧归档目录必须完全分开")
    if query(
        conn, "SELECT to_regclass('integration.robot_result_archive') IS NOT NULL"
    ).scalar_one():
        raise ValueError("目标包含原可靠性平台表，已拒绝写入")
    if report["conflicts"] or any(i["error"] for i in report["items"]):
        raise ValueError("预览包含冲突或校验错误")
    lock(conn, "legacy-factory-import")
    batch = one(conn, "SELECT id FROM mfg_legacy_batches WHERE report_sha256=:sha", sha=checksum)
    batch_id = batch["id"] if batch else uuid4()
    if not batch:
        query(
            conn,
            "INSERT INTO mfg_legacy_batches(id,report_sha256,summary) VALUES(:id,:hash,CAST(:s AS jsonb))",
            id=batch_id,
            hash=checksum,
            s=json_value({k: v for k, v in report.items() if k != "items"}),
        )
    source = {str(a["public_id"]): a for a in archives(src)}
    changed = set()
    inserted = skipped = 0
    for item in report["items"]:
        uid = item["archive_id"]
        a = source[uid]
        raw = file_bytes(source_files, uid)
        f = facts(src, a)
        validate(a, f, raw)
        if sha(json_value(f).encode()) != item["facts_sha256"]:
            raise ValueError("源记录在两次核验之间变化")
        relative = "legacy-060/" + uid + ".csv"
        existing = one(
            conn,
            """SELECT a.storage_path,a.sha256,h.facts_sha256 FROM mfg_result_archives a
            LEFT JOIN mfg_legacy_records h ON h.archive_id=a.id WHERE a.id=:id""",
            id=uid,
        )
        if existing:
            path = root / relative
            if (
                existing["facts_sha256"] != item["facts_sha256"]
                or existing["storage_path"] != relative
                or existing["sha256"] != a["sha256"]
                or path.resolve() != path
                or not path.is_file()
                or path.stat().st_size != len(raw)
                or path.read_bytes() != raw
            ):
                raise ValueError("已有目标记录或文件冲突")
            skipped += 1
        else:
            publish_copy(root, relative, raw)
            import_one(conn, f, batch_id, item["facts_sha256"], relative)
            inserted += 1
            changed.add(a["serial_number"])
        if (
            query(
                conn, "SELECT count(*) FROM mfg_result_rows WHERE archive_id=:id", id=uid
            ).scalar_one()
            != a["row_count"]
        ):
            raise ValueError("迁移后行数核对失败")
    for sn in sorted(changed):
        recompute(conn, sn)
    summaries = [
        one(
            conn,
            "SELECT sn,model,binding_state,summary_state,counts,release_state FROM mfg_units WHERE sn=:sn",
            sn=sn,
        )
        for sn in sorted({i["sn"] for i in report["items"]})
    ]
    result = {
        "imported": inserted,
        "skipped": skipped,
        "verified": len(report["items"]),
        "units": summaries,
    }
    if not batch:
        audit(
            conn,
            "migration.legacy060",
            str(batch_id),
            detail={"report_sha256": checksum, "imported": inserted},
        )
    return result


def run(args):
    root = Path(args.source_files).resolve(strict=True)
    src_engine = create_engine(os.environ["MFG_LEGACY_SOURCE_URL"], hide_parameters=True)
    try:
        with (
            src_engine.connect().execution_options(isolation_level="REPEATABLE READ") as src,
            src.begin(),
        ):
            src.exec_driver_sql("SET TRANSACTION READ ONLY")
            report = scan(src, root, args.include_simulated)
            raw = (json_value(report) + "\n").encode()
            checksum = sha(raw)
            if not args.execute:
                with args.report.open("xb") as out:
                    os.fchmod(out.fileno(), 0o600)
                    out.write(raw)
                return {
                    "report_sha256": checksum,
                    "total": report["total"],
                    "conflicts": report["conflicts"],
                    "hash_mismatches": report["hash_mismatches"],
                }
            if not args.confirm or args.report.read_bytes() != raw or args.confirm != checksum:
                raise ValueError("确认码或当前源数据与已保存的 dry-run 报告不一致")
            if not args.destination_files:
                raise ValueError("执行时必须给出新证据目录")
            dst = create_engine(os.environ["MFG_DATABASE_URL"], hide_parameters=True)
            try:
                with dst.begin() as conn:
                    return execute(
                        conn,
                        src,
                        root,
                        Path(args.destination_files).resolve(strict=True),
                        report,
                        checksum,
                    )
            finally:
                dst.dispose()
    finally:
        src_engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm")
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--source-files", required=True)
    parser.add_argument("--destination-files")
    parser.add_argument("--include-simulated", action="store_true")
    try:
        print(json_value(run(parser.parse_args())))
    except Exception as exc:
        # Driver errors may contain connection metadata and source values.
        print(
            str(exc)
            if isinstance(exc, ValueError)
            else f"历史归档迁移失败（{type(exc).__name__}）",
            file=sys.stderr,
        )
        sys.exit(1)
