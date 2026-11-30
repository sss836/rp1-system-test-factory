"""Backend-managed personal passwords, bound to existing user identities."""

from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade():
    op.execute("""
    ALTER TABLE mfg_users ALTER COLUMN open_id DROP NOT NULL;
    CREATE TABLE mfg_password_credentials (
        user_id uuid PRIMARY KEY REFERENCES mfg_users,
        username text NOT NULL UNIQUE CHECK(username ~ '^[a-z0-9][a-z0-9._-]{2,63}$'),
        password_hash text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());
    CREATE TABLE mfg_password_login_limits(
        bucket text PRIMARY KEY, expires_at timestamptz NOT NULL, attempts integer NOT NULL);
    CREATE INDEX mfg_password_limits_expiry ON mfg_password_login_limits(expires_at);
    """)


def downgrade():
    raise RuntimeError("保留量产人员身份与凭据，只支持向前升级")
