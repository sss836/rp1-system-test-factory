"""Private backup volume format. Only committed backups can be restored or expired."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path("/backup")
FILES = {"archive": Path("/archive"), "software": Path("/software")}
ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{8}")


def write_json(path, value):
    tmp = path.with_name("." + uuid4().hex + ".tmp")
    with tmp.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def sql(query, snapshot=None):
    if snapshot is not None:
        query = (
            "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;SET TRANSACTION SNAPSHOT '"
            + snapshot
            + "';"
            + query
            + ";COMMIT"
        )
    return subprocess.check_output(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-c", query], text=True
    ).splitlines()


@contextmanager
def database_snapshot():
    proc = subprocess.Popen(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        proc.stdin.write(
            "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT pg_export_snapshot();\n"
        )
        proc.stdin.flush()
        snapshot = proc.stdout.readline().strip()
        if not re.fullmatch(r"[0-9A-Fa-f-]+", snapshot):
            raise ValueError("数据库快照未就绪")
        yield snapshot
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.wait(timeout=30)


def counts(snapshot=None):
    tables = sql(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename", snapshot
    )
    if "alembic_version" not in tables or any(
        not re.fullmatch("[a-z_][a-z0-9_]*", t) for t in tables
    ):
        raise ValueError("数据库不是已迁移的量产库")
    rows = sql(
        " UNION ALL ".join(f"SELECT '{t}',count(*) FROM public.\"{t}\"" for t in tables), snapshot
    )
    return {line.split("|")[0]: int(line.split("|")[1]) for line in rows}


def archive_refs(snapshot=None):
    query = """SELECT json_build_array('archive/' || storage_path,sha256,size_bytes) FROM mfg_result_archives
      UNION ALL SELECT json_build_array('archive/' || trace_path,trace_sha256) FROM mfg_result_archives WHERE trace_path IS NOT NULL
      UNION ALL SELECT json_build_array('archive/' || storage_path,bundle_sha256) FROM mfg_evidence WHERE state='READY'"""
    if sql("SELECT to_regclass('mfg_software_releases') IS NOT NULL", snapshot) == ["t"]:
        query += " UNION ALL SELECT json_build_array('software/' || storage_path,sha256,size_bytes) FROM mfg_software_releases"
    return [json.loads(row) for row in sql(query, snapshot)]


def digest(path):
    with path.open("rb") as f:
        value = hashlib.sha256()
        while block := f.read(2**20):
            value.update(block)
        return value.hexdigest()


def manifest(directory):
    result = {}
    for p in directory.rglob("*"):
        if p.is_symlink() or not (p.is_file() or p.is_dir()):
            raise ValueError("快照不能包含符号链接或特殊文件")
        if p.is_file():
            result[p.relative_to(directory).as_posix()] = digest(p)
    return result


def verify_refs(refs, files, roots):
    for path, sha, *byte_count in refs:
        if path not in files or files[path] != sha:
            raise ValueError("归档数据库哈希与文件清单不符")
        if byte_count:
            volume, name = path.split("/", 1)
            if (roots[volume] / name).stat().st_size != byte_count[0]:
                raise ValueError("数据库登记长度与文件不符")


def complete():
    return sorted(
        p.stem
        for p in (ROOT / "meta").glob("*.json")
        if ID.fullmatch(p.stem) and not p.is_symlink()
    )


def backup():
    os.umask(0o077)
    for name in ("pg", "files", "meta"):
        (ROOT / name).mkdir(exist_ok=True)
    days = int(os.getenv("MFG_BACKUP_DAYS", "30"))
    if days < 1:
        raise ValueError("备份保留期至少一天")
    stamp = datetime.now(timezone.utc)
    key = stamp.strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:8]
    files = ROOT / "files" / key
    files.mkdir(mode=0o700)
    dump = ROOT / "pg" / (key + ".dump")
    previous = complete()
    with database_snapshot() as snapshot:
        totals = counts(snapshot)
        refs = archive_refs(snapshot)
        subprocess.run(["pg_dump", "-Fc", "--snapshot=" + snapshot, "-f", str(dump)], check=True)
        for kind, source in FILES.items():
            options = (
                ["--link-dest=" + str(ROOT / "files" / previous[-1] / kind)] if previous else []
            )
            subprocess.run(
                ["rsync", "-a", "--checksum", *options, str(source) + "/", str(files / kind) + "/"],
                check=True,
            )
    entries = manifest(files)
    verify_refs(refs, entries, {kind: files / kind for kind in FILES})
    meta = {
        "version": 1,
        "backup_id": key,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "counts": totals,
        "dump_sha256": digest(dump),
        "file_sha256": entries,
        "archive_refs": refs,
    }
    write_json(ROOT / "meta" / (key + ".json"), meta)
    cutoff = stamp - timedelta(days=days)
    for old in previous:
        if datetime.strptime(old[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc) >= cutoff:
            continue
        # Only exact, published backup names under this backup volume are eligible.
        (ROOT / "meta" / (old + ".json")).unlink()
        (ROOT / "pg" / (old + ".dump")).unlink()
        shutil.rmtree(ROOT / "files" / old)
    if os.getenv("MFG_BACKUP_OFFSITE") == "true":
        subprocess.run(
            [
                "rsync",
                "-aH",
                "--checksum",
                "--exclude",
                "backup.lock",
                "--exclude",
                "status.json",
                "/backup/",
                "/nas/",
            ],
            check=True,
        )
    write_json(
        ROOT / "status.json", {"ok": True, "backup_id": key, "completed_at": meta["completed_at"]}
    )
    print(key)


def restore(key):
    if not ID.fullmatch(key) or key not in complete():
        raise ValueError("请选择已完成的备份编号")
    if sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'") != ["0"] or any(
        any(p.iterdir()) for p in FILES.values()
    ):
        raise ValueError("恢复目标必须是空数据库和空数据卷")
    meta = json.loads((ROOT / "meta" / (key + ".json")).read_text())
    dump, files = ROOT / "pg" / (key + ".dump"), ROOT / "files" / key
    if (
        meta.get("version") != 1
        or meta.get("backup_id") != key
        or digest(dump) != meta["dump_sha256"]
        or manifest(files) != meta["file_sha256"]
    ):
        raise ValueError("备份内容与 SHA256 清单不符")
    subprocess.run(
        [
            "pg_restore",
            "--exit-on-error",
            "--single-transaction",
            "--no-owner",
            "--no-privileges",
            "--dbname",
            os.environ["PGDATABASE"],
            str(dump),
        ],
        check=True,
    )
    for kind, target in FILES.items():
        subprocess.run(["rsync", "-a", str(files / kind) + "/", str(target) + "/"], check=True)
    actual = {f"{k}/{name}": value for k, p in FILES.items() for name, value in manifest(p).items()}
    if counts() != meta["counts"] or actual != meta["file_sha256"]:
        raise ValueError("恢复后的行数或文件哈希不符")
    verify_refs(archive_refs(), actual, FILES)
    print(
        json.dumps(
            {
                "backup_id": key,
                "tables": len(meta["counts"]),
                "rows": sum(meta["counts"].values()),
                "files": len(actual),
                "archive_refs": len(meta["archive_refs"]),
                "verified": True,
            }
        )
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["backup", "restore"])
    parser.add_argument("id", nargs="?")
    arg = parser.parse_args()
    if arg.action == "restore":
        restore(arg.id or "")
        return
    with (ROOT / "backup.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            backup()
        except Exception as exc:
            write_json(
                ROOT / "status.json",
                {
                    "ok": False,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "error": type(exc).__name__,
                },
            )
            raise


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(
            str(error)
            if isinstance(error, ValueError)
            else f"备份或恢复未完成（{type(error).__name__}）",
            file=sys.stderr,
        )
        sys.exit(1)
