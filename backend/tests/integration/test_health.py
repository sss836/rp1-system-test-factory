from app.config import settings
from app.main import app
from fastapi.testclient import TestClient


def test_health_and_not_ready(monkeypatch):
    monkeypatch.setenv(
        "MFG_DATABASE_URL", "postgresql+psycopg://invalid@127.0.0.1:1/missing?connect_timeout=1"
    )
    monkeypatch.setenv("MFG_PUBLIC_BASE_URL", "https://localhost")
    settings.cache_clear()
    try:
        with TestClient(app) as client:
            response = client.get("/healthz")
            assert response.status_code == 200 and response.headers["X-Request-ID"]
            assert client.get("/readyz").status_code == 503
    finally:
        settings.cache_clear()
