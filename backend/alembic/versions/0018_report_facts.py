"""Freeze lossless measurement projections and append-only report corrections."""

from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade():
    op.execute("""
    ALTER TABLE mfg_ledger_submissions
      ADD COLUMN wireless_digest text CHECK (wireless_digest ~ '^[a-f0-9]{64}$'),
      ADD COLUMN revises_id uuid REFERENCES mfg_ledger_submissions(id),
      ADD COLUMN revision_reason text,
      ADD COLUMN preview_digest text CHECK (preview_digest ~ '^[a-f0-9]{64}$'),
      ADD CONSTRAINT revision_scope CHECK (
        num_nonnulls(revises_id,revision_reason,preview_digest)=0 OR
        (num_nonnulls(revises_id,revision_reason,preview_digest)=3 AND
        length(btrim(revision_reason)) BETWEEN 2 AND 500 AND archive_id IS NULL
        AND backup_fingerprint IS NULL AND id<>revises_id)),
      ADD UNIQUE(revises_id,preview_digest);
    DROP INDEX ledger_legacy_basis;
    DROP INDEX ledger_unified_basis;
    CREATE UNIQUE INDEX ledger_legacy_basis ON mfg_ledger_submissions(cycle_id,basis_digest)
      WHERE backup_fingerprint IS NULL AND revises_id IS NULL;
    CREATE UNIQUE INDEX ledger_unified_basis ON mfg_ledger_submissions
      (cycle_id,basis_digest,backup_fingerprint,coalesce(wireless_digest,''))
      WHERE backup_fingerprint IS NOT NULL;
    CREATE TABLE mfg_ledger_report_facts (
      submission_id uuid PRIMARY KEY REFERENCES mfg_ledger_submissions(id),
      storage_path text NOT NULL UNIQUE, size_bytes bigint NOT NULL CHECK(size_bytes>0), sha256 text NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$')
    );
    CREATE TRIGGER immutable_report_facts BEFORE UPDATE OR DELETE OR TRUNCATE
      ON mfg_ledger_report_facts FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    """)


def downgrade():
    raise RuntimeError("保留原始依据和历史修订，不自动删除")
