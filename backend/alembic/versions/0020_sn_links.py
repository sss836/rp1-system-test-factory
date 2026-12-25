"""Append-only identity corrections, never a second searchable robot identity."""

from alembic import op

revision = "0020"
down_revision = "0019"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_ledger_sn_links(
      source_sn text PRIMARY KEY, sn text NOT NULL REFERENCES mfg_ledger_identity(sn),
      robot_id text NOT NULL, cycle_id text NOT NULL REFERENCES mfg_ledger_cycles(cycle_id),
      source_archive text NOT NULL, original_identity text NOT NULL, proof text NOT NULL,
      reason text NOT NULL, actor uuid NOT NULL REFERENCES mfg_users,
      station text, at timestamptz NOT NULL DEFAULT now(), CHECK(source_sn<>sn));
    CREATE INDEX mfg_link_target ON mfg_ledger_sn_links(sn,cycle_id);
    CREATE TRIGGER mfg_sn_link_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
      ON mfg_ledger_sn_links FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    """)


def downgrade():
    raise RuntimeError("Serial corrections preserve the original evidence")
