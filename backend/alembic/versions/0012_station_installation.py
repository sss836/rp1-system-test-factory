"""Bind each workstation number to the installation that first reported it (T4)."""

from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    op.execute("ALTER TABLE mfg_stations ADD COLUMN installation_id text")


def downgrade():
    op.execute("ALTER TABLE mfg_stations DROP COLUMN installation_id")
