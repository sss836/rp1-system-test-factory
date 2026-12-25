from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MFG_")
    database_url: SecretStr
    public_base_url: str
    auth_proxy_host: str = ""
    session_hours: int = Field(default=12, ge=1)
    feishu_app_id: str = ""
    feishu_app_secret: SecretStr = SecretStr("")
    feishu_base_url: str = "https://open.feishu.cn"
    feishu_accounts_url: str = "https://accounts.feishu.cn"
    feishu_jssdk_url: str = "https://lf-scm-cn.feishucdn.com/lark/op/h5-js-sdk-1.5.48.js"
    accept_simulated: bool = False
    archive_root: Path = Path("/var/lib/rp1-mfg/archive")
    evidence_max_bytes: int = Field(default=4 * 1024**3, gt=0)
    software_root: Path = Path("/var/lib/rp1-mfg/software")
    release_public_key_file: Path = Path("/run/secrets/mfg_release_public_key.pem")
    release_targets: str = "ubuntu 24.04 amd64"
    software_publish_alerts_enabled: bool = True
    bootstrap_admins: str = ""
    # Shared HMAC secret for the platform reader's X-RP1-Internal-Identity (site mode only).
    internal_identity_secret_file: Path | None = None
    # Site worker: the platform's signed Feishu identity lookup decides who may approve (T15).
    # Empty (standalone deployment): mfg_users and mfg_user_roles decide.
    approver_lookup_url: str = ""
    # feishu_approval: native Feishu approvals (needs MFG_APPROVAL_CODE_* and approval-forms.json).
    # off: no approval tasks, definitions, subscriptions or connector heartbeat check; archives
    # stay PENDING until another review channel is enabled.
    approval_channel: Literal["feishu_approval", "off"] = "feishu_approval"
    # Station offline/online and version cards. System alerts are not affected.
    station_alerts_enabled: bool = True
    running_test_enabled: bool = False
    env: Literal["dev", "test", "prod"] = "dev"

    @property
    def native_approvals(self):
        return self.approval_channel == "feishu_approval"

    @model_validator(mode="after")
    def production_settings(self):
        if self.env == "prod" and self.accept_simulated:
            raise ValueError("生产环境禁止接收模拟数据")
        if self.approver_lookup_url:
            if not self.approver_lookup_url.startswith(("http://", "https://")):
                raise ValueError("MFG_APPROVER_LOOKUP_URL 必须是 http(s) 地址")
            if not self.internal_identity_secret_file:
                raise ValueError("MFG_APPROVER_LOOKUP_URL 需要 MFG_INTERNAL_IDENTITY_SECRET_FILE")
        return self


@lru_cache
def settings() -> Settings:
    return Settings()
