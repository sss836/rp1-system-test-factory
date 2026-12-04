"""HMAC secret shared with the main platform (T5) and the request signature built on it.

- ``X-RP1-Internal-Identity``: the platform's reader asserts a user to mfg-api (site_gateway).
- ``X-RP1-Internal-Request``: the worker signs its calls to the platform's internal APIs. The
  format must match the platform's ``app.services.internal_identity.request_signature``.
"""

import base64
import hashlib
import hmac
from functools import lru_cache
from pathlib import Path

REQUEST_HEADER = "X-RP1-Internal-Request"


@lru_cache
def secret(path):
    value = Path(path).read_bytes().strip()
    if len(value) < 32:
        raise ValueError("internal identity secret too short")
    return value


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def request_signature(key, method, path, body, issued):
    """v1.<issued>.<HMAC-SHA256 over time, method, path and the body's SHA-256>."""
    digest = hashlib.sha256(body).hexdigest()
    message = f"v1\n{issued}\n{method.upper()}\n{path}\n{digest}".encode()
    return f"v1.{issued}.{b64(hmac.new(key, message, hashlib.sha256).digest())}"
