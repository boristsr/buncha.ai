"""OpenAI-endpoint load-test tooling for the router (#92, #93).

Subcommands live in ``run.py``: ``list`` / ``probe`` / ``random`` / ``stress`` / ``soak`` /
``batchsoak`` / ``features`` / ``reasoning`` / ``realtime``, plus ``secprobe`` (#195) — the security
probe, which sends GET and HEAD only and needs no client key. Run it as a module from the repo root::

    python -m scripts.loadtest list
    python -m scripts.loadtest probe
    python -m scripts.loadtest stress --requests 200 --concurrency 16
    python -m scripts.loadtest soak --duration 3600 --concurrency 8
    python -m scripts.loadtest secprobe --base-url http://127.0.0.1:8000 --json-out secprobe.jsonl

See ``README.md`` in this package for the feature each command exercises.
"""
