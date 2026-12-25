"""Enlarge only the archive envelope. The parser checks per-project and per-cell limits."""

from alembic import op

revision = "0016"
down_revision = "0015"


def _bound(maximum):
    op.drop_constraint("mfg_result_archives_size_bytes_check", "mfg_result_archives", type_="check")
    op.create_check_constraint(
        "mfg_result_archives_size_bytes_check",
        "mfg_result_archives",
        f"size_bytes BETWEEN 1 AND {maximum}",
    )


def upgrade():
    _bound(67108864)


def downgrade():
    # PostgreSQL validates existing rows transactionally. Never delete or shorten an archive.
    _bound(4194304)
