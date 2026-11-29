import json
import logging
import re
from datetime import UTC, datetime


class SecretRegistry:
    def __init__(self):
        self.values = set()

    def add(self, value):
        if value:
            self.values.add(str(value))

    def scrub(self, text):
        for value in sorted(self.values, key=len, reverse=True):
            text = text.replace(value, "***")
        text = re.sub(
            r"(postgres(?:ql)?(?:\+\w+)?://[^:\s/@]+:)[^@\s]+@", r"\1***@", text, flags=re.I
        )
        text = re.sub(r"(?i)\bBearer\s+[^\s,;\"']+", "Bearer ***", text)
        return re.sub(
            r"""(?ix)(["']?(?:password|passwd|secret|token|api[_-]?key|authorization|cookie|csrf|sudo|rp1_session|rp1_csrf)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)""",
            r"\1***",
            text,
        )


secrets = SecretRegistry()


class JsonFormatter(logging.Formatter):
    def format(self, record):
        fields = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        for key in ("request_id", "user_id", "sn", "archive_id", "incident"):
            if hasattr(record, key):
                fields[key] = getattr(record, key)
        if record.exc_info:
            fields["exception"] = self.formatException(record.exc_info)
        return json.dumps({k: secrets.scrub(str(v)) for k, v in fields.items()}, ensure_ascii=False)


def configure(cfg):
    from sqlalchemy.engine import make_url

    secrets.add(cfg.feishu_app_secret.get_secret_value())
    secrets.add(make_url(cfg.database_url.get_secret_value()).password)
    logger = logging.getLogger("mfg")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
