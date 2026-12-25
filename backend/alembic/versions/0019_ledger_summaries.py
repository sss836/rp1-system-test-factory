"""Allow verified recovery without updating an immutable event."""

from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_ledger_summary_recovery(
      event_id text PRIMARY KEY REFERENCES mfg_ledger_events(event_id),
      summary text NOT NULL, recovered_by uuid NOT NULL REFERENCES mfg_users,
      recovered_at timestamptz NOT NULL DEFAULT now());
    CREATE TRIGGER mfg_summary_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
      ON mfg_ledger_summary_recovery FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    """)


def downgrade():
    raise RuntimeError("Recovered evidence is append-only")
