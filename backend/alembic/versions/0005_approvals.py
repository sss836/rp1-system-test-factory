from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_approval_tasks(id uuid PRIMARY KEY,kind text NOT NULL CHECK(kind IN ('review','release')),sn text NOT NULL,archive_id uuid REFERENCES mfg_result_archives,
      archive_revision int,release_basis jsonb,approval_code text,instance_code text UNIQUE,initiator_user_id uuid REFERENCES mfg_users,
      state text NOT NULL CHECK(state IN ('PENDING_CREATE','PENDING','APPROVED','REJECTED','CANCELED','SUPERSEDED','FAILED')),
      last_error text,created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now(),last_polled_at timestamptz);
    CREATE UNIQUE INDEX mfg_active_task ON mfg_approval_tasks(sn,kind) WHERE state IN ('PENDING_CREATE','PENDING');
    CREATE TABLE mfg_approval_decisions(id bigserial PRIMARY KEY,task_id uuid NOT NULL REFERENCES mfg_approval_tasks,status text NOT NULL,
      approvers jsonb NOT NULL,comments jsonb NOT NULL,decided_at timestamptz NOT NULL,detail_sha256 text NOT NULL,applied boolean NOT NULL,
      apply_note text,recorded_at timestamptz NOT NULL DEFAULT now(),UNIQUE(task_id,detail_sha256));
    CREATE TABLE mfg_feishu_inbox(event_id text PRIMARY KEY,event_type text NOT NULL,received_at timestamptz NOT NULL DEFAULT now(),
      payload jsonb NOT NULL,processed_at timestamptz,error text,next_at timestamptz NOT NULL DEFAULT now(),attempts int NOT NULL DEFAULT 0);
    CREATE TABLE mfg_defects(id uuid PRIMARY KEY,sn text NOT NULL,archive_id uuid REFERENCES mfg_result_archives,row_keys text[] NOT NULL DEFAULT '{}',
      source text NOT NULL CHECK(source IN ('auto_fail','auto_reject','manual')),phenomenon text NOT NULL,cause text,disposition text CHECK(disposition IN ('REWORK','RETEST','SCRAP','CONCESSION')),
      owner_dept text,state text NOT NULL DEFAULT 'DRAFT' CHECK(state IN ('DRAFT','OPEN','CLOSED')),created_by uuid REFERENCES mfg_users,
      closed_by uuid REFERENCES mfg_users,created_at timestamptz NOT NULL DEFAULT now(),closed_at timestamptz);
    CREATE UNIQUE INDEX mfg_auto_defect ON mfg_defects(archive_id,source) WHERE source<>'manual';
    CREATE TABLE mfg_defect_history(id bigserial PRIMARY KEY,defect_id uuid NOT NULL REFERENCES mfg_defects,at timestamptz NOT NULL DEFAULT now(),actor uuid REFERENCES mfg_users,change jsonb NOT NULL);
    CREATE TABLE mfg_releases(id uuid PRIMARY KEY,sn text NOT NULL,task_id uuid NOT NULL UNIQUE REFERENCES mfg_approval_tasks,basis jsonb NOT NULL,
      decided_at timestamptz NOT NULL,approvers jsonb NOT NULL);
    CREATE TABLE mfg_integration_state(name text PRIMARY KEY,at timestamptz NOT NULL DEFAULT now(),detail text);
    CREATE TABLE mfg_rate_windows(name text PRIMARY KEY,calls timestamptz[] NOT NULL);
    CREATE TRIGGER mfg_decision_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_approval_decisions FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    CREATE TRIGGER mfg_defect_history_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_defect_history FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    CREATE TRIGGER mfg_releases_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_releases FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    """)


def downgrade():
    raise RuntimeError("审批记录仅支持前向迁移")
