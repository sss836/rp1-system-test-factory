"""Manufacturing archives, evidence and transactional handoff."""

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_stations (
      source_id text PRIMARY KEY, name text NOT NULL, workstation_type text, bound_user_id uuid REFERENCES mfg_users,
      first_seen_at timestamptz NOT NULL DEFAULT now(), last_seen_at timestamptz,
      software_version text, last_presence jsonb, active boolean NOT NULL DEFAULT true);
    CREATE TABLE mfg_result_archives (
      id uuid PRIMARY KEY, source_id text NOT NULL REFERENCES mfg_stations, robot_id text NOT NULL,
      serial_number text NOT NULL, model text NOT NULL, source_kind text NOT NULL CHECK(source_kind IN ('real','simulated')),
      filename text NOT NULL, size_bytes int NOT NULL CHECK(size_bytes BETWEEN 1 AND 4194304), sha256 text NOT NULL,
      storage_path text NOT NULL UNIQUE, submitted_by uuid NOT NULL REFERENCES mfg_users,
      submitted_at timestamptz NOT NULL DEFAULT now(), reason text NOT NULL,
      status text NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','APPROVED','REJECTED','SUPERSEDED')),
      revision int NOT NULL DEFAULT 1, trace_path text, trace_sha256 text, client_version text,
      formal_statistics_eligible boolean NOT NULL DEFAULT false CHECK(NOT formal_statistics_eligible),
      CHECK((trace_path IS NULL) = (trace_sha256 IS NULL)));
    CREATE UNIQUE INDEX mfg_pending_sn ON mfg_result_archives(serial_number) WHERE status='PENDING';
    CREATE INDEX mfg_archive_sn_time ON mfg_result_archives(serial_number,submitted_at DESC);
    CREATE TABLE mfg_result_rows (
      id bigserial PRIMARY KEY, archive_id uuid NOT NULL REFERENCES mfg_result_archives, record_id text NOT NULL,
      row_key text NOT NULL, case_code text NOT NULL, level text NOT NULL, source_id_col text NOT NULL,
      test_name text NOT NULL, started_at timestamptz, ended_at timestamptz, operator text NOT NULL,
      actual_result text NOT NULL, criterion text NOT NULL, verdict text NOT NULL, notes text NOT NULL,
      row_version int NOT NULL, cells jsonb NOT NULL, UNIQUE(archive_id,record_id));
    CREATE INDEX mfg_rows_record_id ON mfg_result_rows(record_id);
    CREATE TABLE mfg_idempotency (
      key text, user_id uuid REFERENCES mfg_users, request_sha256 text NOT NULL, response jsonb NOT NULL,
      created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(key,user_id));
    CREATE TABLE mfg_evidence (
      id uuid PRIMARY KEY, archive_id uuid NOT NULL REFERENCES mfg_result_archives, bundle_sha256 text NOT NULL,
      bundle_bytes bigint NOT NULL CHECK(bundle_bytes>0), manifest_sha256 text NOT NULL,
      received_bytes bigint NOT NULL DEFAULT 0 CHECK(received_bytes BETWEEN 0 AND bundle_bytes),
      state text NOT NULL DEFAULT 'RECEIVING' CHECK(state IN ('RECEIVING','VALIDATING','READY','FAILED')),
      storage_path text NOT NULL, manifest jsonb, created_by uuid NOT NULL REFERENCES mfg_users,
      created_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz, error text,
      UNIQUE(archive_id,bundle_sha256));
    CREATE TABLE mfg_presence (installation_id text PRIMARY KEY, source_id text NOT NULL REFERENCES mfg_stations,
      payload jsonb NOT NULL, received_at timestamptz NOT NULL DEFAULT now());
    CREATE TABLE mfg_outbox (
      id bigserial PRIMARY KEY, kind text NOT NULL, dedupe_key text NOT NULL UNIQUE, payload jsonb NOT NULL,
      attempts int NOT NULL DEFAULT 0, next_at timestamptz NOT NULL DEFAULT now(), done_at timestamptz,
      last_error text, failed_at timestamptz);
    CREATE INDEX mfg_outbox_due ON mfg_outbox(next_at,id) WHERE done_at IS NULL AND failed_at IS NULL;
    CREATE FUNCTION mfg_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'immutable manufacturing fact'; END $$;
    CREATE TRIGGER mfg_rows_immutable BEFORE UPDATE OR DELETE ON mfg_result_rows FOR EACH ROW EXECUTE FUNCTION mfg_immutable();
    CREATE TRIGGER mfg_idempotency_immutable BEFORE UPDATE OR DELETE ON mfg_idempotency FOR EACH ROW EXECUTE FUNCTION mfg_immutable();
    CREATE TRIGGER mfg_archives_no_delete BEFORE DELETE ON mfg_result_archives FOR EACH ROW EXECUTE FUNCTION mfg_immutable();
    CREATE FUNCTION mfg_archive_update() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF (to_jsonb(OLD)-ARRAY['status','revision','trace_path','trace_sha256']) IS DISTINCT FROM
         (to_jsonb(NEW)-ARRAY['status','revision','trace_path','trace_sha256'])
         OR (OLD.trace_sha256 IS NOT NULL AND (NEW.trace_sha256,NEW.trace_path) IS DISTINCT FROM (OLD.trace_sha256,OLD.trace_path))
         OR (OLD.status=NEW.status AND OLD.revision<>NEW.revision)
         OR (OLD.status<>NEW.status AND (OLD.status<>'PENDING' OR NEW.revision<>OLD.revision+1))
      THEN RAISE EXCEPTION 'immutable archive or invalid transition'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER mfg_archives_guard BEFORE UPDATE ON mfg_result_archives FOR EACH ROW EXECUTE FUNCTION mfg_archive_update();
    CREATE TRIGGER mfg_evidence_no_delete BEFORE DELETE ON mfg_evidence FOR EACH ROW EXECUTE FUNCTION mfg_immutable();
    CREATE TRIGGER mfg_evidence_sealed BEFORE UPDATE ON mfg_evidence FOR EACH ROW WHEN (OLD.state IN ('READY','FAILED')) EXECUTE FUNCTION mfg_immutable();
    """)


def downgrade():
    raise RuntimeError("量产事实迁移仅支持前向升级")
