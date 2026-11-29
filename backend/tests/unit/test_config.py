import pytest
from app.config import Settings
from pydantic import ValidationError


def test_settings(monkeypatch):
    monkeypatch.delenv("MFG_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MFG_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings()
    config = Settings(
        database_url="postgresql://test",
        public_base_url="https://localhost",
        feishu_app_secret="a-test-value",
    )
    assert "a-test-value" not in repr(config)
