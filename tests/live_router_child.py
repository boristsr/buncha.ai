"""Serve one app in a child process on a kernel-chosen port, and report that port (#1212).

Run by `tests/live_router.py`, never by pytest directly. Two facts make a child necessary:

* **One router per process.** `config.get_settings()`, `db.get_session_factory()` and the engine are
  module singletons, so two routers in one interpreter would share one settings object and one database.
  A federation is a fact between two boxes, so the test needs two processes.
* **The port cannot be guessed.** #935 removed the bind-then-close pattern from the suite because a
  stranger can take the number between the close and uvicorn's bind. Here the child does what
  `tests/live_uvicorn.py` does — uvicorn binds port `0` and the number is read off the socket it bound —
  and writes it to `--port-file` for the parent to read. The parent never picks a port, so there is no
  interval to lose one in.

The app is an import string (`module:attribute`, `attribute` defaulting to `app`) so the same child serves
the router (`buncha_ai.main:app`) and the echo engine (`live_engine:app`, #1212's wrapper around
`scripts/loadtest/fake_engine`). TLS arguments are passed through for the same reason §5 needs them: a
peer's address is HTTPS-only, so the certificate handshake is part of what is being tested.

SIGTERM is uvicorn's own shutdown, and the parent terminates the child, so nothing here installs handlers.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
from pathlib import Path

import live_uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, help="import string: module or module:attribute")
    parser.add_argument("--port-file", required=True, help="written once the server has bound")
    parser.add_argument("--certfile")
    parser.add_argument("--keyfile")
    args = parser.parse_args()

    module_name, _, attribute = args.app.partition(":")
    app = getattr(importlib.import_module(module_name), attribute or "app")

    async def serve_forever() -> None:
        live = await live_uvicorn.start(
            app, ssl_certfile=args.certfile, ssl_keyfile=args.keyfile)
        await asyncio.to_thread(Path(args.port_file).write_text, str(live.port), encoding="utf-8")
        # `live.task` is `server.serve()`: awaiting it keeps the process alive until SIGTERM or a fatal
        # startup error, which is exactly the lifetime the parent is waiting on.
        await live.task

    asyncio.run(serve_forever())


if __name__ == "__main__":
    main()
