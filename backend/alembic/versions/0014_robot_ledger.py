"""Robot test ledger: immutable events shared by every desktop, final submissions and reports.

Events and submissions are append-only facts. Cycles may only move OPEN -> SUBMITTED -> OPEN
(new records after a submission) and finally to CLOSED. The progress table is a projection
that can be rebuilt from the events at any time.
"""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_ledger_cycles(
      cycle_id text PRIMARY KEY, sn text NOT NULL, n int NOT NULL CHECK (n BETWEEN 1 AND 9999),
      state text NOT NULL DEFAULT 'OPEN' CHECK (state IN ('OPEN','SUBMITTED','CLOSED')),
      model text CHECK (model IN ('24轴','28轴')),
      opened_by uuid REFERENCES mfg_users, opened_reason text NOT NULL,
      opened_at timestamptz NOT NULL DEFAULT now(), closed_at timestamptz,
      CHECK (cycle_id = sn || '#' || n), UNIQUE (sn,n));
    CREATE UNIQUE INDEX mfg_ledger_one_active_cycle ON mfg_ledger_cycles(sn) WHERE state <> 'CLOSED';
    CREATE FUNCTION mfg_ledger_cycle_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF (to_jsonb(OLD)-ARRAY['state','model','closed_at']) IS DISTINCT FROM
         (to_jsonb(NEW)-ARRAY['state','model','closed_at'])
         OR OLD.state = 'CLOSED'
         OR (OLD.model IS NOT NULL AND NEW.model IS DISTINCT FROM OLD.model)
         OR ((NEW.state = 'CLOSED') <> (NEW.closed_at IS NOT NULL))
      THEN RAISE EXCEPTION 'invalid ledger cycle transition'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER mfg_ledger_cycle_guard BEFORE UPDATE ON mfg_ledger_cycles
      FOR EACH ROW EXECUTE FUNCTION mfg_ledger_cycle_guard();
    CREATE TRIGGER mfg_ledger_cycle_no_delete BEFORE DELETE OR TRUNCATE ON mfg_ledger_cycles
      FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();

    CREATE TABLE mfg_ledger_events(
      event_id text PRIMARY KEY CHECK (event_id ~ '^[0-9a-f]{64}$'),
      sn text NOT NULL, cycle_id text NOT NULL REFERENCES mfg_ledger_cycles, row_key text NOT NULL,
      kind text NOT NULL CHECK (kind IN ('measurement','manual','void')),
      verdict text CHECK (verdict IN ('通过','不通过','中断','待复核','不适用')),
      parents text[] NOT NULL, hlc_wall bigint NOT NULL, hlc_counter int NOT NULL, hlc_origin text NOT NULL,
      origin text NOT NULL, operator text NOT NULL, summary_sha256 text NOT NULL, summary text,
      evidence text[] NOT NULL, legacy_record_id text NOT NULL,
      received_by uuid NOT NULL REFERENCES mfg_users, received_station text,
      received_at timestamptz NOT NULL DEFAULT now(),
      CHECK ((kind = 'void') = (verdict IS NULL)));
    CREATE INDEX mfg_ledger_events_cycle ON mfg_ledger_events(cycle_id,row_key);
    CREATE INDEX mfg_ledger_events_received ON mfg_ledger_events(cycle_id,received_at);
    CREATE TRIGGER mfg_ledger_events_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_ledger_events
      FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();

    CREATE TABLE mfg_ledger_identity(
      sn text PRIMARY KEY, robot_id text NOT NULL, hw_fingerprint text, os_instance_id text,
      archive_id text, updated_by uuid REFERENCES mfg_users, updated_station text,
      updated_at timestamptz NOT NULL DEFAULT now());
    CREATE INDEX mfg_ledger_identity_hw ON mfg_ledger_identity(hw_fingerprint);
    CREATE INDEX mfg_ledger_identity_robot ON mfg_ledger_identity(robot_id);
    CREATE TABLE mfg_ledger_identity_history(
      id bigserial PRIMARY KEY, sn text NOT NULL,
      change text NOT NULL CHECK (change IN ('BIND','ARCHIVE_RESET','OS_REIMAGED','BOARD_REPLACED','ROBOT_ID_CHANGED')),
      before jsonb, after jsonb NOT NULL, reason text NOT NULL, actor uuid NOT NULL REFERENCES mfg_users,
      station text, at timestamptz NOT NULL DEFAULT now());
    CREATE TRIGGER mfg_ledger_identity_history_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
      ON mfg_ledger_identity_history FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();

    CREATE TABLE mfg_ledger_submissions(
      id uuid PRIMARY KEY, cycle_id text NOT NULL REFERENCES mfg_ledger_cycles, sn text NOT NULL,
      revision int NOT NULL CHECK (revision >= 1), basis_digest text NOT NULL, event_count int NOT NULL,
      effective_rows jsonb NOT NULL, report_rows jsonb NOT NULL,
      overall text NOT NULL CHECK (overall IN ('通过','部分功能待测试')),
      acknowledged_rows text[] NOT NULL, ack_note text NOT NULL, model text,
      executor_id uuid NOT NULL REFERENCES mfg_users, executor_name text NOT NULL, station_id text,
      archive_id uuid REFERENCES mfg_result_archives, client_version text,
      submitted_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (cycle_id,revision), UNIQUE (cycle_id,basis_digest));
    CREATE TRIGGER mfg_ledger_submissions_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
      ON mfg_ledger_submissions FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();

    CREATE TABLE mfg_ledger_reports(
      id uuid PRIMARY KEY, submission_id uuid NOT NULL UNIQUE REFERENCES mfg_ledger_submissions,
      state text NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING','RENDERED','FAILED')),
      storage_path text, size_bytes int, sha256 text, rendered_at timestamptz, error text,
      created_at timestamptz NOT NULL DEFAULT now(),
      CHECK ((state = 'RENDERED') = (sha256 IS NOT NULL AND storage_path IS NOT NULL)));
    CREATE FUNCTION mfg_ledger_report_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF OLD.state = 'RENDERED' OR OLD.id <> NEW.id OR OLD.submission_id <> NEW.submission_id
         OR OLD.created_at <> NEW.created_at
      THEN RAISE EXCEPTION 'rendered ledger report is immutable'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER mfg_ledger_report_guard BEFORE UPDATE ON mfg_ledger_reports
      FOR EACH ROW EXECUTE FUNCTION mfg_ledger_report_guard();
    CREATE TRIGGER mfg_ledger_report_no_delete BEFORE DELETE OR TRUNCATE ON mfg_ledger_reports
      FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();

    -- Rebuildable projection for the site screen; not a fact table.
    CREATE TABLE mfg_ledger_progress(
      cycle_id text PRIMARY KEY REFERENCES mfg_ledger_cycles, sn text NOT NULL, model text,
      applicable int NOT NULL, passed int NOT NULL, not_applicable int NOT NULL, pending int NOT NULL,
      conflicts int NOT NULL, warnings int NOT NULL, event_count int NOT NULL, basis_digest text NOT NULL,
      submitted_basis text, last_event_at timestamptz, last_station text, rows jsonb NOT NULL,
      updated_at timestamptz NOT NULL DEFAULT now());
    CREATE INDEX mfg_ledger_progress_recent ON mfg_ledger_progress(updated_at DESC);
    """)


def downgrade():
    raise RuntimeError("测试台账事实只追加，仅支持前向迁移")
