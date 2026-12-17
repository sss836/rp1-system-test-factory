"""Immutable manufacturing work in progress. Never an approval or a submitted result."""

from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_ledger_backups (
      cycle_id text NOT NULL REFERENCES mfg_ledger_cycles,
      fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
      manifest jsonb NOT NULL, actor uuid NOT NULL REFERENCES mfg_users,
      station text, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
      PRIMARY KEY(cycle_id,fingerprint));
    CREATE INDEX mfg_backup_robot ON mfg_ledger_backups ((manifest->>'robot_id'));
    CREATE TABLE mfg_ledger_report_backups (
      report_id uuid NOT NULL REFERENCES mfg_ledger_reports, cycle_id text NOT NULL,
      fingerprint text NOT NULL, PRIMARY KEY(report_id,cycle_id,fingerprint),
      FOREIGN KEY(cycle_id,fingerprint) REFERENCES mfg_ledger_backups);
    CREATE FUNCTION mfg_backup_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'immutable manufacturing evidence'; END $$;
    CREATE TRIGGER immutable_backup BEFORE UPDATE OR DELETE ON mfg_ledger_backups
      FOR EACH ROW EXECUTE FUNCTION mfg_backup_guard();
    CREATE TRIGGER immutable_report_evidence BEFORE UPDATE OR DELETE ON mfg_ledger_report_backups
      FOR EACH ROW EXECUTE FUNCTION mfg_backup_guard();
    """)


def downgrade():
    raise RuntimeError("备份可能是刷机后唯一的原件，不能自动删除")
