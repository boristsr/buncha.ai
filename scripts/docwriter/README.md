# docwriter — rewrite documentation and UI text with a local Gemma (#109)

A model writes the words, the code keeps them honest.

The tool is the machinery behind ticket **#109**'s ask: take text as it stands, send it to a Gemma model
served by the router with a note about what it is for, check the answer, and only then let it replace
what it came from. It works on **documentation prose and UI text alike**, because #223 needs the same
tool for tooltips, page intros and hints.

The four steps, and where each one happens:

| step | who does it | what happens |
|---|---|---|
| 1. copy | the tool | reads the node (or `--text`) and works on a copy; the file is untouched |
| 2. rewrite with context | the model | one `/v1/chat/completions` call with the copy plus a note about the text |
| 3. verify | the agent | reads the rewrite against the code; the tool prints the deterministic checks and refuses on any failure |
| 4. replace | the tool, only with `--apply` | prints a unified diff, writes the file when told |

Nothing is ever written silently, and a rewrite that fails a check is never presented as usable.

## Run it

From the repo root, with the venv active (`uv sync`):

```bash
python -m scripts.docwriter list --kind title,intro,hint
python -m scripts.docwriter list --path docs --kind md --json
python -m scripts.docwriter rewrite \
  --path packages/router/src/llm_router/templates/servers.html --line 150 --kind title \
  --context "Status badge on the servers table. Says why a degraded server is excluded from routing." \
  --max-words 30
python -m scripts.docwriter rewrite --text "One sentence of docs prose about queueing." \
  --context "deployment.md §5, read by an operator tuning queue_wait_timeout_s."
```

The model is a Gemma the router serves, reached through the proxy with a client key — so the rewrite
path exercises the same `/v1` surface an inference client uses. Default model
`box-anon/gemma-4-26B-A4B-it-MLX-8bit` (maintainer's choice for the #223 pass, comment 5516);
override with `--model`, or `LLM_ROUTER_DOCWRITER_MODEL`.

Auth and connection settings follow `scripts.loadtest`: `--base-url` / `LLM_ROUTER_BASE_URL`,
`--api-key` / `LLM_ROUTER_API_KEY`, or `--key-file` so a key stays out of shell history.

## `list` — what can be rewritten

Reads UI strings out of templates and prose blocks out of markdown, and reports each one's location,
length, and how much of it is markup rather than prose:

```
packages/router/src/llm_router/templates/servers.html:150  title  words=18  spans=2  The health monitor …
```

| flag | meaning |
|---|---|
| `--path` | file or directory. Defaults to `packages/router/src/llm_router/templates` |
| `--kind` | `title` (`title="…"` tooltips), `intro` (`<p class="muted">` page blurbs), `hint` (`<small class="hint">` field hints), `md` (markdown paragraphs). Any comma-separated subset |
| `--json` | machine-readable output, for scripted passes (#223 works off this list) |
| `--limit` | cap the number of nodes |

Extraction is regex-based, so a node the patterns cannot match cleanly is skipped rather than guessed
at. Nodes whose prose is too short once the markup is lifted out — a tooltip that is only
`{{ SLUG_HINT }}` — are not offered: there is nothing there to rewrite.

## `rewrite` — one node, or one bare string

| flag | meaning |
|---|---|
| `--path`, `--line`, `--kind` | select a node as `list` reports it (`--kind` when several share a line) |
| `--text` | rewrite this string instead of a node from a file |
| `--context` | **required.** What the text is for: which page or feature, who reads it, what must not change |
| `--max-words` | length limit, enforced before the rewrite is shown |
| `--feedback` | why the last attempt was rejected, sent to the model on the next try |
| `--candidate` | verify the text in this file instead of asking the model — no key, no call |
| `--apply` | write the file. Without it the tool only prints |
| `--model`, `--base-url`, `--api-key`, `--key-file`, `--timeout` | the model call |

`--context` is required on purpose. The difference between "make this clearer" and a rewrite that
invents behaviour is knowing that the sentence is a tooltip on a status badge and not a feature
description.

The instructions to the model are: keep every fact, keep technical names, ids, paths, numbers and ticket
numbers exactly, keep every placeholder exactly once, write plain English, be shorter and clearer, and
return the text alone. If it cannot improve the text, it returns it unchanged.

## What the checks catch

Markup and template expressions inside a UI string are lifted out before the model sees it and put back
afterwards, so a rewrite cannot re-punctuate a `{{ … }}` or drop a `<code>`. Then, with no model involved:

- every placeholder restored exactly once — a lost, duplicated or invented one is a rejection;
- no technical identifier lost or added: ticket numbers, route paths, repo file paths, `LLM_ROUTER_*`
  names, `snake_case` keys, dotted module paths, CamelCase names;
- no number dropped ("retried after 3 failures" must not become "after a few failures");
- the `--max-words` limit respected;
- no markup characters added — a rewrite goes inside a `title="…"` attribute or a text node, so `<`, `>`,
  `"`, `{`, `}` and backticks are refused;
- no CJK text: English is the source of truth and a translation is produced from the rewritten English,
  never in place of it.

A rejection prints what failed and exits non-zero, so the retry is informed rather than silent: re-run
with `--feedback "it added a claim about retries"`, or leave the original text alone.

## The part the tool cannot do

Step 3 is judgment: read the rewrite against the code it describes and decide whether it still says true
things and is genuinely clearer. The checks guard structure, not meaning. When a rewrite is accepted, the
before/after text and the diff go in the ticket comment and the commit message, so the decision can be
spot-checked later without anyone being asked to fact-check prose.
