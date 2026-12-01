"""Workstation freshness windows.

Desktops that report a period P (30-600 s) are offline after 2 * P + 60 s. Clients that send
no period (the legacy ten-second bridge and older desktops) keep the 45-second window.
Each presence report stores its period in mfg_stations.expected_interval_seconds.
"""

MIN_INTERVAL = 30
MAX_INTERVAL = 600
LEGACY_TIMEOUT = 45


def timeout_for(interval):
    return 2 * interval + 60 if interval else LEGACY_TIMEOUT


TIMEOUT_SQL = f"""CASE WHEN expected_interval_seconds BETWEEN {MIN_INTERVAL} AND {MAX_INTERVAL}
                     THEN 2 * expected_interval_seconds + 60 ELSE {LEGACY_TIMEOUT} END"""
ONLINE_SQL = f"coalesce(last_seen_at >= now() - ({TIMEOUT_SQL}) * interval '1 second', false)"
