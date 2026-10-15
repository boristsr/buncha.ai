#!/bin/sh
# Container entrypoint: apply pending schema migrations, then start the router.
#
# Alembic is the production migration path (§9). The app also runs an idempotent
# create_all at startup, but create_all never ALTERs an existing table, so upgrades
# across releases depend on this step. Set LLM_ROUTER_RUN_MIGRATIONS=0 to skip it.
set -e

if [ "${LLM_ROUTER_RUN_MIGRATIONS:-1}" = "1" ]; then
    echo "[entrypoint] alembic upgrade head"
    alembic -c packages/router/alembic.ini upgrade head
fi

exec "$@"
