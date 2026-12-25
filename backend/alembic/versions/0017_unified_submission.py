"""Bind a reviewed event set to a receipt for immutable originals."""

from alembic import op

revision = "0017"
down_revision = "0016"


def upgrade():
    op.execute("""
    ALTER TABLE mfg_ledger_events ADD COLUMN received_identity_digest text
      CHECK (received_identity_digest ~ '^[0-9a-f]{64}$');
    CREATE INDEX ledger_reviewed_sn ON mfg_ledger_events(sn) WHERE received_identity_digest IS NOT NULL;
    ALTER TABLE mfg_ledger_progress ADD COLUMN review_contract smallint NOT NULL DEFAULT 0;
    CREATE INDEX ledger_report_delivery ON mfg_outbox((payload->>'report_id'),id DESC)
      WHERE kind='card.ledger_report';
    CREATE TABLE mfg_ledger_backup_confirmations (
      cycle_id text NOT NULL, fingerprint text NOT NULL,
      basis_digest text NOT NULL, identity_digest text NOT NULL,
      fingerprints text[] NOT NULL CHECK (fingerprint = ANY(fingerprints)),
      confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
      PRIMARY KEY (cycle_id,fingerprint,basis_digest,identity_digest),
      FOREIGN KEY (cycle_id,fingerprint) REFERENCES mfg_ledger_backups);
    CREATE TRIGGER immutable_confirmation BEFORE UPDATE OR DELETE OR TRUNCATE
      ON mfg_ledger_backup_confirmations FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();

    ALTER TABLE mfg_ledger_submissions
      ADD COLUMN tester_name text,
      ADD COLUMN report_uploader text,
      ADD COLUMN backup_fingerprint text,
      ADD COLUMN catalog_digest text,
      ADD COLUMN identity_digest text,
      ADD CONSTRAINT unified_scope FOREIGN KEY (cycle_id,backup_fingerprint,basis_digest,identity_digest)
        REFERENCES mfg_ledger_backup_confirmations,
      ADD CONSTRAINT unified_required CHECK (
        num_nonnulls(tester_name,report_uploader,backup_fingerprint,catalog_digest,identity_digest)=0 OR
        (num_nonnulls(tester_name,report_uploader,backup_fingerprint,catalog_digest,identity_digest)=5
         AND archive_id IS NOT NULL AND length(btrim(tester_name)) BETWEEN 2 AND 60
         AND length(btrim(report_uploader)) BETWEEN 2 AND 60
         AND catalog_digest ~ '^[0-9a-f]{64}$' AND identity_digest ~ '^[0-9a-f]{64}$')),
      DROP CONSTRAINT mfg_ledger_submissions_cycle_id_basis_digest_key;
    CREATE UNIQUE INDEX ledger_legacy_basis ON mfg_ledger_submissions(cycle_id,basis_digest)
      WHERE backup_fingerprint IS NULL;
    CREATE UNIQUE INDEX ledger_unified_basis ON mfg_ledger_submissions(cycle_id,basis_digest,backup_fingerprint)
      WHERE backup_fingerprint IS NOT NULL;
    CREATE UNIQUE INDEX ledger_unified_archive ON mfg_ledger_submissions(archive_id)
      WHERE backup_fingerprint IS NOT NULL;
    """)


def downgrade():
    raise RuntimeError("统一报告和已核实的原件清单必须保留，不支持自动删除")
