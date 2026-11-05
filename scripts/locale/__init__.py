"""Authoring-time tooling for the UI message catalogs (#353).

Nothing in here runs inside the router. Extraction, the Pirate generator and the coverage report all
produce the committed `.po` files; a browser reads those catalogs through `llm_router.i18n` and knows
nothing about how they were made. That separation is the point of the ticket: Pirate is a catalog like
any other locale, so the machinery Chinese will use is the machinery Pirate exercises.

Run the whole pipeline with `uv run python -m scripts.locale.sync`.
"""
