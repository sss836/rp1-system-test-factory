import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def call(*args):
    subprocess.run(args, check=True, capture_output=True)


def test_private_files_expiry_hostname_and_permissions(tmp_path):
    base = tmp_path / "secrets"
    env = os.environ | {
        "MFG_SECRETS_DIR": str(base),
        "SSL_CERT_FILE": str(base / "tls/fullchain.pem"),
    }

    def check():
        return subprocess.run(
            [str(ROOT / "scripts/deploy.sh"), "--check"], env=env, capture_output=True, text=True
        )

    assert check().returncode
    base.mkdir(mode=0o700)
    tls = base / "tls"
    tls.mkdir(mode=0o700)
    key = tls / "privkey.pem"
    cert = tls / "fullchain.pem"

    def cert_for(days):
        call(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            str(days),
            "-subj",
            "/CN=fixture.invalid",
            "-addext",
            "subjectAltName=DNS:fixture.invalid",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        )
        cert.chmod(0o600)

    cert_for(1)
    private = tmp_path / "release-key"
    public = base / "release-public.pem"
    call("openssl", "genpkey", "-algorithm", "ED25519", "-out", str(private))
    call("openssl", "pkey", "-in", str(private), "-pubout", "-out", str(public))
    public.chmod(0o600)
    fields = "POSTGRES_PASSWORD MFG_DATABASE_URL MFG_FEISHU_APP_ID MFG_FEISHU_APP_SECRET MFG_APPROVAL_CODE_REVIEW MFG_APPROVAL_CODE_RELEASE MFG_CHAT_LINE MFG_CHAT_QA MFG_CHAT_ALERT"
    cfg = base / ".env.prod"
    cfg.write_text(
        "MFG_ENV=prod\nMFG_PUBLIC_BASE_URL=https://fixture.invalid\n"
        + "".join(k + "=synthetic\n" for k in fields.split())
    )
    cfg.chmod(0o600)
    assert check().returncode
    cert_for(30)
    assert check().returncode == 0
    public.chmod(0o644)
    assert check().returncode
    public.chmod(0o600)
    cfg.write_text(cfg.read_text().replace("fixture.invalid", "another.invalid"))
    assert check().returncode
