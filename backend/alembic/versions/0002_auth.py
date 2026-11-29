from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute("""
        CREATE TABLE mfg_users (
            id uuid PRIMARY KEY, feishu_user_id text UNIQUE, union_id text,
            open_id text UNIQUE NOT NULL, name text NOT NULL, avatar_url text,
            active boolean NOT NULL DEFAULT true, first_login_at timestamptz NOT NULL DEFAULT now(),
            last_login_at timestamptz NOT NULL DEFAULT now());
        CREATE TABLE mfg_user_roles (
            user_id uuid NOT NULL REFERENCES mfg_users, role text NOT NULL CHECK (role IN
            ('MFG_ADMIN','MFG_QA','MFG_PLANNER','MFG_OPERATOR','MFG_VIEWER')),
            granted_by uuid REFERENCES mfg_users, granted_at timestamptz NOT NULL DEFAULT now(),
            source text NOT NULL CHECK(source IN ('bootstrap','manual','feishu_group')),
            PRIMARY KEY(user_id,role));
        CREATE TABLE mfg_sessions (
            id_hash text PRIMARY KEY, user_id uuid NOT NULL REFERENCES mfg_users, csrf_hash text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
            revoked_at timestamptz, client text NOT NULL CHECK(client IN ('web','feishu_h5','desktop')),
            workstation text, ip inet, user_agent text);
        CREATE TABLE mfg_auth_requests (
            state_hash text PRIMARY KEY, browser_hash text NOT NULL, kind text NOT NULL CHECK(kind IN ('web','desktop')),
            next_path text, desktop_redirect text, code_challenge text, workstation text,
            created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, consumed_at timestamptz);
        CREATE TABLE mfg_desktop_codes (
            code_hash text PRIMARY KEY, session_payload jsonb NOT NULL, code_challenge text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, consumed_at timestamptz);
        CREATE TABLE mfg_audit (
            id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), actor_user_id uuid,
            action text NOT NULL, target text NOT NULL, detail jsonb NOT NULL, request_id text);
        CREATE FUNCTION mfg_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'immutable record'; END; $$;
        CREATE TRIGGER mfg_audit_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_audit
            FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    """)


def downgrade():
    op.execute(
        "DROP TABLE mfg_audit,mfg_desktop_codes,mfg_auth_requests,mfg_sessions,mfg_user_roles,mfg_users; DROP FUNCTION mfg_reject_mutation()"
    )
