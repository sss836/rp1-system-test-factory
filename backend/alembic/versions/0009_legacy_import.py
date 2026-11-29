"""Append-only provenance of verified historical factory imports."""

from alembic import op

revision = "0009"
down_revision = "0006"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_legacy_batches(id uuid PRIMARY KEY, report_sha256 text NOT NULL UNIQUE,
        imported_at timestamptz NOT NULL DEFAULT now(), summary jsonb NOT NULL);
    CREATE TABLE mfg_legacy_records(archive_id uuid PRIMARY KEY REFERENCES mfg_result_archives,
        batch_id uuid NOT NULL REFERENCES mfg_legacy_batches, source_archive_id bigint NOT NULL,
        facts_sha256 text NOT NULL, facts jsonb NOT NULL);
    CREATE TRIGGER mfg_legacy_batch_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_legacy_batches
      FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    CREATE TRIGGER mfg_legacy_record_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_legacy_records
      FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    """)


def downgrade():
    raise RuntimeError("迁移来源及批次只追加")
