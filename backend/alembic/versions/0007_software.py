from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_software_releases(
        release_id text PRIMARY KEY CHECK(release_id ~ '^[0-9a-f]{32}$'),product text NOT NULL,
        version text NOT NULL,os_id text NOT NULL,os_version text NOT NULL,architecture text NOT NULL,
        size_bytes bigint NOT NULL CHECK(size_bytes BETWEEN 1 AND 536870912),sha256 text NOT NULL,
        manifest jsonb NOT NULL,signature text NOT NULL,notes text NOT NULL,storage_path text NOT NULL UNIQUE,
        published_by uuid NOT NULL REFERENCES mfg_users,published_at timestamptz NOT NULL,
        registered_at timestamptz NOT NULL DEFAULT now(),revoked_at timestamptz,revoked_by uuid REFERENCES mfg_users,revoke_reason text,
        UNIQUE(product,version,architecture,os_id,os_version));
    CREATE TABLE mfg_software_policy(product text PRIMARY KEY,min_supported_version text,updated_by uuid NOT NULL REFERENCES mfg_users,
        updated_at timestamptz NOT NULL DEFAULT now());
    CREATE TABLE mfg_software_policy_history(id bigserial PRIMARY KEY,product text NOT NULL,previous_version text,min_supported_version text,
        updated_by uuid NOT NULL REFERENCES mfg_users,updated_at timestamptz NOT NULL DEFAULT now());
    CREATE TRIGGER mfg_software_history_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_software_policy_history FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    CREATE FUNCTION mfg_guard_release() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL OR NEW.revoked_by IS NULL OR btrim(NEW.revoke_reason)=''
         OR NEW.revoke_reason IS NULL OR
         (to_jsonb(OLD)-ARRAY['revoked_at','revoked_by','revoke_reason']) IS DISTINCT FROM
         (to_jsonb(NEW)-ARRAY['revoked_at','revoked_by','revoke_reason'])
      THEN RAISE EXCEPTION 'immutable software release'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER mfg_release_guard BEFORE UPDATE ON mfg_software_releases FOR EACH ROW EXECUTE FUNCTION mfg_guard_release();
    CREATE TRIGGER mfg_software_no_delete BEFORE DELETE OR TRUNCATE ON mfg_software_releases FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    """)


def downgrade():
    raise RuntimeError("已发布软件仅支持前向迁移")
