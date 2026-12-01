"""New factory desktops send a snapshot every five minutes. Legacy bridges send every ten seconds."""

SHARING_INTERVAL = 300
SHARING_TIMEOUT = 660
LEGACY_TIMEOUT = 45
# Only the server-recognized cadence can extend the freshness window.
TIMEOUT_SQL = f"""CASE WHEN last_presence->>'sharing_interval_seconds'='300'
                     THEN {SHARING_TIMEOUT} ELSE {LEGACY_TIMEOUT} END"""
ONLINE_SQL = f"coalesce(last_seen_at >= now() - ({TIMEOUT_SQL}) * interval '1 second', false)"
