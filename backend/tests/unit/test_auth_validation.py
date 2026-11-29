import pytest
from app.api.routes.auth_feishu import local_path, loopback
from app.core.errors import AppError


@pytest.mark.parametrize(
    "path", ["//elsewhere", "/%5cfoo", "/%2f%2fexample", "https://localhost", "/x\nredirect"]
)
def test_next_rejected(path):
    with pytest.raises(AppError):
        local_path(path)


@pytest.mark.parametrize(
    "uri",
    [
        "http://localhost:1030/cb",
        "http://127.0.0.1:1023/cb",
        "http://127.0.0.1:65536/cb",
        "http://127.0.0.1:1030/cb?x=1",
        "http://127.0.0.1:1030/other",
    ],
)
def test_wrong_loopback(uri):
    with pytest.raises(AppError):
        loopback(uri)
