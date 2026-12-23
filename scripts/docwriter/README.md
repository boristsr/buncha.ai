# docwriter — rewrite documentation and UI text with a Gemma (#109)

A model writes the words, the code keeps them honest.

The tool is the machinery behind ticket **#109**'s ask: take text as it stands, send it to a Gemma model
with a note about what it is for, check the answer, and only then let it replace what it came from. It works
on **documentation prose, UI text and text from anywhere else** — a release note, a changelog line, a
paragraph of notes — because #223 needs the same tool for tooltips, page intros and hints, and the copy
worth fixing is not all sitting in a template.

Think of a call as handing a piece of writing to a sub-agent: you choose the block, you say what it is for
and what must stay true, it comes back rewritten, and you read it against the code before substituting it.
The block is whatever you judge worth rewriting — one tooltip, one settings-page field description, one
section of a doc, one whole article, one sentence typed at the prompt — not whatever a regex happens to
isolate.

The four steps, and where each one happens:

| step | who does it | what happens |
|---|---|---|
| 1. copy | the tool | reads the block and works on a copy; the file is untouched |
| 2. rewrite with context | the model | one `/v1/chat/completions` call with the copy plus what the text is *for* — typed on the command line, or read from the `copy note` filed beside it (#460) |
| 3. verify | the agent | reads the rewrite against the code; the tool prints the deterministic checks and refuses on any failure |
| 4. replace | the tool, only with `--apply` | prints a unified diff, writes the file when told, and leaves a `copy ok` marker beside the string it changed (#457) |

Nothing is ever written silently, and a rewrite that fails a check is never presented as usable. The marker in
step 4 is what makes the fourth step last: a string somebody reviewed is not offered to a model again on the
next pass over the same page.

## Run it

From the repo root, with the venv active (`uv sync`):

```bash
python -m scripts.docwriter list --kind title,intro,hint
python -m scripts.docwriter list --path docs --kind md --json
python -m scripts.docwriter scan --state todo            # every string, reviewed or not, from every source
python -m scripts.docwriter note \
  --path packages/router/src/buncha_ai/settings_catalog.py --key queue_per_key_depth --kind help \
  --text "How many requests one credential may have waiting at once, across the fleet's one queue." \
  --apply                                               # worked out once from the code, filed in the file
python -m scripts.docwriter rewrite \
  --path packages/router/src/buncha_ai/templates/servers.html --line 184 --kind title \
  --context "Tooltip on a server card's public id. Says that the id a client types is this prefix, not the " \
            "label shown beside it." \
  --max-words 30 --ticket 458
python -m scripts.docwriter rewrite \
  --path packages/router/src/buncha_ai/settings_catalog.py --key queue_per_key_depth --kind help \
  --keep --ticket 458                                    # read, checked, left exactly as it stands
python -m scripts.docwriter rewrite \
  --path packages/router/src/buncha_ai/settings_catalog.py --key queue_per_key_depth --kind help \
  --ticket 458                                           # no --context: `note` already filed it (#460)
python -m scripts.docwriter rewrite --text "One sentence of docs prose about queueing." \
  --context "deployment.md §2, read by an operator tuning queue_wait_timeout_s."
python -m scripts.docwriter rewrite --document docs/deployment.md --heading "agent image" \
  --context "How an operator starts the tunnel container." --context-file docs/api.md
python -m scripts.docwriter rewrite --document docs/api.md --context "Proxy reference for client authors."
echo 'A release note from anywhere.' | python -m scripts.docwriter rewrite --text - \
  --context "Changelog line for operators."
echo 'A sentence you only want rewritten.' | python -m scripts.docwriter rewrite --text - --raw \
  --context "Changelog line for operators."                          # stdout is the text alone
```

Targets are what `list` and `scan` report: `--line` is the line they print, and `--heading` matches any heading
*containing* that text (case-insensitive) — `deployment.md` has no heading called "Tunnel agent", so
"agent image" is what selects §5. A settings-catalog string can also be named by `--key`, which survives what
a marker write does to the file: inserting the `copy ok` comment moves every line number below it, so a work
list taken before an apply would otherwise point at a neighbour of the string it named. A `--context-file`
that does not exist stops the run and names the file: sending the text with half the facts it was supposed to
be checked against is the failure mode this tool exists to prevent.

The model is a Gemma, reached over the OpenAI-compatible `/v1` surface an inference client uses, with a
client key. There is no built-in endpoint: pass `--base-url` or set `DOCWRITER_BASE_URL` /
`BUNCHA_AI_BASE_URL` (or put the URL in `~/.secrets/docwriter-base-url` or
`~/projects/llm_router_next/secure_content/docwriter-base-url`), because the copy pass runs while the
instance this checkout builds is being restarted. Both `https://host` and `https://host/v1` are accepted;
the tool owns the path.

The default model is `auto`, which resolves against that endpoint's `/v1/models` in this order: the
maintainer's two models by name — `gemma-4-26B-A4B-it-MLX-8bit` then `gemma-4-31B-it-MLX-8bit`, matched on
the model name so a different server hosting the same weights still resolves — then any chat-capable model
whose id contains `gemma`, then a refusal that lists what is actually advertised. Matching only on
`gemma` would pick `box-d/embeddinggemma-2-bf16` off the real fleet, and an embedding model is a call that
cannot succeed. The model that answered is printed before the rewrite, because the 26B and the 31B produce
different prose and the ticket comment should say which one did.

Naming one id used to pin the tool to one model on one server: the id went stale the moment the allowlist
changed, and no other endpoint could be used without passing `--model`. Override with `--model` whenever
you want a specific one.

Auth and connection settings follow `scripts.loadtest`: `--base-url`, `--api-key`, `--key-file` (so a key
stays out of shell history), or `DOCWRITER_BASE_URL` / `DOCWRITER_API_KEY` / `DOCWRITER_MODEL` /
`DOCWRITER_KEY_FILE`. The equivalent `BUNCHA_AI_BASE_URL` / `BUNCHA_AI_API_KEY` /
`BUNCHA_AI_DOCWRITER_MODEL` are read too, with `DOCWRITER_*` winning, so an existing shell setup keeps
working and a copy pass can point elsewhere. The tool's own key for the maintainer's router lives in
`secure_content/` (git-ignored, mode 600) and is passed as `--key-file secure_content/<name>`.

## `list` — what can be rewritten

Reads UI strings out of templates and prose blocks out of markdown, and reports each one's location,
length, and how much of it is markup rather than prose:

```
packages/router/src/buncha_ai/templates/servers.html:50  title words=11  spans=0  Roll a different generated name. Nothing is registered until you submit.
```

| flag | meaning |
|---|---|
| `--path` | file or directory. Defaults to `packages/router/src/buncha_ai/templates` |
| `--kind` | `title` (`title="…"` tooltips), `intro` (`<p class="muted">` page blurbs), `hint` (`<small class="hint">` field hints), `md` (markdown paragraphs). Any comma-separated subset |
| `--json` | machine-readable output, for scripted passes (#223 works off this list) |
| `--limit` | cap the number of nodes |

Extraction is regex-based, so a node the patterns cannot match cleanly is skipped rather than guessed at.
Nodes whose prose is too short once the markup is lifted out — a tooltip that is only `{{ SLUG_HINT }}` —
are not offered: there is nothing there to rewrite. `list` is a starting point, not a limit: anything it
cannot report can still be rewritten as a block.

## `scan` — every string, with its review state

`list` prints candidates. `scan` answers the question an agent actually asks when it lands on a page: *what
is there, and has anyone read it already*. It reads the templates, `docs/`, `README.md` and
`settings_catalog.py`, and never calls a model — no key, and safe to run inside a test suite.

| flag | meaning |
|---|---|
| `--path` | file or directory. Default: the admin templates, `docs/`, `README.md` and `settings_catalog.py` |
| `--kind` | `title`, `intro`, `hint` (templates), `md` (docs prose), `label`, `help`, `group` (the settings catalog). Any comma-separated subset |
| `--state` | report only one of `todo`, `ok`, `keep`, `drift`, `markup` (#457) |
| `--explained` | report only strings with a written note, with an inherited one, or with neither: `--explained none` is the list of strings a rewrite would be guessing at (#460) |
| `--json` | machine-readable rows, for scripted passes |
| `--limit` | cap the rows |

```
…/settings_catalog.py:235  help  queue_global_depth      words=40  spans=0  state=todo  Maximum requests the router holds in its queue …
…/settings_catalog.py:49   label queue_per_key_depth     words=3   spans=0  state=ok    quoted_by=test_settings_page_labels.py  Per-key queue depth
```

Three columns a candidate list cannot have:

* **state**, from the `copy ok` / `copy keep` marker beside the string (#457). `todo` has never been
  through the pass. `ok` was rewritten and reviewed; `keep` was read and judged already right — the verdict
  that otherwise leaves no trace at all. `drift` was reviewed and then edited by hand, or its note was
  rewritten, so its claim no longer matches and it reopens for one re-read. `markup` means nothing is left
  once the protected spans are lifted, so nobody is asked to rewrite a `{{ SLUG_HINT }}`.
* **explained**, from what sits beside the string (#460). `written` is an explanation someone filed with
  `note`; `inherited` is a fact the module already states about that key — which Settings card it renders
  on and what that card is for, or that no control on the page changes it. A row with neither is a row a
  rewrite would take its facts from the model about, which is the count a pass drives toward zero. On the
  real catalog 197 of 278 strings are explained without anyone typing a word, because `ROUTING_GROUPS` and
  `BOOT_ONLY_HELP` already say them.
* **quoted_by**, the test files asserting on this exact phrase. Page tests quote labels and tooltips
  verbatim, so a rewrite that reads better can apply cleanly and break the suite: a flagged string changes
  in the same commit as the test that names it. The rule is two tiers on purpose — six words or more is a
  quote, shorter only if the string is phrase-shaped — because a flag that fires on assertion messages is a
  flag an agent learns to ignore. Measured on this repo it marks 18 % of rows.

The settings catalog was half the corpus and previously invisible: 278 operator-facing strings — 132 field
tooltips, 133 labels and captions, 13 card descriptions — read with `ast` rather than a regex, because a
regex cannot tell a dict *key* from its label, and cannot see that `SETTING_MEANINGS` unpacks the eight
help dicts it shares with them (reporting a string twice would make every count in the summary wrong).

## `rewrite` — a node, a string, or a whole block

| flag | meaning |
|---|---|
| `--path`, `--line`, `--kind` | select a node as `list` or `scan` reports it (`--kind` when several share a line) |
| `--key` | within `settings_catalog.py`, the settings key whose string this is — the name that survives a marker write moving the lines below it. Needs `--kind` when the key has both a label and a tooltip |
| `--text` | rewrite this string instead of a node from a file, or read it from stdin with `-` |
| `--document` | rewrite this markdown file, or one section of it with `--heading` |
| `--heading` | within `--document`, the section whose heading contains this text; the section keeps its own heading line and the rest of the file is untouched |
| `--text-file` | rewrite the block in this file, or on stdin with `-` — the way to feed in text you lifted out of a template yourself |
| `--out` | where the rewrite goes, for `--text` and `--text-file` |
| `--guard` | `markdown`, `ui` or `plain`; `auto` (default) picks by what the text contains |
| `--context` | **required** unless the string already has something filed beside it: what the text is for — which page or feature, who reads it, what must not change (#460) |
| `--context-file` | a file of facts to send *with* the text — the code references, the rules the text must not contradict |
| `--max-words` | length limit, enforced before the rewrite is shown |
| `--max-tokens` | answer budget; defaults to 4000 for a block and 800 for a node |
| `--feedback` | why the last attempt was rejected, sent to the model on the next try |
| `--candidate` | verify the text in this file instead of asking the model — no key, no call |
| `--ticket` | **required for one string in one file.** The ticket the review belongs to; it is what the written marker names (#457) |
| `--apply` | write the file, with the marker. Without it the tool only prints |
| `--keep` | record "read, and left as it stands" beside a string: writes the marker, changes no text, makes no model call and needs no key |
| `--force` | take up a string whose marker says it is already reviewed |
| `--raw` | print **only** the rewritten text on stdout; the report moves to stderr and nothing is written |
| `--model`, `--base-url`, `--api-key`, `--key-file`, `--timeout` | the model call |

`--context` is required on purpose. The difference between "make this clearer" and a rewrite that invents
behaviour is knowing that the sentence is a tooltip on a status badge and not a feature description. For a
block, `--context-file` is where the verified facts go: the function and line the text describes, what the
code actually nulls or withholds, what a page test quotes verbatim.

The instructions to the model are: keep every fact, keep technical names, ids, paths, numbers and ticket
numbers exactly, keep every placeholder exactly once, keep the layout, write plain English, and return the
text alone. If it cannot improve the text, it returns it unchanged. A block gets its own brief, worded for
whole pieces of writing; a truncated answer is refused rather than half-applied, because a document that
comes back shorter is not a document that was improved.

**`--raw` is for copy that is not going anywhere.** Two kinds of text arrive at this tool: *disposable* — a
release note about to be pasted, a ticket comment, a changelog line — and *persistent*, the text sitting in a
template, in `settings_catalog.py` or in a doc, which somebody reads again. Disposable text has no file to
hold it, so the caller wants the prose back and nothing else: `--raw` prints the rewrite on stdout and moves
the block/layout/guard/model report to stderr, where a pipe discards it and a terminal still shows it. The
checks are the same either way and are not relaxable — on a failure stdout stays empty, the reasons go to
stderr and the exit is 1 — and `--raw` with `--apply` is refused, because a write is gated on reading the
diff, which is exactly what `--raw` hides. Persistent text keeps its path, its diff and `--apply`.

## `note` — what a string is for, filed beside it (#460)

`--context` says what a piece of copy means, and then it evaporates. The person who worked out that a knob
is read only when the queue refuses, or that a card is boot-only, is the same person who would have to
work it out again next month — and a rewrite that has to re-derive the facts is a rewrite free to invent
them. `note` puts the explanation in the file instead, in that file's comment syntax, next to the string it
explains:

```bash
python -m scripts.docwriter note \
  --path packages/router/src/buncha_ai/settings_catalog.py --key queue_per_key_depth --kind help \
  --text "How many requests one credential may have waiting at once, across the fleet's one queue."
python -m scripts.docwriter note --path …/servers.html --line 184 --kind title   # what is filed now
python -m scripts.docwriter note --path …/servers.html --line 184 --text - --apply   # the note from stdin
python -m scripts.docwriter note --path …/servers.html --line 184 --remove --apply
```

| flag | meaning |
|---|---|
| `--path`, `--line`, `--key`, `--kind` | the same selection `scan` prints. `--key` survives a write moving the lines below it |
| `--text` | the explanation, or on stdin with `-`. Omit it to read what is filed now, with the string's state |
| `--remove` | take the note back out, leaving the string and its claim untouched |
| `--apply` | write the file. Without it the note is only shown as a diff |

It selects a string, never a rewrite: no model, no key, no text change, so it works on copy whose wording is
already right — which is the common case, and the reason it is a command of its own rather than a flag on
`rewrite`. The line it writes is `copy note: …`, one comment line per line of the note, **above** the
review marker, so the file reads explanation, verdict, string. A note that would close its own comment —
`#}` in a template, `-->` in markdown — is refused rather than truncated, and a string written as a
`"""` literal is refused outright, because a comment above it lands inside the string.

Then `rewrite` reads it back and sends it as context by itself, and says so in its report:

```
context Filed beside this string: Per-server cap, multiplied by the global queue depth: … Stated by the
        module that holds this string: On the Settings page this key belongs to the Queueing & admission …
        briefed by: note filed beside it + stated by the module that holds it
```

`--context` still carries whatever is *new* ("operators read this on a phone"), and it is still required
when the tool found nothing filed — that rule is what stops a rewrite inventing behaviour, and #460 does
not relax it.

**Inheritance: the context that is already machine-readable.** Most of what a settings string means belongs
to its card, not to the string, and `settings_catalog.py` already states it: `ROUTING_GROUPS` names the card
that owns each knob and what that card is for, `BOOT_ONLY_HELP` names the keys no control on the page changes.
`scan` and `rewrite` attach those to every entry of that key, which is why 197 of the catalog's 278 strings
are briefed with no typing at all, and why a field's label and its tooltip — sitting on neighbouring lines —
carry the *same* explanation instead of two that drift apart. `scan --explained none` is the remainder.

## The review marker: what a write leaves behind (#457)

An applied rewrite writes one comment line, directly above the string it changed, in the comment syntax that
file already uses:

```
{# copy ok f3a91 #456 #}      templates     (Jinja comment: invisible on the page)
# copy ok 7c2de #456          python
<!-- copy ok 21fe9 #456 -->   markdown
```

Three fields, each answering a different question. `ok` means rewritten and reviewed, `keep` means read and
deliberately left alone — both mean *a reader has been here*, which is the whole reason the marker exists.
The fingerprint is a short hash of the reviewed prose, and it is what makes the claim fail safe: text edited
by hand since then hashes differently, so `scan` reports it as `drift` and the string is open again. The
ticket is where the argument for that wording lives, so a reader can check the decision without asking anyone.

The hash covers the `copy note` beside the string as well as the sentence, because that is what the reviewer
actually read (#460). Filing a note on a string somebody already ticked reopens it, and rewriting the note
reopens it: a verdict about a string and a *different* explanation of it is not the same verdict. An empty
note hashes exactly as the sentence alone does, so no marker written before #460 reopened when the note
grammar arrived.

What the tool then refuses to do is the point of the whole mechanism:

- **a string whose marker matches its text is not offered to a model again.** `rewrite` stops with the verdict
  and the ticket it found. `--force` is the way to take it up again, and the next write *replaces* the claim in
  place rather than stacking a second comment above it — one string carries one current claim.
- **`--ticket` is required when the selection is one string in one file**, including on a preview: the marker is
  part of the diff being shown, so what is read and approved is what would be written. A whole document or
  section is exempt because there is no single string beside which to mark it.
- **`--keep`** is the verdict that would otherwise leave no trace: an agent that reads a tooltip, checks it
  against the code, and decides the wording is already right has done work the next pass would pay for twice.
  It writes the marker, changes no character, and needs no model and no key.
- **a line shared with a real comment keeps that comment.** `# #333: the model-thrash axis` above an entry
  explains why the entry exists; only the `copy …` claim inside the line is rewritten.
- **a generated block is refused.** Lines between a `<!-- generated by … -->` marker and its end marker are
  output another file produces; editing them is a divergence that shows up as a failing generator test, so the
  tool says where the string actually lives (`scan --path packages/router/src/buncha_ai/settings_catalog.py`).
- **writing into the catalog has to survive being parsed.** A replaced value is re-read with `ast` and compared
  against every other entry in that constant: if the module does not parse, or a neighbour moved, the write is
  refused. A value too long for one line is wrapped as adjacent literals with the trailing space kept inside
  each quote — the way the file already wraps one — so Python reads back exactly the sentence that was reviewed.

A fingerprint is taken over whitespace-collapsed text, which is deliberate: re-wrapping a tooltip across lines
is not a review reopening, while changing a word is.

## The guards

**`ui`** (a node, or any text with template markup): Jinja expressions, `<code>`, `<a>`, entities and every
other tag are lifted out as `[[Pn]]` markers and put back, so a rewrite cannot re-punctuate a `{{ … }}`,
re-quote an attribute or drop a `<code>`. Attribute values are lifted whole, which is why a tooltip is
rewritten through the node path — `--kind title` hands the model the attribute's own text — while a block of
markup rewrites the words *between* its tags and returns every attribute byte-for-byte.

**`markdown`** (`--document`, or text with a fence, table, heading, inline code or link): fenced examples,
tables, links, inline code and HTML comments are lifted the same way. The checks then verify the layout came
back — every fenced block byte-for-byte in the same place, the heading spine unchanged in count and level —
before the name and number rules. A `# comment` inside a fenced `bash` block is not a heading and a `|`
inside an example is not a table row: every scan is fence-aware, because rejecting a faithful rewrite is
worse than not having the check. An inline code span may wrap across one line break but never across a
blank line: an unmatched backtick in scratch prose would otherwise pair with the next span and lift whole
paragraphs out of the model's view while every check still passed.

**`plain`** (text with no markup contract): markup that happens to be in the text is still lifted and put
back, but a rewrite is not refused for *using* a quote, a brace or a backtick — a paragraph of notes is
allowed to write `"queue wait"` to introduce a term, which the template rules rejected as invented markup.
Names, numbers and length are still checked, and so is the English rule. `--guard plain` is also how a
caller says "hold this text to names only"; `--guard ui` is the opposite, and the right answer for a string
that is going back into a `title="…"` attribute even though it looks like plain prose — auto cannot know
where the text is going, so the line it prints says which guard it chose and why that is worth a look.

`auto` picks between them by reading the text — markdown structure first, then any markup or template
expression, then plain — and `--guard` overrides it. A documentation sentence containing
`` `queue_wait_timeout_s` `` is markdown: under the template guard its backtick would be refused as invented
markup.

## What the checks catch

With no model involved, on every answer and on every `--candidate`:

- every placeholder restored exactly once — a lost, duplicated or invented one is a rejection; so is a
  placeholder-shaped token the source did not carry, which catches a model writing the literal `[[Pn]]`
  it was told to preserve (#905). Text that quotes a placeholder on purpose — this file does — stays
  clean, because the comparison is against the source rather than against a pattern;
- no technical identifier lost or added: ticket numbers, route paths, repo file paths, `BUNCHA_AI_*` names,
  `snake_case` keys, dotted module paths, CamelCase names. Latin abbreviations and dotted initialisms
  (`e.g.`, `U.S.`) are prose, not names: spelling "United States" out is a clarity edit, and every part of
  such a token has to be one or two letters for that to apply, so `admin.web` and `settings_catalog.py` are
  still names;
- no number dropped ("retried after 3 failures" must not become "after a few failures");
- the `--max-words` limit respected;
- no markup added — for a UI node that means no `<`, `>`, `"`, `{`, `}` or backtick **that the original did
  not already have** (a sentence comparing `n < m` may keep comparing them), and for a document it means no
  backtick and no new protected block, so a rewrite cannot smuggle in a code span or a table. Under
  `--guard plain` the rule is off entirely;
- no CJK text: English is the source of truth and a translation is produced from the rewritten English,
  never in place of it.

A rejection prints what failed and exits non-zero, so the retry is informed rather than silent: re-run with
`--feedback "it added a claim about retries"`, or leave the original text alone. A network failure prints one
line too: a router still holding your request in its queue looks exactly like a dead endpoint from here, and
since #409 it may hold it for 600 s — longer than this tool's own 180 s read timeout — so the message names
the timeout in force and points at `--timeout`.

## The part the tool cannot do

Step 3 is judgment: read the rewrite against the code it describes and decide whether it still says true
things and is genuinely clearer. The checks guard structure, not meaning. When a rewrite is accepted, the
before/after text and the diff go in the ticket comment and the commit message, so the decision can be
spot-checked later without anyone being asked to fact-check prose.

Two limits worth knowing. A model told to keep technical names keeps a word that is *both* a setting name and
a label — handing it the pre-#230 cells keeps `owner-only`, which is the collision #230 removed — so changing
a marker word is an agent decision applied with `--candidate`, not something to ask for. And prose inside a
markdown table cell is a protected block: an article whose prose is mostly one big table has little left for
the model to rewrite, which is why `docs/api.md` is worked section by section rather than as a file.
