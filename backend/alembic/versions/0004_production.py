from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_work_orders(id uuid PRIMARY KEY,order_no text NOT NULL UNIQUE,model text NOT NULL CHECK(model IN ('24轴','28轴')),
      planned_qty int NOT NULL CHECK(planned_qty>0),planned_date date,status text NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','CLOSED')),
      note text NOT NULL DEFAULT '',created_by uuid NOT NULL REFERENCES mfg_users,created_at timestamptz NOT NULL DEFAULT now(),closed_at timestamptz);
    CREATE TABLE mfg_sn_import_batches(id uuid PRIMARY KEY,work_order_id uuid NOT NULL REFERENCES mfg_work_orders,filename text NOT NULL,
      file_sha256 text NOT NULL,total int NOT NULL,accepted int NOT NULL,rejected jsonb NOT NULL,preview jsonb NOT NULL,
      state text NOT NULL DEFAULT 'PREVIEW' CHECK(state IN ('PREVIEW','CONFIRMED','DISCARDED')),created_by uuid NOT NULL REFERENCES mfg_users,
      created_at timestamptz NOT NULL DEFAULT now(),confirmed_at timestamptz);
    CREATE TABLE mfg_plan_sns(sn text PRIMARY KEY,work_order_id uuid NOT NULL REFERENCES mfg_work_orders,model text NOT NULL,
      import_batch uuid NOT NULL REFERENCES mfg_sn_import_batches,imported_by uuid NOT NULL REFERENCES mfg_users,imported_at timestamptz NOT NULL DEFAULT now());
    CREATE TABLE mfg_sn_exceptions(id bigserial PRIMARY KEY,sn text NOT NULL,reason text NOT NULL,approved_by_name text NOT NULL,
      reported_by uuid NOT NULL REFERENCES mfg_users,source_id text,created_at timestamptz NOT NULL DEFAULT now());
    CREATE TRIGGER mfg_exceptions_immutable BEFORE UPDATE OR DELETE ON mfg_sn_exceptions FOR EACH ROW EXECUTE FUNCTION mfg_immutable();
    CREATE TABLE mfg_units(sn text PRIMARY KEY,work_order_id uuid REFERENCES mfg_work_orders,model text NOT NULL,robot_id text,
      binding_state text NOT NULL CHECK(binding_state IN ('OK','CONFLICT','UNBOUND')),
      summary_state text NOT NULL CHECK(summary_state IN ('TESTING','PENDING_REVIEW','HAS_FAIL','ALL_PASS')),counts jsonb NOT NULL,latest jsonb NOT NULL,
      release_state text NOT NULL DEFAULT 'NOT_RELEASED' CHECK(release_state IN ('NOT_RELEASED','RELEASE_PENDING','RELEASED','NEEDS_RERELEASE')),
      first_tested_at timestamptz,last_tested_at timestamptz,updated_at timestamptz NOT NULL DEFAULT now());
    CREATE INDEX mfg_units_states ON mfg_units(summary_state,release_state);
    CREATE INDEX mfg_archive_robot ON mfg_result_archives(robot_id,serial_number)
    """)


def downgrade():
    raise RuntimeError("生产台账仅支持前向迁移")
