import hashlib
import json
import re
import tarfile
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath

from app.core.errors import AppError

CHUNK = 4 * 1024**2
KINDS = {
    "report_pdf",
    "trace",
    "board_report",
    "motor_receipt",
    "soc_screenshot",
    "dexhand_capture",
    "calibration_check",
    "segment_manifest",
    "segment_key_summary",
    "segment_sqlite",
}


def invalid():
    return AppError("invalid_evidence", "证据包结构、来源或校验值不符", 422)


def safe_name(name):
    return (
        isinstance(name, str)
        and 0 < len(name) <= 512
        and not PureWindowsPath(name).drive
        and not PurePosixPath(name).is_absolute()
        and "\\" not in name
        and all(32 <= ord(c) != 127 for c in name)
        and all(s not in {"", ".", ".."} for s in name.split("/"))
    )


def check_headers(stream, length):
    # tarfile processes PAX and GNU name metadata internally before returning a member.
    # Bound those allocations before handing untrusted headers to the library.
    while stream.tell() < length:
        block = stream.read(512)
        if len(block) != 512:
            raise invalid()
        if block == bytes(512):
            while tail := stream.read(65536):
                if any(tail):
                    raise invalid()
            break
        size = tarfile.nti(block[124:136])
        if size is None or size < 0 or size > length - stream.tell():
            raise invalid()
        typ = block[156:157]
        if typ not in (b"0", b"\0", b"x", b"L") or (typ in (b"x", b"L") and size > 65536):
            raise invalid()
        stream.seek(((size + 511) // 512) * 512, 1)
    stream.seek(0)


def inspect_bundle(stream, length, manifest_sha, archive):
    try:
        check_headers(stream, length)
        with tarfile.open(fileobj=stream, mode="r:") as tar:
            contents = {}
            manifest = None
            for member in tar:
                if (
                    not member.isfile()
                    or member.sparse is not None
                    or not safe_name(member.name)
                    or member.name in contents
                    or len(contents) >= 16384
                    or member.size > length
                ):
                    raise invalid()
                with tar.extractfile(member) as f:
                    if member.name == "manifest.json":
                        if member.size > 4 * 1024**2:
                            raise invalid()
                        raw = f.read()
                        if hashlib.sha256(raw).hexdigest() != manifest_sha:
                            raise invalid()

                        def unique(pairs):
                            result = dict(pairs)
                            if len(pairs) != len(result):
                                raise invalid()
                            return result

                        manifest = json.loads(raw, object_pairs_hook=unique)
                        sha = manifest_sha
                    else:
                        sha = hashlib.file_digest(f, "sha256").hexdigest()
                contents[member.name] = (sha, member.size)
            if (
                not isinstance(manifest, dict)
                or manifest.get("schema") != "rp1.factory-evidence.v1"
            ):
                raise invalid()
            if (
                manifest.get("sample_id") != archive["serial_number"]
                or manifest.get("csv_sha256") != archive["sha256"]
                or not archive["trace_sha256"]
                or manifest.get("trace_sha256") != archive["trace_sha256"]
                or not isinstance(manifest.get("software_version"), str)
                or not manifest["software_version"].strip()
                or datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00")).tzinfo
                is None
            ):
                raise invalid()
            declared = {"manifest.json"}
            if not isinstance(manifest.get("files"), list):
                raise invalid()
            traces = [item["sha256"] for item in manifest["files"] if item.get("kind") == "trace"]
            if traces != [archive["trace_sha256"]]:
                raise invalid()
            for item in manifest["files"]:
                name = item["path"]
                if (
                    name in declared
                    or not safe_name(name)
                    or item.get("kind") not in KINDS
                    or not isinstance(item["sha256"], str)
                    or not re.fullmatch("[a-f0-9]{64}", item["sha256"])
                    or type(item.get("bytes")) is not int
                    or contents.get(name) != (item["sha256"], item["bytes"])
                    or item.get("source_kind") not in {"real", "simulated"}
                    or (archive["source_kind"] == "real" and item["source_kind"] == "simulated")
                ):
                    raise invalid()
                declared.add(name)
            if declared != set(contents):
                raise invalid()
            return manifest
    except (
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        tarfile.TarError,
        UnicodeError,
        RecursionError,
        OSError,
    ) as exc:
        raise invalid() from exc
