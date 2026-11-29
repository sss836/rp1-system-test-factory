from app.core.logging import SecretRegistry


def test_redaction():
    r = SecretRegistry()
    r.add("sensitiveA")
    for s in [
        "password=sensitiveB",
        "Bearer sensitiveB",
        'token: "sensitiveB"',
        "rp1_session=sensitiveB",
        "postgresql+psycopg://user:sensitiveB@host",
        "sensitiveA",
    ]:
        assert "sensitive" not in r.scrub(s)
