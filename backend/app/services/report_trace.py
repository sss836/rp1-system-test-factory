"""Operator-only materialization of immutable, report-scoped records. No live-cycle fallback."""

import json
import shutil
import tempfile
from hashlib import sha256
from zipfile import ZIP_DEFLATED, ZipFile

from app.core.errors import AppError
from app.services import ledger_backup as backup
from app.services import ledger_core as core
from app.services.illustrated_inputs import supplement


def check_capacity(snaps, original_size):
    """Budget uncompressed unique files with headroom for ZIP metadata and ledger JSON."""
    files = {
        (f["kind"], f["sha256"]): f["size"] for snap in snaps for f in snap["manifest"]["files"]
    }
    free = shutil.disk_usage(tempfile.gettempdir()).free
    if original_size + sum(files.values()) + 256 * 1024**2 > free:
        raise AppError("trace_space", "追溯归档临时空间不足，请稍后重试", 503)


def verified_events(ctx, events):
    cid = ctx["cycle_id"]
    chosen = supplement(ctx["report_rows"]).get("event_ids")
    if chosen is not None:
        selected = set(chosen)
        events = [e for e in events if e["event_id"] in selected]
    if (
        len(events) != ctx["event_count"]
        or core.basis_digest(events, cid) != ctx["basis_digest"]
        or any(e["cycle_id"] != cid or e["sn"] != ctx["sn"] for e in events)
    ):
        raise AppError("trace_basis", "事件集合与冻结版本不一致，已停止导出", 409)
    for e in events:
        core.normalize(e)
    return events


def manifest_checked(ctx, snap):
    manifest = snap["manifest"]
    canonical = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    if (
        manifest["cycle_id"] != ctx["cycle_id"]
        or sha256(canonical).hexdigest() != snap["fingerprint"]
    ):
        raise AppError("trace_manifest", "冻结证据清单校验失败", 409)
    return manifest


def write_bundle(out, ctx, snaps, events, original, illustrated=None):
    cid = ctx["cycle_id"]
    if (
        cid != core.cycle_id_for(ctx["sn"], ctx["cycle_n"])
        or sha256(original).hexdigest() != ctx["sha256"]
    ):
        raise AppError("trace_original", "报告原件或轮次校验失败", 409)
    events = verified_events(ctx, events)
    inventory = []
    hashes = {}
    report = {
        k: ctx.get(k)
        for k in (
            "id",
            "sn",
            "model",
            "submission_id",
            "revision",
            "cycle_id",
            "submitted_at",
            "archive_id",
            "basis_digest",
            "event_count",
            "report_rows",
            "overall",
            "sha256",
            "size_bytes",
            "station_id",
            "client_version",
            "tester_name",
            "report_uploader",
            "backup_fingerprint",
            "identity_digest",
            "catalog_digest",
            "trace_sha256",
            "csv_sha256",
            "effective_rows",
        )
    }
    # Generated member names only. Preserve client filenames verbatim as data in the index.
    with ZipFile(out, "w", compression=ZIP_DEFLATED, compresslevel=3) as bundle:

        def add(name, data):
            hashes[name] = sha256(data).hexdigest()
            bundle.writestr(name, data)

        def doc(name, obj):
            add(
                name,
                (json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n").encode(),
            )

        if facts := ctx.get("measurements"):
            doc(
                "ledger/measurements.json",
                {k: v for k, v in facts.items() if k != "revision_files"},
            )
            for name, raw in facts.get("revision_files", {}).items():
                if name in ("results.csv", "results.trace.json"):
                    add("archive/" + name, raw.encode())
            if ctx.get("revises_id"):
                doc(
                    "ledger/revision.json",
                    {k: ctx[k] for k in ("revises_id", "preview_digest", "revision_reason")},
                )
        if ctx.get("backup_fingerprint"):
            from app.services.archive_files import path_for, verified_file

            for path, local, sha in (
                ("archive/results.csv", ctx["csv_path"], ctx["csv_sha256"]),
                ("archive/results.trace.json", ctx["trace_path"], ctx["trace_sha256"]),
            ):
                try:
                    with verified_file(local, path_for(local).stat().st_size, sha) as stream:
                        add(path, stream.read())
                except (OSError, ValueError) as exc:
                    raise AppError("trace_original", "归档原件或清单校验失败", 409) from exc
        add("report/original.pdf", original)
        if illustrated is not None:
            add("report/illustrated.pdf", illustrated)
        doc("ledger/submission.json", report)
        doc("ledger/events.json", events)
        # One exact canonical byte stream per immutable revision, verifiable by summary_sha256.
        for event in events:
            if event["row_key"] in core.MOTOR_KEYS and event.get("summary") is not None:
                add(
                    f"ledger/motors/{event['row_key']}/{event['event_id']}.json",
                    core.canonical(event["summary"]),
                )
        for i, snap in enumerate(snaps, 1):
            manifest = manifest_checked(ctx, snap)
            doc(f"manifests/{i:03d}.json", snap)
            for f in manifest["files"]:
                digest = f["sha256"]
                suffix = {
                    "facts": "json",
                    "attachment": "bin",
                    "segment": "bin",
                    "chart": "json",
                    "partial": "bin",
                }[f["kind"]]
                if f["kind"] == "attachment" and f["name"].lower().endswith(".json"):
                    suffix = "json"
                name = f"evidence/{f['kind']}/{digest}.{suffix}"
                inventory.append(
                    dict(
                        snapshot=i,
                        station=snap["station"],
                        ref=f["ref"],
                        original_name=f["name"],
                        kind=f["kind"],
                        size=f["size"],
                        sha256=digest,
                        path=name,
                    )
                )
                if name in hashes:
                    continue
                with bundle.open(name, "w", force_zip64=True) as dest:
                    for chunk in backup.stream(cid, f):
                        dest.write(chunk)
                hashes[name] = digest
        doc("index.json", dict(report_id=ctx["id"], cycle_id=cid, files=inventory))
        add(
            "README.txt",
            (
                "RP1 整机测试追溯归档\n"
                "report 目录保留冻结原报告，illustrated.pdf 如存在为同一提交的图文副本。\n"
                "ledger 包含原始事件和冻结项目。manifests 按工位保留快照、分块及缺件清单。\n"
                "index.json 通过路径、摘要、原文件名和 ref 关联证据。相同内容只存储一次。\n"
                "facts 为完整工位记录，segment 为原始运动数据，chart 包含全量指标、采样趋势与事件，attachment 为原始附件。\n"
                "在解压后的目录执行 sha256sum --check SHA256SUMS 核对全部文件。仅限授权人员查阅。\n"
            ).encode(),
        )
        bundle.writestr("SHA256SUMS", "".join(f"{v}  {k}\n" for k, v in sorted(hashes.items())))
