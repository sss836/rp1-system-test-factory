"""Store each workstation's reported presence period (T7)."""

from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade():
    op.execute("""
    ALTER TABLE mfg_stations ADD COLUMN expected_interval_seconds integer
        CHECK (expected_interval_seconds BETWEEN 30 AND 600);
    -- Keep the five-minute window for desktops that reported before this column existed.
    UPDATE mfg_stations SET expected_interval_seconds = 300
        WHERE last_presence->>'sharing_interval_seconds' = '300';
    """)


def downgrade():
    op.execute("ALTER TABLE mfg_stations DROP COLUMN expected_interval_seconds")
