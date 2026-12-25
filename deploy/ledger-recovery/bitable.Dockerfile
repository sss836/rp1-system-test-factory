# Preserve the site's publish-only entrypoint, credentials and approval channel.
ARG RP1_SITE_BASE=rp1-site-ledger:bitable-unified-20261223.4
FROM ${RP1_SITE_BASE}
# The same verification and rendering imports are needed by the QA attachment reader.
COPY backend/app/ /srv/backend/app/
COPY backend/alembic/versions/ /srv/backend/alembic/versions/
