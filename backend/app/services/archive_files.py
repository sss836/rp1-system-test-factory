"""Atomic hard-link publication adapted from rp1_test_shn/backend/app/services/factory_robot_results.py at 1d1bbca."""

import hashlib
import os
import tempfile

from app.config import settings
from app.core.errors import AppError


def path_for(relative):
    root = settings().archive_root
    path = root / relative
    if (
        not root.is_absolute()
        or not path.resolve().is_relative_to(root.resolve())
        or path.resolve() != path
    ):
        raise AppError("invalid_storage_path", "存档路径无效", 500)
    return path


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(relative, data):
    path = path_for(relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        os.fchmod(f.fileno(), 0o440)
        try:
            os.link(f.name, path)
        except FileExistsError:
            if path.stat().st_size != len(data) or path.read_bytes() != data:
                raise AppError("storage_conflict", "已有原件内容冲突", 409)
        sync_directory(path.parent)


def verified_file(relative, size, sha):
    f = path_for(relative).open("rb")
    try:
        if (
            os.fstat(f.fileno()).st_size != size
            or hashlib.file_digest(f, "sha256").hexdigest() != sha
        ):
            raise ValueError("checksum")
        f.seek(0)
        return f
    except BaseException:
        f.close()
        raise
