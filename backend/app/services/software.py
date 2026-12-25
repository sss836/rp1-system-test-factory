"""Signed release validation and atomic publication adapted from sss836/rp1_test_shn
backend/app/services/hmi_updates.py and backend/app/schemas/hmi_updates.py, 1d1bbca56736d62c0d0e8d1786c086b1ec9e1826.
"""

import base64
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Literal

from app.config import settings
from app.core.audit import audit
from app.core.errors import AppError
from app.services.archive_files import sync_directory
from app.services.business_db import enqueue, json_value, lock, one
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

MAX_PACKAGE = 512 * 1024**2
PRODUCT = r"^[a-z0-9][a-z0-9+.-]{1,99}$"
VERSION = r"^[0-9][0-9A-Za-z.+:~\-]{0,199}$"
PUBLIC = (
    "release_id,product,version,architecture,os_id,os_version,size_bytes,sha256,notes,published_at"
)


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["rp1-hmi-release-v1"]
    release_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    version: str = Field(pattern=VERSION)
    product: str = Field(pattern=PRODUCT)
    package_name: str = Field(pattern=PRODUCT)
    os_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    os_version: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    architecture: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    filename: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._+\-]{0,195}\.deb$")
    size_bytes: int = Field(gt=0, le=MAX_PACKAGE)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    notes: str = Field(max_length=8000)
    published_at: str = Field(max_length=64)

    @field_validator("published_at")
    @classmethod
    def aware(cls, value):
        if datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError("缺少时区")
        return value


def dpkg(args):
    try:
        return subprocess.run(args, capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AppError("package_tool_unavailable", "软件包校验工具不可用", 503) from exc


def valid_version(version):
    return (
        isinstance(version, str)
        and re.fullmatch(VERSION, version)
        and dpkg(["dpkg", "--validate-version", version]).returncode == 0
    )


def compare_part(left, right):
    def order(s):
        if s == "~":
            return -1
        if not s or s.isdigit():
            return 0
        return ord(s) if s.isalpha() else ord(s) + 256

    i = j = 0
    while i < len(left) or j < len(right):
        while (i < len(left) and not left[i].isdigit()) or (
            j < len(right) and not right[j].isdigit()
        ):
            a, b = order(left[i : i + 1]), order(right[j : j + 1])
            if a != b:
                return (a > b) - (a < b)
            i += int(i < len(left))
            j += int(j < len(right))
        end_i = i
        while end_i < len(left) and left[end_i].isdigit():
            end_i += 1
        end_j = j
        while end_j < len(right) and right[end_j].isdigit():
            end_j += 1
        a = left[i:end_i].lstrip("0")
        b = right[j:end_j].lstrip("0")
        if (len(a), a) != (len(b), b):
            return 1 if (len(a), a) > (len(b), b) else -1
        i, j = end_i, end_j
    return 0


def debian_version_compare(left, right):
    def parts(version):
        epoch, sep, rest = version.partition(":")
        upstream, hyphen, revision = (rest if sep else version).rpartition("-")
        return (
            int(epoch) if sep else 0,
            upstream if hyphen else revision,
            revision if hyphen else "0",
        )

    a, b = parts(left), parts(right)
    return (a[0] > b[0]) - (a[0] < b[0]) or compare_part(a[1], b[1]) or compare_part(a[2], b[2])


def check_minimum(conn, current):
    policy = one(
        conn,
        "SELECT min_supported_version FROM mfg_software_policy WHERE product='rp1-monitor-app'",
    )
    minimum = policy and policy["min_supported_version"]
    if minimum and (not valid_version(current) or debian_version_compare(current, minimum) < 0):
        raise AppError("upload_version_too_old", "上位机版本低于最低要求，请先升级", 426)


def parse_manifest(raw, signature):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate key")
        return obj

    try:
        obj = json.loads(raw, object_pairs_hook=unique)
        if isinstance(obj, dict) and set(obj) == {"manifest", "signature"}:
            if obj["signature"] != signature:
                raise ValueError("inconsistent signature")
            obj = obj["manifest"]
        manifest = Manifest.model_validate(obj)
        if manifest.product == "rp1-monitor-app" and not re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+\+[0-9]{8}\.[0-9]+", manifest.version
        ):
            raise ValueError("incompatible desktop release version")
        if manifest.product != manifest.package_name or not valid_version(manifest.version):
            raise ValueError("invalid package identity")
        sig = base64.b64decode(signature, validate=True)
    except (ValueError, ValidationError, TypeError, UnicodeError, RecursionError) as exc:
        raise AppError("invalid_hmi_release", "发布清单格式、版本或签名无效", 422) from exc
    cfg = settings()
    target = " ".join((manifest.os_id, manifest.os_version, manifest.architecture))
    if target not in {s.strip() for s in cfg.release_targets.split(",")}:
        raise AppError("target_not_allowed", "系统版本或架构未在允许列表", 422)
    keypath = cfg.release_public_key_file
    try:
        if not keypath.is_absolute() or keypath.resolve() != keypath:
            raise ValueError("invalid key path")
        with os.fdopen(os.open(keypath, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_size > 16384:
                raise ValueError("invalid key file")
            key = serialization.load_pem_public_key(f.read())
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("invalid key type")
    except (OSError, ValueError) as exc:
        raise AppError("release_key_unavailable", "可信发布公钥不可用", 503) from exc
    try:
        key.verify(sig, json_value(obj).encode())
    except (ValueError, InvalidSignature) as exc:
        raise AppError("invalid_hmi_signature", "发布签名校验失败", 422) from exc
    return manifest


def root_path():
    root = settings().software_root
    repo = Path(__file__).resolve().parents[3]
    archive = settings().archive_root.resolve()
    if (
        not root.is_absolute()
        or root.resolve() != root
        or any(root.is_relative_to(p) or p.is_relative_to(root) for p in (archive, repo))
    ):
        raise AppError("invalid_software_root", "软件卷必须独立配置", 503)
    root.mkdir(parents=True, exist_ok=True, mode=0o750)
    return root


def validate_package(file, manifest, target):
    h = hashlib.sha256()
    size = 0
    with target.open("xb") as out:
        while chunk := file.read(1024**2):
            size += len(chunk)
            if size > manifest.size_bytes:
                raise AppError("hmi_package_size_mismatch", "包长度超过签名声明", 422)
            out.write(chunk)
            h.update(chunk)
        out.flush()
        os.fsync(out.fileno())
    if size != manifest.size_bytes or h.hexdigest() != manifest.sha256:
        raise AppError("hmi_package_checksum_mismatch", "包长度或哈希与签名声明不符", 422)
    info = dpkg(["dpkg-deb", "-f", str(target), "Package", "Version", "Architecture"])
    fields = dict(
        line.split(": ", 1)
        for line in info.stdout.decode(errors="replace").splitlines()
        if ": " in line
    )
    if info.returncode or fields != {
        "Package": manifest.product,
        "Version": manifest.version,
        "Architecture": manifest.architecture,
    }:
        raise AppError("hmi_package_metadata_mismatch", "DEB 包名、版本或架构与清单不符", 422)


def open_package(row):
    root = root_path()
    target = root / row["storage_path"]
    f = None
    try:
        if target.resolve() != target or not target.is_relative_to(root):
            raise ValueError("invalid path")
        f = os.fdopen(os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb")
        info = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size != row["size_bytes"]
            or hashlib.file_digest(f, "sha256").hexdigest() != row["sha256"]
        ):
            raise ValueError("checksum mismatch")
        f.seek(0)
        return f
    except (OSError, ValueError) as exc:
        if f:
            f.close()
        raise AppError("hmi_release_corrupt", "已发布软件文件完整性验证失败", 500) from exc


def publish(conn, file, manifest, signature, user):
    root = root_path()
    m = manifest.model_dump()
    relative = m["release_id"] + "/package.deb"
    with tempfile.TemporaryDirectory(dir=root, prefix=".incoming-") as temp:
        source = Path(temp) / "package.deb"
        validate_package(file, manifest, source)
        lock(conn, "software-publish")
        prior = one(
            conn,
            """SELECT * FROM mfg_software_releases WHERE release_id=:release_id OR
            (product,version,os_id,os_version,architecture)=(:product,:version,:os_id,:os_version,:architecture) LIMIT 1""",
            **m,
        )
        if prior:
            if prior["manifest"] != m or prior["signature"] != signature:
                raise AppError("release_conflict", "发布编号或版本已被占用", 409)
            with open_package(prior):
                pass
            return {k: prior[k] for k in PUBLIC.split(",")}
        target = root / manifest.release_id
        stage = Path(temp) / "release"
        stage.mkdir()
        source.rename(stage / "package.deb")
        (stage / "package.deb").chmod(0o440)
        with (stage / "release.json").open("x") as f:
            f.write(json_value({"manifest": m, "signature": signature}))
            f.flush()
            os.fsync(f.fileno())
        sync_directory(stage)
        if target.exists():
            # An orphan may only be adopted after proving it matches both signed manifest and DEB.
            if (
                target.resolve() != target
                or (target / "release.json").is_symlink()
                or (target / "release.json").read_bytes() != (stage / "release.json").read_bytes()
            ):
                raise AppError("release_conflict", "已有发布目录内容不一致", 409)
            with open_package(m | {"storage_path": relative}):
                pass
        else:
            stage.rename(target)
        sync_directory(root)
        row = one(
            conn,
            f"""INSERT INTO mfg_software_releases(release_id,product,version,os_id,os_version,architecture,
            size_bytes,sha256,manifest,signature,notes,storage_path,published_by,published_at) VALUES(:release_id,:product,
            :version,:os_id,:os_version,:architecture,:size_bytes,:sha256,CAST(:manifest AS jsonb),:signature,:notes,:path,:actor,:published_at)
            RETURNING {PUBLIC}""",
            **m,
            manifest=json_value(m),
            signature=signature,
            path=relative,
            actor=user,
        )
        audit(
            conn,
            "software.publish",
            manifest.release_id,
            actor=user,
            detail={"product": manifest.product, "version": manifest.version},
        )
        if settings().software_publish_alerts_enabled:
            enqueue(
                conn,
                "alert.software_published",
                "software:" + manifest.release_id,
                {"target": manifest.product, "reason": manifest.version},
            )
        return row
