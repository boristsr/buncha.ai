"""Authoring-time tooling for the UI message catalogs (#353).

Nothing in here runs inside the router. Extraction, the merge and the catalog author all produce the
committed `.po` files; a browser reads those catalogs through `buncha_ai.i18n` and knows nothing about
how they were made. That separation is the point of the ticket: Pirate is a catalog like any other
locale, so the machinery Chinese will use is the machinery Pirate exercises.

Two commands, in order:

```bash
uv run python -m scripts.locale.sync    # extract, merge new ids into every locale, report coverage
uv run python -m scripts.locale.author --locale pir   # translate what is blank, checking every answer
```

`sync` never calls a model and never rewrites a finished entry; neither command takes translation *away*
— an entry that would come back shorter or empty is refused by both, on the one rule in `sync.py`, and
`--allow-loss` is what a person says when the shorter sentence is the point (#647). `author` is the one
that asks a Gemma, and it is the same command a second language runs (#498) — its voice lives in
`briefs.py`, and a locale with no brief there is a person's catalog, which this code leaves alone. With
`--verify-model` a second, different model reads every answer the checks accepted before it is written
(#647).
"""
