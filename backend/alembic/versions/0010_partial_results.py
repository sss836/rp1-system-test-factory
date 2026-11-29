"""Pin the exact original result rows reviewed in a partial submission."""

from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    op.execute("""
    ALTER TABLE mfg_result_archives ADD COLUMN submission_mode text NOT NULL DEFAULT 'full'
      CHECK (submission_mode IN ('full','partial'));
    DROP INDEX mfg_pending_sn;
    CREATE UNIQUE INDEX mfg_pending_sample_scope ON mfg_result_archives(serial_number,robot_id,model,source_kind)
      WHERE status='PENDING';
    DROP INDEX mfg_active_task;
    CREATE UNIQUE INDEX mfg_active_review ON mfg_approval_tasks(archive_id)
      WHERE kind='review' AND state IN ('PENDING_CREATE','PENDING');
    CREATE UNIQUE INDEX mfg_active_release ON mfg_approval_tasks(sn)
      WHERE kind='release' AND state IN ('PENDING_CREATE','PENDING');
    CREATE TABLE mfg_result_snapshots(
      archive_id uuid PRIMARY KEY REFERENCES mfg_result_archives,
      result_row_ids bigint[] NOT NULL CHECK (cardinality(result_row_ids) BETWEEN 1 AND 1000));
    CREATE TRIGGER mfg_snapshot_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON mfg_result_snapshots
      FOR EACH STATEMENT EXECUTE FUNCTION mfg_reject_mutation();
    CREATE FUNCTION mfg_check_snapshot_scope() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF cardinality(NEW.result_row_ids) <> (
        SELECT count(DISTINCT r.row_key) FROM mfg_result_archives target
        JOIN mfg_result_archives source ON (source.serial_number,source.robot_id,source.model,source.source_kind)=
          (target.serial_number,target.robot_id,target.model,target.source_kind)
        JOIN mfg_result_rows r ON r.archive_id=source.id AND r.id=ANY(NEW.result_row_ids)
        WHERE target.id=NEW.archive_id AND target.submission_mode='partial'
      ) THEN RAISE EXCEPTION 'snapshot contains missing, duplicate or differently scoped rows'; END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER mfg_snapshot_scope BEFORE INSERT ON mfg_result_snapshots
      FOR EACH ROW EXECUTE FUNCTION mfg_check_snapshot_scope();
    CREATE VIEW mfg_effective_result_rows AS
      SELECT links.archive_id,r.archive_id AS source_archive_id,r.id,r.row_key,r.record_id,r.case_code,
        r.level,r.source_id_col,r.test_name,r.started_at,r.ended_at,r.operator,r.actual_result,
        r.criterion,r.verdict,r.notes,r.cells,r.row_version
      FROM (
        (SELECT DISTINCT ON (a.id,r.row_key) a.id AS archive_id,r.id AS result_row_id FROM mfg_result_archives a
          JOIN mfg_result_rows r ON r.archive_id=a.id WHERE a.submission_mode='full'
          ORDER BY a.id,r.row_key,coalesce(r.ended_at,a.submitted_at) DESC,r.id DESC)
        UNION ALL SELECT archive_id,unnest(result_row_ids) FROM mfg_result_snapshots
      ) links JOIN mfg_result_rows r ON r.id=links.result_row_id;
    """)


def downgrade():
    raise RuntimeError("量产合并报告及其来源记录只追加")
