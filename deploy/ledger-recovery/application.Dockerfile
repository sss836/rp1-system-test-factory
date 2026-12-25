# Offline overlay. Supply the verified role-specific image as RP1_SITE_BASE for workers.
ARG RP1_SITE_BASE=rp1-site-ledger:mfg-unified-20261223.4
FROM ${RP1_SITE_BASE}
COPY backend/app/ /srv/backend/app/
COPY backend/alembic/versions/ /srv/backend/alembic/versions/
