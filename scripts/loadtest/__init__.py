"""OpenAI-endpoint load-test tooling for the router (#92, #93).

Subcommands live in ``run.py`` (``list`` / ``probe`` / ``random`` / ``stress`` / ``soak``). Run it as
a module from the repo root::

    python -m scripts.loadtest list
    python -m scripts.loadtest probe
    python -m scripts.loadtest stress --requests 200 --concurrency 16
    python -m scripts.loadtest soak --duration 3600 --concurrency 8

See ``README.md`` in this package for the feature each command exercises.
"""
