"""Validate private deployment inputs without sourcing or printing secrets."""

import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

REQUIRED = (
    "POSTGRES_PASSWORD",
    "MFG_DATABASE_URL",
    "MFG_FEISHU_APP_ID",
    "MFG_FEISHU_APP_SECRET",
    "MFG_APPROVAL_CODE_REVIEW",
    "MFG_APPROVAL_CODE_RELEASE",
    "MFG_CHAT_LINE",
    "MFG_CHAT_QA",
    "MFG_CHAT_ALERT",
)


def verify(path, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (
        not valid
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
    ):
        raise ValueError(f"请核对 {path.name} 的所有者、类型和权限")


def settings(path):
    content = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, val = line.partition("=")
        if not sep or not re.fullmatch("[A-Z][A-Z_0-9]*", key) or key in content:
            raise ValueError("环境文件中存在无效或重复的键")
        content[key] = val.strip().strip("'").strip('"')
    return content


def check(private):
    verify(private, True)
    verify(private / "tls", True)
    files = [
        private / n
        for n in (".env.prod", "tls/fullchain.pem", "tls/privkey.pem", "release-public.pem")
    ]
    for f in files:
        verify(f)
    env, cert, key, release = files
    cfg = settings(env)
    absent = [k for k in REQUIRED if not cfg.get(k) or cfg[k].startswith(("replace_", "<"))]
    if absent:
        raise ValueError("缺少正式配置项 " + ", ".join(absent))
    if cfg.get("MFG_ENV") != "prod" or cfg.get("MFG_ACCEPT_SIMULATED", "false").lower() != "false":
        raise ValueError("部署需使用 prod 环境并关闭模拟数据接收")
    public = urlsplit(cfg.get("MFG_PUBLIC_BASE_URL", ""))
    if (
        public.scheme != "https"
        or not public.hostname
        or public.username
        or public.password
        or public.path not in ("", "/")
        or public.query
        or public.fragment
    ):
        raise ValueError("需要正式 HTTPS 域名")
    if (
        cfg.get("MFG_FEISHU_EVENT_SOURCE", "ws") != "ws"
        or cfg.get("MFG_FEISHU_BASE_URL", "https://open.feishu.cn") != "https://open.feishu.cn"
    ):
        raise ValueError("请核对生产飞书服务地址和长连接配置")

    def openssl(*args):
        return subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True).stdout

    openssl("x509", "-in", cert, "-checkend", "604800", "-noout")
    # openssl x509 -checkhost may exit zero on mismatch, so verify via verify -verify_hostname.
    san = openssl("x509", "-in", cert, "-noout", "-ext", "subjectAltName")
    if b"DNS:" not in san or b"does match" not in openssl(
        "x509", "-in", cert, "-noout", "-checkhost", public.hostname
    ):
        raise ValueError("证书 SAN 与正式域名不匹配")
    if openssl("x509", "-in", cert, "-pubkey", "-noout") != openssl(
        "pkey", "-in", key, "-pubout", "-passin", "pass:"
    ):
        raise ValueError("TLS 私钥与证书不匹配")
    openssl("verify", "-verify_hostname", public.hostname, "-untrusted", cert, cert)
    if b"ED25519" not in openssl("pkey", "-pubin", "-in", release, "-text_pub", "-noout").upper():
        raise ValueError("软件发布公钥必须为 Ed25519")
    return public.geturl().rstrip("/")


if __name__ == "__main__":
    try:
        print(check(Path(sys.argv[1])))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(
            str(error)
            if isinstance(error, (OSError, ValueError))
            else "证书或密钥无效，或证书七日内到期",
            file=sys.stderr,
        )
        sys.exit(1)
