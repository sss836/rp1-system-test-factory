"""Append-only DH116S approvals and hand installations."""

from alembic import op

revision = "0021"
down_revision = "0020"


def upgrade():
    op.execute("""
      CREATE TABLE mfg_hand_records (
        seq bigserial PRIMARY KEY, id uuid NOT NULL UNIQUE, actor uuid NOT NULL REFERENCES mfg_users,
        kind text NOT NULL CHECK(kind IN ('rule','installation')), scope text NOT NULL,
        side text NOT NULL CHECK(side IN ('left','right')), payload jsonb NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
      );
      CREATE INDEX mfg_hand_scope ON mfg_hand_records(kind,scope,side,seq DESC);
      CREATE TRIGGER mfg_hand_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
        ON mfg_hand_records FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    """)


def downgrade():
    raise RuntimeError("Preserve installation and approval records")
