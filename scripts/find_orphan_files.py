"""Run with PYTHONPATH=backend. Print unreferenced archive files for manual investigation."""

from sqlalchemy import create_engine, text
from app.config import settings


def main():
    engine = create_engine(settings().database_url.get_secret_value())
    with engine.connect() as conn:
        known = set(
            conn.execute(
                text("""SELECT storage_path FROM mfg_result_archives UNION
            SELECT trace_path FROM mfg_result_archives WHERE trace_path IS NOT NULL UNION
            SELECT storage_path FROM mfg_ledger_reports WHERE storage_path IS NOT NULL UNION
            SELECT storage_path FROM mfg_ledger_report_facts UNION
            SELECT storage_path FROM mfg_evidence""")
            ).scalars()
        )
    root = settings().archive_root
    for directory in ("evidence", "results", "ledger-reports"):
        for path in (root / directory).rglob("*"):
            if path.is_file() and str(path.relative_to(root)) not in known:
                print(path.relative_to(root))


if __name__ == "__main__":
    main()
