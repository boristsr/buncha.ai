"""One entry point for the router process: serve, or run a read-only packaged command (#287).

Why this is a subcommand of `llm-router` and not a script in `scripts/` — the reason the maintainer
recorded on #287: `Dockerfile.router` copies only the virtualenv, the Alembic scripts and the entrypoint
into the image, with no repo checkout. In a Docker deployment the operator has a compose file, an `.env`
and a `data/` directory, so a repo-only tool cannot be run where the restore happens. And the sharpest
check the preflight performs, "can this environment read the keys this file holds", needs the same secret
resolution `engine_keys.py` does with the container's environment — which a stray script cannot reproduce
faithfully. The packaged entry point is the only place both are true.

`run` stays the default and takes no arguments, so every existing command line keeps working exactly as
now: the console script, `docker-entrypoint.sh`'s `exec "$@"`, the compose healthcheck, and every
documented `llm-router` invocation starts the server. An argument that is not a known subcommand is
refused with a usage line rather than starting a server nobody asked for — a typo in a systemd unit should
boot nothing, and a subcommand typed with the wrong spelling should not silently become a boot.
"""
from __future__ import annotations

import sys
from typing import IO

USAGE = "usage: llm-router [run] | llm-router restore-preflight <backup.db>"
HELP = (
    "  run                     start the router (the default when no subcommand is given)\n"
    "  restore-preflight FILE  read-only check of a database backup before restoring it (#287):\n"
    "                          schema revision, engine-key readability, row counts, how far back\n"
    "                          the restore goes, and the stale -wal/-shm step. Exits non-zero when\n"
    "                          the file cannot be read, its schema is behind this build, or a stored\n"
    "                          engine key is unreadable here."
)


def dispatch(argv: list[str], out: IO[str] | None = None, err: IO[str] | None = None) -> int:
    """Run the subcommand `argv` names, or start the server when it names none.

    Returns the process exit code. Starting the server never returns normally — uvicorn runs until the
    process is asked to stop — so only the command paths produce a code, and the entry point turns a
    non-zero one into a `SystemExit`.
    """
    stream = out or sys.stdout
    errors = err or sys.stderr
    if not argv or argv[0] == "run":
        if len(argv) > 1:
            errors.write(f"llm-router: 'run' takes no arguments, got: {' '.join(argv[1:])}\n")
            errors.write(USAGE + "\n")
            return 2
        # Imported here rather than at module scope: the server's own start path then pays nothing for
        # the command modules, and `llm_router.cli` is only ever loaded by the console entry point.
        from .main import serve

        serve()
        return 0
    if argv[0] in ("-h", "--help", "help"):
        stream.write(USAGE + "\n")
        stream.write(HELP + "\n")
        return 0
    if argv[0] == "restore-preflight":
        from .restore_preflight import preflight

        return preflight(argv[1:], out=stream)
    errors.write(f"llm-router: unknown subcommand '{argv[0]}'\n")
    errors.write(USAGE + "\n")
    errors.write("  Available: run (default), restore-preflight. The router was not started.\n")
    return 2
