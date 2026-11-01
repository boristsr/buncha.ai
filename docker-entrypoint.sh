#!/bin/sh
# Container entrypoint: apply pending schema migrations, then start the router.
#
# Alembic is the production migration path (§6 of docs/deployment.md). At startup the app no longer
# fills in a schema it did not create: schema_gate.ensure_schema creates it only for an empty
# database and otherwise only verifies it, so a database behind this build refuses to boot and names
# the command below as its repair (#257). The gate cannot run that repair itself — that is why this
# step is required, and why upgrades across releases depend on it.
# Set LLM_ROUTER_RUN_MIGRATIONS=0 to skip it; skipping it on a release with new tables or columns is
# exactly what makes the router refuse to start.
set -e

if [ "${LLM_ROUTER_RUN_MIGRATIONS:-1}" = "1" ]; then
    echo "[entrypoint] alembic upgrade head"
    alembic -c packages/router/alembic.ini upgrade head
fi

exec "$@"
