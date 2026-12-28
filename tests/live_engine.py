"""The repo's echo engine with its advertised ids named from the environment (#1212).

`scripts/loadtest/fake_engine` is the right engine to put behind a federated peer: it speaks
`/v1/models`, `/v1/chat/completions` and streaming, and it echoes the prompt back, so an answer that
contains the prompt is proof the request travelled to *the other router's* machine rather than being
served locally. Its CLI takes a port, and #1212's child must let uvicorn pick one, so the child serves
this module instead and the model names come from `LIVE_ENGINE_MODELS`.

Importing this module is the configuration step: `configure` runs at import, so `--app live_engine:app`
serves an engine already advertising what the test asked for.
"""
from __future__ import annotations

import os

from scripts.loadtest.fake_engine import CONFIG, app, configure

configure(models=[m.strip() for m in os.environ.get("LIVE_ENGINE_MODELS", "box-echo").split(",")
                  if m.strip()])
CONFIG["latency_ms"] = 0.0

__all__ = ["app"]
