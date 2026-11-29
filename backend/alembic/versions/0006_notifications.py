from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.execute("""
    CREATE TABLE mfg_station_alert_state(source_id text PRIMARY KEY REFERENCES mfg_stations,offline_since timestamptz);
    CREATE TABLE mfg_alert_groups(kind text,target text,first_at timestamptz NOT NULL,last_at timestamptz NOT NULL,
        last_sent timestamptz,pending_count int NOT NULL DEFAULT 0,summary text,PRIMARY KEY(kind,target));
    CREATE TABLE mfg_message_deliveries(id uuid PRIMARY KEY,source_event bigint NOT NULL REFERENCES mfg_outbox,chat_id text NOT NULL,
        queued_at timestamptz NOT NULL DEFAULT now(),sent_at timestamptz,message_id text,error text,
        UNIQUE(source_event,chat_id));
    """)


def downgrade():
    raise RuntimeError("通知事实仅支持前向迁移")
