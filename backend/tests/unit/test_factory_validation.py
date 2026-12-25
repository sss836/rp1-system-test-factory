import io
import tarfile

import pytest
from app.core.errors import AppError
from app.services.evidence import inspect_bundle
from app.services.result_csv import parse_result_csv
from app.services.trace import validate_trace


@pytest.mark.parametrize(
    "name,typ",
    [
        ("../a", tarfile.REGTYPE),
        ("/a", tarfile.REGTYPE),
        ("a", tarfile.SYMTYPE),
        ("bad", tarfile.CHRTYPE),
        ("a", tarfile.LNKTYPE),
    ],
)
def test_unsafe_tar(name, typ):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        h = tarfile.TarInfo(name)
        h.type = typ
        tar.addfile(h)
    buf.seek(0)
    with pytest.raises(AppError):
        inspect_bundle(buf, len(buf.getvalue()), "0" * 64, {})


def test_csv_and_trace_reject_identity_changes(sample_export):
    meta, raw, trace = sample_export
    assert parse_result_csv(raw, meta["source_id"], "simulated")["serial_number"] == "000Syn"
    with pytest.raises(AppError):
        parse_result_csv(raw, meta["source_id"], "real")
    assert parse_result_csv(raw, "other", "simulated")["stations"] == [meta["source_id"]]
    with pytest.raises(AppError):
        validate_trace(trace, raw.replace(b"000Syn", b"000Other"))
