"""Real signed inert DEB and signed release protocol, informed by rp1_test_shn tests/test_hmi_updates.py at 1d1bbca."""

import base64
import gzip
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from app.config import settings
from app.services.business_db import digest, json_value
from app.services.software import debian_version_compare
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

URL = "/api/v1/hmi/updates"
PRODUCT = "rp1-monitor-app"
VERSION = "0.4.7+20261201.1"


def inert_deb(version=VERSION, package=PRODUCT):
    ctrl = f"Package: {package}\nVersion: {version}\nArchitecture: amd64\nMaintainer: Test <test@example.invalid>\nDescription: inert fixture\n"

    def archive(files):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for k, data in files.items():
                h = tarfile.TarInfo(k)
                h.size = len(data)
                tar.addfile(h, io.BytesIO(data))
        return gzip.compress(buf.getvalue(), mtime=0)

    output = bytearray(b"!<arch>\n")
    for name, data in (
        ("debian-binary", b"2.0\n"),
        ("control.tar.gz", archive({"./control": ctrl.encode()})),
        ("data.tar.gz", archive({})),
    ):
        h = f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode()
        output.extend(h + data + (b"\n" if len(data) % 2 else b""))
    return bytes(output)


@pytest.fixture
def release(business_app, tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "public.pem"
    path.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    path.chmod(0o440)
    monkeypatch.setenv("MFG_SOFTWARE_ROOT", str(tmp_path / "software"))
    monkeypatch.setenv("MFG_RELEASE_PUBLIC_KEY_FILE", str(path))
    settings.cache_clear()

    def build(**changes):
        raw = inert_deb()
        m = {
            "schema_version": "rp1-hmi-release-v1",
            "release_id": uuid4().hex,
            "product": PRODUCT,
            "package_name": PRODUCT,
            "filename": "test-fixture.deb",
            "size_bytes": len(raw),
            "sha256": digest(raw),
            "version": VERSION,
            "os_id": "ubuntu",
            "os_version": "24.04",
            "architecture": "amd64",
            "notes": "模拟软件分发验证",
            "published_at": "2026-11-30T01:00:00+08:00",
        } | changes
        return raw, m, key

    return build


def post(client, raw, m, key, signature=None):
    signature = signature or base64.b64encode(key.sign(json_value(m).encode())).decode()
    return client.post(
        URL + "/releases",
        data={"manifest": json.dumps(m), "signature": signature},
        files={"package": ("test.deb", raw, "application/octet-stream")},
    )


@pytest.mark.parametrize(
    "left,right",
    [
        ("1:1.0", "2.0"),
        ("1.2~beta1", "1.2"),
        ("1.0-1", "1.0-2"),
        ("1.0+20261130.10", "1.0+20261130.2"),
        ("1.0a00", "1.0a0"),
        ("1.0", "1.0-0"),
        ("1.0a", "1.0+"),
        ("0:1.0", "1.0"),
    ],
)
def test_debian_order_against_dpkg(left, right):
    expected = next(
        i
        for i, op in ((-1, "lt"), (0, "eq"), (1, "gt"))
        if subprocess.run(["dpkg", "--compare-versions", left, op, right], check=False).returncode
        == 0
    )
    assert debian_version_compare(left, right) == expected


@pytest.mark.parametrize(
    "changed",
    [
        "signature",
        "schema_version",
        "unsupported_desktop_version",
        "missing_product",
        "metadata",
        "size_bytes",
        "sha256",
        "os_version",
    ],
)
def test_invalid_release_keeps_storage_empty(release, business_app, tmp_path, changed):
    client, app, login = business_app
    login("MFG_ADMIN")
    raw, m, key = release()
    signature = None
    if changed == "signature":
        signature = base64.b64encode(bytes(64)).decode()
    elif changed == "schema_version":
        m[changed] = "bad"
    elif changed == "missing_product":
        del m["product"]
    elif changed == "unsupported_desktop_version":
        m["version"] = "3.0~beta1"
        raw = inert_deb(m["version"])
        m["sha256"], m["size_bytes"] = digest(raw), len(raw)
    elif changed == "metadata":
        m["product"] = m["package_name"] = "other-package"
    elif changed == "size_bytes":
        m[changed] += 1
    elif changed == "sha256":
        m[changed] = "0" * 64
    else:
        m[changed] = "22.04"
    result = post(client, raw, m, key, signature)
    assert result.status_code == 422, result.text
    assert not list((tmp_path / "software").glob("*"))


def test_policy_roles_idempotency_revocation_and_checksum(
    release, business_app, sample_export, tmp_path
):
    client, app, login = business_app
    raw, m, key = release()
    path = URL + "/releases/" + m["release_id"]
    assert client.get(path + "/package").status_code == 401
    login("MFG_OPERATOR")
    assert post(client, raw, m, key).status_code == 403
    login("MFG_ADMIN")
    assert post(client, raw, m, key).is_success
    assert post(client, raw, m, key).is_success
    assert post(client, raw, m | {"notes": "changed"}, key).status_code == 409
    assert post(client, raw, m | {"release_id": uuid4().hex}, key).status_code == 409
    args = {
        "product": PRODUCT,
        "os_id": "ubuntu",
        "os_version": "24.04",
        "architecture": "amd64",
        "current_version": "0.1",
    }
    assert client.get(URL + "/latest", params=args).json()["data"]["available"]
    assert not client.get(URL + "/latest", params=args | {"architecture": "arm64"}).json()["data"][
        "available"
    ]
    assert client.put(
        URL + "/policy/" + PRODUCT, json={"min_supported_version": VERSION}
    ).is_success
    assert not client.get(URL + "/latest", params=args).json()["data"]["upload_allowed"]
    info = client.get(URL + "/releases?product=" + PRODUCT).json()["data"]
    assert info["policy_history"][0]["min_supported_version"] == VERSION and len(info["items"]) == 1
    assert client.post(path + "/promote-from-rd").status_code == 501
    meta, csv, _ = sample_export
    headers = {"Content-Type": "text/csv", "Idempotency-Key": "one"}
    for extra in ({}, {"X-RP1-Client-Version": "0.1"}):
        r = client.post(
            "/api/v1/factory/robot-result-archives",
            params=meta,
            content=csv,
            headers=headers | extra,
        )
        assert r.status_code == 426 and r.json()["error"]["code"] == "upload_version_too_old"
    assert client.post(
        "/api/v1/factory/robot-result-archives",
        params=meta,
        content=csv,
        headers=headers | {"X-RP1-Client-Version": VERSION},
    ).is_success
    assert client.put(
        "/api/v1/whole-machine/presence/" + str(uuid4()),
        json={"station_name": "PC-01", "robots": [], "software_version": "0.1"},
    ).is_success
    assert client.get("/api/v1/factory/stations").json()["data"]["items"][0]["below_minimum"]
    assert client.post(path + "/revoke", json={"reason": "合成包撤销"}).is_success
    assert not client.get(URL + "/latest", params=args).json()["data"]["available"]
    assert client.get(path + "/package").content == raw
    login("MFG_OPERATOR")
    assert client.get(path + "/package").status_code == 410
    login("MFG_ADMIN")
    target = tmp_path / "software" / m["release_id"] / "package.deb"
    target.chmod(0o600)
    target.write_bytes(b"corrupt")
    assert client.get(path + "/package").status_code == 500


def test_actual_u4_check_and_stage_over_loopback(release, business_app, tmp_path):
    client, app, login = business_app
    login("MFG_ADMIN")
    raw, m, key = release()
    assert post(client, raw, m, key).is_success
    login("MFG_OPERATOR")
    # Independent process uses the pinned U4 source so M3 continues using its original exporter.
    source = Path(
        os.environ.get("MFG_U4_CHECKOUT", str(Path(__file__).resolve().parents[3] / ".contract-u4"))
    )
    assert (
        subprocess.check_output(["git", "-C", source, "rev-parse", "HEAD"], text=True).strip()
        == "e75da71b5935df9e2f195aa133c22d56431fee95"
    )
    script = """
import json,sys
from http.cookiejar import Cookie
from pathlib import Path
from rp1_monitor.platform_client import PlatformSessionClient
from rp1_monitor import software_update as ota
args=json.load(sys.stdin)
session=PlatformSessionClient(args['url'],allow_http=True,system='MFG')
for name,value in args['cookies'].items():
    session.cookies.set_cookie(Cookie(0,name,value,None,False,'127.0.0.1',False,False,'/',True,False,None,True,None,None,{},False))
session._adopt(session.call('GET','/api/v1/auth/me',public=True))
ota.host_target=lambda:{'os_id':'ubuntu','os_version':'24.04','architecture':'amd64'}
client=ota.UpdateClient(session,Path(args['cache']))
release=client.check().release
assert release.release_id==args['id']
staged=client.stage(release)
assert ota.digest_file(staged.path)==release.sha256
"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(app, lifespan="off", access_log=False, log_level="error")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.01)
            assert server.started
            args = {
                "cookies": dict(client.cookies),
                "cache": str(tmp_path / "cache"),
                "id": m["release_id"],
                "url": "http://127.0.0.1:" + str(sock.getsockname()[1]),
            }
            env = os.environ.copy()
            env["PYTHONPATH"] = str(source / "src")
            result = subprocess.run(
                [sys.executable, "-c", script],
                input=json.dumps(args),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert result.returncode == 0, result.stderr
        finally:
            server.should_exit = True
            thread.join(5)
    assert (tmp_path / "cache" / "releases" / m["release_id"] / "package.deb").read_bytes() == raw


def test_interrupted_stage_preserves_published_version(release, business_app, tmp_path):
    from app.services.software import parse_manifest, publish

    client, app, login = business_app
    uid = login("MFG_ADMIN")
    raw, m, key = release()
    assert post(client, raw, m, key).is_success
    broken = m | {"release_id": uuid4().hex}
    sig = base64.b64encode(key.sign(json_value(broken).encode())).decode()
    manifest = parse_manifest(json.dumps(broken), sig)

    class Interrupted(io.BytesIO):
        def read(self, n):
            if self.tell():
                raise OSError("test stream interrupted")
            return super().read(4)

    with pytest.raises(OSError), app.state.engine.begin() as conn:
        publish(conn, Interrupted(raw), manifest, sig, uid)
    storage = tmp_path / "software"
    assert [p.name for p in storage.iterdir()] == [m["release_id"]]
    assert client.get(URL + "/releases/" + m["release_id"] + "/package").content == raw
