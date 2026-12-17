# Keep the site's publish-only Feishu worker and its Alembic guard intact.
FROM rp1-site-ledger:bitable-wifi-20261217.1
COPY backend/alembic/versions/0015_ledger_backups.py /srv/backend/alembic/versions/
