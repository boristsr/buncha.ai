"""#109: the docwriter tool's own behaviour — guarding, checking, extracting, and never writing early.

The tool's job is the fourth step of a four-step workflow (copy -> rewrite with context -> the agent
verifies -> replace), and the parts a model cannot be trusted with are the ones tested here: the markup
and template expressions inside a UI string must survive a rewrite untouched, a rewrite that renames or
invents an identifier must be refused rather than shown as a candidate, and the file must not change
until ``--apply`` says so.
"""
from __future__ import annotations

import io
import json
import tomllib
from pathlib import Path

import httpx
import pytest
from scripts.docwriter import gemma, nodes
from scripts.docwriter.catalog import CATALOG_KINDS
from scripts.docwriter.cli import REPO_ROOT, build_parser, main
from scripts.docwriter.documents import check_document, check_document_plain, guard_document
from scripts.docwriter.scan import quote_index, rows_for
from scripts.docwriter.spans import check, check_plain, guard, identifiers, word_count

TEMPLATE = """<h1>Servers</h1>
<p class="muted">
  Engines the router knows about. A <code>degraded</code> server is excluded from routing and retried
  automatically; see the health section (#143) for the threshold.
</p>
{% for s in servers %}
  <span class="status" title="{% if s.status.value == 'degraded' %}The health monitor cannot reach {{ s.name }}; requests skip it and the probe retries.{% endif %}">{{ s.status.value }}</span>
  <button class="btn-secondary" title="Re-probe the engine now: re-detect its engine family and re-read context and capabilities for every advertised model.">Refresh models</button>
{% endfor %}
<small class="hint">{{ SLUG_HINT }}</small>
<small class="hint">Stored encrypted in the router and sent to the engine as <code>Authorization: Bearer …</code>.</small>
"""

DOC = """# Deployment

Headings are not prose.

| col | col |
|---|---|
| a | b |

```
code fence content
```

The router reads its configuration from environment variables prefixed ``BUNCHA_AI_``, and every
value has a default so a bare ``buncha-ai`` start works. ``queue_wait_timeout_s`` bounds how long a
request waits for a free slot before the router answers 504.

- A list item that is long enough prose to be worth rewriting on its own for the review.
"""


@pytest.fixture(autouse=True)
def _docwriter_endpoint(monkeypatch):
    """The tool has no built-in host, so tests that call a model name an endpoint the way a run must."""
    monkeypatch.setenv("DOCWRITER_BASE_URL", "https://router.example")


def _write(root: Path, name: str, content: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# --- protected spans ---------------------------------------------------------------------------

def test_the_markup_and_template_inside_a_string_is_protected():
    text = 'The health monitor cannot reach {{ s.name }}; it uses <code>degraded</code> and retries.'
    guarded = guard(text)
    assert guarded.spans == ("{{ s.name }}", "<code>degraded</code>")
    assert "{{" not in guarded.prose and "<code>" not in guarded.prose
    assert "[[P0]]" in guarded.prose and "[[P1]]" in guarded.prose


def test_restore_puts_every_span_back_in_place():
    text = 'Read <code>queue_wait_timeout_s</code> before the 504.'
    guarded = guard(text)
    assert guarded.restore('Check [[P0]] first; the router answers 504.') == \
        'Check <code>queue_wait_timeout_s</code> first; the router answers 504.'


def test_a_lost_duplicated_or_invented_placeholder_is_refused():
    guarded = guard("A <code>x</code> and {{ y }}")
    with pytest.raises(ValueError, match="missing"):
        guarded.restore("A [[P0]] and nothing else")
    with pytest.raises(ValueError, match="duplicated"):
        guarded.restore("[[P0]] [[P0]] [[P1]]")
    with pytest.raises(ValueError, match="invented"):
        guarded.restore("[[P0]] [[P1]] [[P2]]")


def test_text_that_already_holds_a_placeholder_is_not_guessed_at():
    with pytest.raises(ValueError, match="already contains"):
        guard("literal [[P0]] in the source")


# --- deterministic checks ----------------------------------------------------------------------

def test_a_rewrite_that_keeps_the_facts_passes():
    original = "The health monitor excludes a degraded server from routing (#143)."
    assert check(original, "A degraded server is excluded from routing (#143).") == []


def test_a_renamed_setting_or_path_is_rejected():
    original = "The router answers 504 when queue_wait_timeout_s expires, per docs/deployment.md."
    failures = check(original, "The router answers 504 when the queue timeout expires.")
    assert any("queue_wait_timeout_s" in f for f in failures)
    assert any("docs/deployment.md" in f for f in failures)


def test_an_invented_identifier_is_rejected_even_when_the_prose_is_clean():
    failures = check("Requests queue until a slot frees.", "Requests queue until a slot frees "
                                                          "under max_concurrent per #99.")
    assert any("identifiers added" in f for f in failures)


def test_ordinary_abbreviations_are_not_identifiers():
    assert check("The engine, e.g. vLLM, streams SSE.", "For example an engine such as vLLM streams SSE.") == []


def test_a_dotted_initialism_is_prose_rather_than_a_name():
    """Arbitrary text is full of dotted initialisms; spelling one out is a clarity edit, not a lost fact.

    `U.S.` matched the dotted-module-path pattern, so "United States" was refused as a dropped identifier.
    The exception is shaped like the failure: a token whose *every* part is one or two letters. A real
    dotted name has a longer part, so this cannot let `admin.web` or `settings_catalog.py` slip through.
    """
    assert identifiers("Offices in the U.S., U.K. and D.C.") == set()
    assert check("Released in the U.S. and Canada.", "Released in the United States and Canada.") == []
    assert check("Read it in Ph.D. style per queue_wait_timeout_s.", "Read it in Ph.D. style, "
                                                                     "after queue_wait_timeout_s.") == []


def test_prose_that_happens_to_use_a_slash_is_not_a_path():
    assert identifiers("and/or a token") == set()


def test_the_length_limit_is_enforced_before_a_rewrite_is_shown():
    original = "Re-probe the engine now and re-read the advertised model list."
    assert check(original, "Probe the engine again and re-read its models.", max_words=20) == []
    assert any("too long" in f for f in check(original, " ".join(["word"] * 25), max_words=20))


def test_markup_characters_and_cjk_are_both_refused():
    original = "The router reads BUNCHA_AI_PORT."
    assert any("markup characters" in f for f in check(original, 'The router reads BUNCHA_AI_PORT as <b>text</b>.'))
    assert any("non-English" in f for f in check(original, "路由器读取 BUNCHA_AI_PORT."))


def test_markup_the_source_already_had_is_not_reported_as_added():
    """The rule is "do not *introduce* markup", so a comparison the original already wrote is allowed.

    The check asked whether the rewrite contained a `<`, whatever the original said, so "n < m" in a
    sentence could only survive by being reworded out of existence.
    """
    original = "A request with n < m is queued ahead."
    assert check(original, "Requests where n < m go to the front of the queue.") == []


def test_text_without_a_markup_contract_may_quote_a_term():
    """`allow_markup` is the plain guard: names, numbers and length are still checked, quotes are not.

    A tooltip may not gain a `"`, because it lives inside `title="…"`. A release note may, because that is
    how a piece of prose introduces a term, and refusing it made the tool unusable for text that was not
    lifted out of a template.
    """
    original = "The router holds a request until a slot frees, or until 60 seconds pass."
    rewrite = 'The router holds a request until a slot frees, or gives up after 60 seconds — the "queue wait".'
    assert check(original, rewrite) != [], "the strict rules still refuse an added quote"
    assert check(original, rewrite, allow_markup=True) == []
    assert any("markup characters" in f
               for f in check_plain(original, rewrite.replace(" — the", ". The"), allow_markup=False))
    assert check_plain(original, rewrite, allow_markup=True) == []
    # The plain guard is not a free pass: a renamed setting key or a dropped number is still a refusal.
    assert any("identifiers dropped" in f
               for f in check("Set queue_wait_timeout_s to 60.", "Set the queue timeout to 60.",
                              allow_markup=True))
    assert any("numbers dropped" in f
               for f in check("Retried after 3 failures.", "Retried after a few more failures.",
                              allow_markup=True))


def test_a_placeholder_echoed_from_the_instructions_is_refused():
    """`[[Pn]]` is how this tool's own prose *names* its markers, so a model repeats it literally.

    Only `[[P0]]`-shaped tokens are placeholders, so the invented-placeholder check cannot see the
    echo, `[` and `]` are not markup characters, and the artifact reached the printed diff on the end
    of an otherwise good rewrite (#905). The check refuses it instead of offering it for `--apply`.
    """
    original = "Excludes a {{ s.name }} that reports degraded (#143)."
    assert check(original, "Excludes the [[P0]] that reports degraded (#143).") == []
    echoed = check(original, "Excludes the [[P0]] that reports degraded (#143). [[Pn]]")
    assert any("placeholders added" in f and "[[Pn]]" in f for f in echoed)
    # The hand-written path is held to the same rule, and prose that legitimately *quotes* a
    # placeholder — this tool's own README and docstrings do — is not a violation of it.
    assert any("placeholders added" in f
               for f in check_plain("Excludes a degraded server.", "Excludes a degraded server [[Pn]]."))
    assert check_plain("Rewrites text, leaving [[Pn]] markers where markup was lifted.",
                       "Rewrites text and leaves [[Pn]] markers where markup was lifted.") == []
    # Same rule on the markdown path, which guards fenced blocks rather than inline spans.
    doc = "The router logs `degraded` servers (#143).\n"
    assert check_document(doc, "The router logs [[P0]] servers (#143).\n") == []
    assert any("placeholders added" in f and "[[Pn]]" in f
               for f in check_document(doc, "The router logs [[P0]] servers (#143). [[Pn]]\n"))
    assert any("placeholders added" in f
               for f in check_document_plain(doc, "The router logs `degraded` servers (#143) [[Pn]].\n"))


def test_a_dropped_number_is_a_finding():
    assert any("numbers dropped" in f for f in check("Retried after 3 failures.", "Retried after a few failures."))


def test_a_protected_span_counts_as_one_word():
    assert word_count("<code>queue_wait_timeout_s</code> bounds the queue") == 4


def test_a_hand_written_candidate_is_checked_with_the_same_rules():
    original = ("Excludes a <code>degraded</code> server from routing (#143) and retried after 3 failures.")
    # Moving the markup earlier in the sentence is a legitimate edit.
    assert check_plain(original, "A <code>degraded</code> server is excluded from routing (#143), "
                                  "retried after 3 failures.") == []
    assert any("protected spans dropped" in f
               for f in check_plain(original, "Excludes a degraded server from routing (#143), "
                                              "retried after 3 failures."))
    assert any("identifiers dropped" in f
               for f in check_plain(original, "Excludes a <code>degraded</code> server, retried "
                                              "after 3 failures."))
    assert any("numbers dropped" in f
               for f in check_plain(original, "Excludes a <code>degraded</code> server from routing "
                                              "(#143), retried after a few failures."))
    assert any("too long" in f for f in check_plain(original, " ".join(["word"] * 25), max_words=20))
    # Invented markup is refused even when the candidate already carries markup: a new element is
    # reported as a protected span that was added, and a bare comparison sign in the sentence is
    # reported as a markup character, because neither belongs in a node the page renders as text.
    invented = check_plain(original, 'Excludes a <code>degraded</code> server <b>(#143)</b>, '
                                     "retried after 3 failures.")
    assert any("protected spans added" in f for f in invented)
    stray = check_plain(original, "Excludes a degraded server from routing (#143) when n < m > 3, "
                                  "retried after 3 failures.")
    assert any("markup characters added" in f for f in stray)


def test_a_candidate_written_by_the_agent_is_verified_without_a_model(tmp_path, capsys):
    path = _write(tmp_path, "servers.html", TEMPLATE)
    candidate = _write(tmp_path, "candidate.txt",
                       "Probe the engine again: re-detect its engine family and re-read context and "
                       "capabilities for every advertised model.")
    assert main(["rewrite", "--path", str(path), "--line", "8", "--kind", "title",
                 "--context", "Admin tooltip.", "--candidate", str(candidate), "--ticket", "109"],
                completer=_fake_completer("must not be called")) == 0
    assert path.read_text(encoding="utf-8") == TEMPLATE, "--candidate still does not write without --apply"
    out = capsys.readouterr().out
    assert "candidate " in out and "Probe the engine again" in out and "not written" in out
    assert "--- a/" in out and "+++ b/" in out


def test_a_rejected_candidate_is_not_written(tmp_path, capsys):
    path = _write(tmp_path, "servers.html", TEMPLATE)
    candidate = _write(tmp_path, "candidate.txt",
                       "Probe the engine again, per #99, and re-read its advertised models list now.")
    assert main(["rewrite", "--path", str(path), "--line", "8", "--kind", "title", "--context", "Tip.",
                 "--candidate", str(candidate), "--apply", "--ticket", "109"]) == 1
    assert path.read_text(encoding="utf-8") == TEMPLATE
    assert "identifiers added" in capsys.readouterr().err


def test_a_candidate_needs_no_client_key(tmp_path):
    path = _write(tmp_path, "servers.html", TEMPLATE)
    candidate = _write(tmp_path, "candidate.txt",
                       "Probe the engine again and re-read its advertised model list.")
    assert main(["rewrite", "--path", str(path), "--line", "8", "--kind", "title", "--context", "Tip.",
                 "--candidate", str(candidate), "--apply", "--ticket", "109"]) == 0
    assert "Probe the engine again" in path.read_text(encoding="utf-8")


def test_a_missing_candidate_file_is_reported(tmp_path, capsys):
    path = _write(tmp_path, "servers.html", TEMPLATE)
    assert main(["rewrite", "--path", str(path), "--line", "8", "--kind", "title", "--context", "Tip.",
                 "--candidate", str(tmp_path / "absent.txt"), "--ticket", "109"]) == 2
    assert "no such --candidate file" in capsys.readouterr().err


def test_a_multi_line_node_is_wrapped_back_so_the_file_stays_readable(tmp_path):
    body = " ".join(["sentence"] * 40)
    path = _write(tmp_path, "long.html", f'<p class="muted">\n  {body}\n</p>\n')
    source = path.read_text(encoding="utf-8")
    node = next(n for n in nodes.extract(path, tmp_path) if n.kind == "intro")
    updated = node.replace(source, " ".join(["word"] * 40))
    assert updated.startswith('<p class="muted">\n')
    assert all(len(line) <= nodes._WRAP_WIDTH for line in updated.splitlines())
    assert all(line.startswith("  ") for line in updated.splitlines()[1:-1]), "the indent is kept"
    assert updated.endswith("\n</p>\n")
    assert updated.splitlines()[1].startswith("  word word")


# --- extraction --------------------------------------------------------------------------------

def test_list_finds_tooltips_intros_and_hints(tmp_path):
    _write(tmp_path, "servers.html", TEMPLATE)
    found = nodes.extract(tmp_path / "servers.html", tmp_path)
    kinds = [(n.kind, n.line) for n in found]
    assert ("intro", 2) in kinds
    assert ("hint", 11) in kinds
    titles = [n for n in found if n.kind == "title"]
    assert len(titles) == 2, "the Jinja-condoled tooltip and the Refresh models tooltip"
    assert any(n.line == 7 for n in titles)
    refresh = next(n for n in titles if "Refresh models" in n.text or "Re-probe" in n.text)
    assert refresh.prose_words >= 4
    assert refresh.protected_spans == 0


def test_a_node_that_is_only_a_template_expression_is_not_offered(tmp_path):
    _write(tmp_path, "servers.html", TEMPLATE)
    found = nodes.extract(tmp_path / "servers.html", tmp_path)
    assert all("SLUG_HINT" not in n.text for n in found)


def test_a_node_carries_its_surrounding_markup_as_protected_spans(tmp_path):
    _write(tmp_path, "servers.html", TEMPLATE)
    intro = next(n for n in nodes.extract(tmp_path / "servers.html", tmp_path) if n.kind == "intro")
    assert intro.protected_spans == 1
    assert intro.prose_words > 10


def test_markdown_paragraphs_carry_their_heading(tmp_path):
    _write(tmp_path, "deployment.md", DOC)
    found = nodes.extract(tmp_path / "deployment.md", tmp_path)
    texts = [n.text for n in found]
    assert any("BUNCHA_AI_" in t for t in texts)
    assert any("queue_wait_timeout_s" in t for t in texts)
    assert all(n.note == "Deployment" for n in found)
    assert all("code fence content" not in n.text for n in found), "fenced code is not prose"
    assert all(n.kind == "md" for n in found)
    assert all("| col |" not in n.text for n in found), "a table is not prose"


def test_replace_touches_only_the_node_and_rewraps_markdown(tmp_path):
    path = _write(tmp_path, "deployment.md", DOC)
    source = path.read_text(encoding="utf-8")
    node = next(n for n in nodes.extract(path, tmp_path) if "queue_wait_timeout_s" in n.text)
    updated = node.replace(source, "Set ``BUNCHA_AI_*`` variables to configure the router. Every value "
                                    "has a default, so a bare ``buncha-ai`` start works. A request "
                                    "waiting for a slot gets 504 after ``queue_wait_timeout_s``.")
    assert updated != source
    assert "# Deployment" in updated and "```" in updated and "| col |" in updated
    assert node.text not in updated
    changed = [a for a, b in zip(source.splitlines(), updated.splitlines(), strict=False) if a != b]
    assert changed, "the swap is visible as changed lines"


# --- the CLI: nothing is written silently ------------------------------------------------------

def _fake_completer(reply: str):
    calls: list[dict] = []

    def _complete(prose, **kwargs):
        calls.append({"prose": prose, **kwargs})
        return reply

    _complete.calls = calls  # type: ignore[attr-defined]
    return _complete


def _rewrite_args(path: Path, line: int, extra: list[str] | None = None) -> list[str]:
    return ["rewrite", "--path", str(path), "--line", str(line), "--context", "Admin tooltip.",
            "--api-key", "sk-lr-test", *(extra or [])]


def test_rewrite_prints_a_diff_and_writes_nothing_without_apply(tmp_path, capsys):
    path = _write(tmp_path, "servers.html", TEMPLATE)
    completer = _fake_completer("Probe the engine again and re-read its advertised models.")
    assert main([*_rewrite_args(path, 8), "--kind", "title", "--ticket", "109"], completer=completer) == 0
    written = path.read_text(encoding="utf-8")
    assert written == TEMPLATE, "without --apply the file is untouched"
    out = capsys.readouterr().out
    assert "not written" in out
    assert "--- a/" in out and "+++ b/" in out
    assert "Probe the engine again" in out
    # The marker is in the preview, not only in the write: what is shown is what would land in the file.
    assert "{# copy ok " in out, "the diff a caller reads already carries the claim it would write (#457)"
    # The model saw the prose with placeholders, never the markup.
    assert "<code>" not in completer.calls[0]["prose"]
    assert completer.calls[0]["context"] == "Admin tooltip."


def test_rewrite_writes_only_when_asked(tmp_path):
    path = _write(tmp_path, "servers.html", TEMPLATE)
    assert main(_rewrite_args(path, 8, ["--apply", "--ticket", "109"]),
                completer=_fake_completer("Probe the engine again and re-read its advertised models.")) == 0
    assert "Probe the engine again" in path.read_text(encoding="utf-8")
    assert "Re-probe the engine now" not in path.read_text(encoding="utf-8")


def test_a_node_apply_rewrites_that_string_and_not_the_file(tmp_path):
    """`--apply` on a node swaps the node's slice, leaving the rest of the template byte-for-byte (#109).

    A node is a slice of a template, not a file. Splicing the answer in place of the whole source wrote
    the rewritten tooltip back as the *entire* file — every macro, loop, tag and attribute around it gone,
    with the tool still exiting 0 and printing a diff that read like a one-paragraph edit. The page tests
    caught it as "template does not export stats_table"; the tool must never be able to do this.
    """
    path = _write(tmp_path, "servers.html", TEMPLATE)
    assert main(_rewrite_args(path, 8, ["--kind", "title", "--apply", "--ticket", "109"]),
                completer=_fake_completer("Probe the engine again and re-read its advertised models.")) == 0
    written = path.read_text(encoding="utf-8")
    assert "Probe the engine again" in written
    assert "<h1>Servers</h1>" in written, "the file's own markup survives"
    assert "{% for s in servers %}" in written and "{% endfor %}" in written
    assert "{{ SLUG_HINT }}" in written, "another node on another line is untouched"
    assert "Engines the router knows about" in written, "the intro paragraph is not the node under rewrite"


def test_a_multiline_node_is_spliced_back_inside_its_tags(tmp_path):
    path = _write(tmp_path, "intro.html", TEMPLATE)
    candidate = _write(tmp_path, "cand.txt",
                       "Servers the router routes to. A <code>degraded</code> server is excluded from "
                       "routing and retried automatically; see the health section (#143) for the "
                       "threshold.\n")
    assert main(_rewrite_args(path, 2, ["--kind", "intro", "--candidate", str(candidate), "--apply",
                                        "--ticket", "109"])) == 0
    written = path.read_text(encoding="utf-8")
    before_tag, tag, rest = written.partition('<p class="muted">')
    assert before_tag.startswith("<h1>Servers</h1>\n"), "the file's own markup is still first"
    claim = before_tag.rstrip().splitlines()[-1]
    assert claim.startswith("{# copy ok ") and claim.endswith("#109 #}"), (
        "the line directly above the reviewed string is the review marker, in Jinja's comment syntax "
        "(#457)")
    assert tag == '<p class="muted">' and rest.startswith("\n  Servers the router routes to."), \
        "the opening tag still opens the paragraph it opened"
    assert "Servers the router routes to" in written
    assert "</p>\n{% for s in servers %}" in written, "the closing tag and the loop after it survive"
    assert "Re-probe the engine now" in written and "<code>degraded</code>" in written


def test_a_failed_check_means_no_diff_and_no_write(tmp_path, capsys):
    path = _write(tmp_path, "servers.html", TEMPLATE)
    assert main(_rewrite_args(path, 8, ["--apply", "--ticket", "109", "--max-words", "5"]),
                completer=_fake_completer("Probe again and re-read the advertised models list now.")) == 1
    assert path.read_text(encoding="utf-8") == TEMPLATE
    assert "rejected" in capsys.readouterr().err


def test_a_model_failure_is_reported_rather_than_falling_back_to_the_original(tmp_path, capsys):
    path = _write(tmp_path, "servers.html", TEMPLATE)

    def _broken(prose, **kwargs):
        raise gemma.RewriteError("gemma answered 503")

    assert main(_rewrite_args(path, 8, ["--ticket", "109"]), completer=_broken) == 1
    assert path.read_text(encoding="utf-8") == TEMPLATE
    assert "503" in capsys.readouterr().err


def test_a_bare_string_is_rewritten_without_a_file(tmp_path, capsys):
    assert main(["rewrite", "--text", "The router answers 504 when queue_wait_timeout_s expires.",
                 "--context", "Docs sentence about queueing.", "--api-key", "sk-lr-test"],
                completer=_fake_completer("A request that waits too long gets 504 from the router "
                                          "(queue_wait_timeout_s).")) == 0
    out = capsys.readouterr().out
    assert "no file behind this text" in out and "queue_wait_timeout_s" in out


def test_arbitrary_text_is_rewritten_rather_than_refused_as_a_template(capsys):
    """The tool takes text from anywhere, so a rewrite that quotes a term is not "invented markup".

    Auto-detection picks the guard from the text: a markdown block keeps its fences, a string carrying
    Jinja or markup keeps the attribute rules, and prose with neither has no markup contract to break.
    """
    original = ('The router holds a request in the queue until a server has a free slot, '
                'or until 60 seconds pass.')
    rewrite = ('A request waits in the queue for a free slot, or gives up after 60 seconds. '
               'The router calls this "queue wait".')
    reply = _fake_completer(rewrite)
    assert main(["rewrite", "--text", original, "--context", "Docs sentence about queueing.",
                 "--api-key", "sk-lr-test"], completer=reply) == 0
    out = capsys.readouterr().out
    assert "plain guard" in out and "queue wait" in out
    assert reply.calls[0]["prose"].startswith("The router holds a request")


def test_the_guard_the_caller_asked_for_overrides_what_the_text_looks_like(tmp_path, capsys):
    """`--guard ui` on plain prose is the caller saying "this string goes back into a title=\"…\""."""
    original = "Excludes a server that is degraded from routing."
    candidate = _write(tmp_path, "cand.txt", 'Marks a server "degraded" and skips it when routing.')
    assert main(["rewrite", "--text", original, "--guard", "plain", "--context", "Tip.",
                 "--candidate", str(candidate)], completer=_fake_completer("x")) == 0
    assert main(["rewrite", "--text", original, "--guard", "ui", "--context", "Tip.",
                 "--candidate", str(candidate)], completer=_fake_completer("x")) == 1
    assert "markup characters" in capsys.readouterr().err


def test_text_carrying_template_markup_is_still_guarded_as_a_template(tmp_path, capsys):
    assert main(["rewrite", "--text", "The badge shows {{ s.status }} on the servers table.",
                 "--context", "Admin tooltip.", "--api-key", "sk-lr-test"],
                completer=_fake_completer('The badge shows [[P0]] on the servers page, named "status".')) == 1
    assert "markup characters" in capsys.readouterr().err


def test_out_writes_a_bare_string_rewrite(tmp_path, capsys):
    """`--out` is how a rewrite that has no file behind it still reaches a file without a shell redirect."""
    destination = tmp_path / "rewritten.txt"
    candidate = _write(tmp_path, "cand.txt", "A request that waits too long gets 504.\n")
    assert main(["rewrite", "--text", "The router answers 504 when the queue times out.",
                 "--context", "Docs sentence.", "--candidate", str(candidate),
                 "--out", str(destination)]) == 0
    assert destination.read_text(encoding="utf-8").strip() == "A request that waits too long gets 504."
    assert "written to" in capsys.readouterr().out


def test_the_text_can_come_from_stdin(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("The router answers 504 when the queue times out.\n"))
    assert main(["rewrite", "--text", "-", "--context", "Docs sentence.", "--api-key", "sk-lr-test"],
                completer=_fake_completer("A request that waits too long gets 504.")) == 0
    assert "504" in capsys.readouterr().out


RAW_TEXT = "The router holds a request in the queue until a server has a free slot, or until 60 seconds pass."


def _raw(argv: list[str], reply: str):
    return main(["rewrite", "--text", RAW_TEXT, "--context", "Release note for operators.",
                 "--api-key", "sk-lr-test", "--raw", *argv], completer=_fake_completer(reply))


def test_raw_prints_the_text_on_stdout_and_the_report_on_stderr(capsys):
    """`--raw` is text in, text out: stdout is the prose alone, so it can be piped or substituted.

    The report is moved rather than dropped. Which model answered and which guard the text was checked
    under are what make an answer worth reading at all, so they still arrive — on stderr, where a caller
    piping stdout can see them and a script can discard them.
    """
    assert _raw([], "A request waits in the queue for a free slot, or gives up after 60 seconds.") == 0
    captured = capsys.readouterr()
    assert captured.out == "A request waits in the queue for a free slot, or gives up after 60 seconds.\n"
    for fragment in ("block ", "model ", "context ", "60 seconds"):
        assert fragment in captured.err


def test_raw_still_refuses_a_rewrite_that_lost_a_number(capsys):
    """Checks are not opt-out with `--raw`: on failure stdout stays empty and the reason is on stderr."""
    assert _raw([], "A request waits in the queue for a free slot, or gives up after a few seconds.") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "numbers dropped" in captured.err


def test_raw_writes_nothing_to_the_file_the_text_came_from(tmp_path, capsys):
    document = _write(tmp_path, "queue.md", "# Queueing\n\n"
                                           "The router holds a request until a slot frees or 60 seconds "
                                           "pass.\n")
    before = document.read_text(encoding="utf-8")
    assert main(["rewrite", "--document", str(document), "--context", "Deployment doc.",
                 "--api-key", "sk-lr-test", "--raw"],
                completer=_fake_completer("# Queueing\n\nThe router holds a request until a slot frees "
                                           "or 60 seconds elapse.")) == 0
    assert document.read_text(encoding="utf-8") == before, "--raw never changes a file"
    assert "diff" not in capsys.readouterr().out


def test_raw_refuses_a_request_to_apply(tmp_path, capsys):
    """The write is gated on reading a diff, and `--raw` is the mode that hides it (#109's lesson)."""
    document = _write(tmp_path, "queue.md", "# Queueing\n\nOriginal sentence about 60 seconds.\n")
    assert main(["rewrite", "--document", str(document), "--context", "Deployment doc.", "--raw",
                 "--apply", "--api-key", "sk-lr-test"], completer=_fake_completer("Rewritten.")) == 2
    assert document.read_text(encoding="utf-8") == "# Queueing\n\nOriginal sentence about 60 seconds.\n"
    assert "--raw and --apply do not go together" in capsys.readouterr().err


def test_raw_still_writes_a_file_the_caller_named(tmp_path, capsys):
    """`--out` is a file the caller chose, not the one the text came from, so it stays available."""
    destination = tmp_path / "note.txt"
    assert _raw(["--out", str(destination)],
                "A request waits in the queue for a free slot, or gives up after 60 seconds.") == 0
    captured = capsys.readouterr()
    assert destination.read_text(encoding="utf-8").strip().endswith("after 60 seconds.")
    assert captured.out.startswith("A request waits in the queue")
    assert "written to" in captured.err


def test_a_missing_context_file_names_itself_rather_than_the_context_flag(tmp_path, capsys):
    """It used to fail as "--context is required", pointing at the one flag the caller had passed."""
    assert main(["rewrite", "--text", "Some text.", "--context", "Real context.",
                 "--context-file", str(tmp_path / "absent.md"), "--api-key", "sk-lr-test"],
                completer=_fake_completer("x")) == 2
    err = capsys.readouterr().err
    assert "no such --context-file" in err and "absent.md" in err


def test_there_is_no_built_in_endpoint_and_a_missing_one_names_the_env_vars(tmp_path, monkeypatch, capsys):
    """The copy pass must not depend on the instance this checkout builds: it is a client of an endpoint.

    No host is compiled into the public tree, so a run without --base-url and without an environment
    variable refuses before any model call and says which variables or secret files configure one.
    """
    for name in ("DOCWRITER_BASE_URL", "DOCWRITER_API_KEY", "DOCWRITER_MODEL",
                 "BUNCHA_AI_BASE_URL", "BUNCHA_AI_API_KEY", "BUNCHA_AI_DOCWRITER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DOCWRITER_API_KEY", "sk-lr-test")
    assert not hasattr(gemma, "DEFAULT_BASE_URL")
    args = build_parser().parse_args(["rewrite", "--text", "x", "--context", "c"])
    assert args.base_url is None
    assert args.model == gemma.DEFAULT_MODEL == "auto"
    with pytest.raises(SystemExit) as raised:
        main(["rewrite", "--text", "x", "--context", "c"], completer=_fake_completer("x"))
    assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "DOCWRITER_BASE_URL" in err and "BUNCHA_AI_BASE_URL" in err
    assert ".secrets" in err and "secure_content" in err

    monkeypatch.setenv("BUNCHA_AI_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("DOCWRITER_BASE_URL", "http://elsewhere:8000")
    monkeypatch.setenv("DOCWRITER_API_KEY", "sk-lr-docwriter")
    monkeypatch.setenv("DOCWRITER_MODEL", "my-gemma")
    moved = build_parser().parse_args(["rewrite", "--text", "x", "--context", "c"])
    assert moved.base_url == "http://elsewhere:8000", "DOCWRITER_* wins over BUNCHA_AI_*"
    assert moved.api_key == "sk-lr-docwriter"
    assert moved.model == "my-gemma"


def test_the_base_url_can_come_from_a_secret_file(tmp_path, monkeypatch):
    for name in ("DOCWRITER_BASE_URL", "BUNCHA_AI_BASE_URL", "LOCALE_AUTHOR_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    secret = tmp_path / ".secrets" / "docwriter-base-url"
    secret.parent.mkdir()
    secret.write_text("https://router.example\n", encoding="utf-8")
    assert gemma.configured_base_url() == "https://router.example"
    monkeypatch.setenv("DOCWRITER_BASE_URL", "https://env.example")
    assert gemma.configured_base_url() == "https://env.example", "an exported value overrides the file"


def test_the_key_can_come_from_a_file_named_by_the_environment(tmp_path, monkeypatch):
    """The tool's own key for the maintainer's router sits in `secure_content/`, named once in the env.

    A real key on a command line is visible to every user on the machine through `pgrep -fa` and stays in
    shell history; a file the environment points at is neither.
    """
    for name in ("DOCWRITER_API_KEY", "BUNCHA_AI_API_KEY", "DOCWRITER_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    key_file = tmp_path / "router-docwriter-key"
    key_file.write_text("sk-lr-from-the-file\n", encoding="utf-8")
    monkeypatch.setenv("DOCWRITER_KEY_FILE", str(key_file))
    reply = _fake_completer("A request that waits too long gets 504.")
    assert main(["rewrite", "--text", "The router answers 504 when the queue times out.",
                 "--context", "Docs sentence."], completer=reply) == 0
    assert reply.calls[0]["api_key"] == "sk-lr-from-the-file"


def test_an_unknown_node_line_is_not_guessed_at(tmp_path, capsys):
    path = _write(tmp_path, "servers.html", TEMPLATE)
    assert main(_rewrite_args(path, 999), completer=_fake_completer("whatever")) == 2
    assert "no rewriteable string" in capsys.readouterr().err


def test_context_is_required_because_it_is_what_stops_invention(tmp_path, capsys):
    assert main(["rewrite", "--text", "Some text about #143.", "--context", "   ",
                 "--api-key", "sk-lr-test"], completer=_fake_completer("x")) == 2
    assert "--context is required" in capsys.readouterr().err


def test_list_is_script_ready(tmp_path, capsys):
    _write(tmp_path, "servers.html", TEMPLATE)
    assert main(["list", "--path", str(tmp_path), "--kind", "title,hint", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows and all(r["kind"] in ("title", "hint") for r in rows)
    assert all(r["words"] >= 4 for r in rows)
    assert {"kind", "path", "line", "words", "spans", "text"} <= set(rows[0])


def test_list_rejects_an_unknown_kind(tmp_path, capsys):
    assert main(["list", "--path", str(tmp_path), "--kind", "tooltip"]) == 2
    assert "unknown --kind" in capsys.readouterr().err


# --- scan: every string, with its review state and its test quotes (#458) ---------------------

CATALOG_SAMPLE = """\
SETTING_LABELS: dict[str, str] = {
    "log_level": "Log level",
    "queue_depth": "Global queue depth",
}
ROUTING_HELP: dict[str, str] = {
    "queue_depth": "How many requests the router holds in its queue at once, past which it refuses.",
    "log_level": "Python logging level, applied to log lines written after the change.",
}
# `**ROUTING_HELP` is how the real catalog composes its help dicts, so the same text is reachable from
# two constants. Reporting it twice would make every count wrong.
SETTING_MEANINGS: dict[str, str] = {**ROUTING_HELP, "extra": "One more explanation, written here."}
"""


def test_scan_reports_the_settings_catalog_that_list_cannot_see(tmp_path, capsys):
    """The tooltips, labels and card descriptions live in a `.py` file — 278 of them, measured (#458)."""
    module = _write(tmp_path, "settings_catalog.py", CATALOG_SAMPLE)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    texts = {row["text"] for row in rows}
    assert "Log level" in texts and "Python logging level, applied to log lines written after the change." in texts
    by_text = {row["text"]: row for row in rows}
    assert by_text["Log level"]["kind"] == "label" and by_text["Log level"]["key"] == "log_level"
    assert by_text["One more explanation, written here."]["kind"] == "help"
    assert len([row for row in rows if row["text"].startswith("How many requests")]) == 1, \
        "a string unpacked into another constant is reported once, from where it is written"


def test_a_marker_comment_beside_a_string_reports_it_reviewed(tmp_path, capsys):
    """`ok` and `keep` both mean a reader has been here (#457) — which is the point of the marker."""
    from scripts.docwriter.state import fingerprint

    ok_text, keep_text = "Global queue depth", "Log level"
    body = (
        'SETTING_LABELS: dict[str, str] = {\n'
        f'    # copy ok {fingerprint(ok_text)} #456\n'
        f'    "queue_depth": "{ok_text}",\n'
        f'    # copy keep {fingerprint(keep_text)} #457\n'
        f'    "log_level": "{keep_text}",\n'
        '}\n'
    )
    module = _write(tmp_path, "settings_catalog.py", body)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    rows = {row["key"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["queue_depth"]["state"] == "ok" and rows["queue_depth"]["ticket"] == 456
    assert rows["log_level"]["state"] == "keep"


def test_a_string_edited_by_hand_since_its_review_reopens(tmp_path, capsys):
    """A review claim that no longer matches the text is a finding, not a green tick (#457)."""
    from scripts.docwriter.state import fingerprint

    reviewed = "Global queue depth across all servers"
    body = (
        'SETTING_LABELS: dict[str, str] = {\n'
        f'    # copy ok {fingerprint(reviewed)} #456\n'
        '    "queue_depth": "Global queue depth, fleet wide",\n'
        '}\n'
    )
    module = _write(tmp_path, "settings_catalog.py", body)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "drift"


def test_a_marker_does_not_review_the_string_below_it(tmp_path, capsys):
    """Markers are positional, so a marker must not travel past another string's own line.

    Without this, the marker above the first entry of a dict would mark every entry reviewed: the exact
    failure that would make the whole state system quietly lie.
    """
    from scripts.docwriter.state import fingerprint

    first = "Global queue depth"
    body = (
        'SETTING_LABELS: dict[str, str] = {\n'
        f'    # copy ok {fingerprint(first)} #456\n'
        f'    "queue_depth": "{first}",\n'
        '    "queue_wait": "Queue wait timeout",\n'
        '}\n'
    )
    module = _write(tmp_path, "settings_catalog.py", body)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    rows = {row["key"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["queue_depth"]["state"] == "ok"
    assert rows["queue_wait"]["state"] == "todo"


def test_scan_flags_a_string_a_test_quotes_verbatim(tmp_path):
    """Page tests assert on exact phrases, so a nicer sentence can apply cleanly and break the suite."""
    module = _write(tmp_path, "settings_catalog.py", CATALOG_SAMPLE)
    _write(tmp_path / "tests", "test_settings_page_labels.py",
           'def test_the_page_shows_the_label():\n'
           '    assert "Global queue depth" in page\n')
    quotes = quote_index(tmp_path)
    rows = rows_for(module, tmp_path, kinds=("label",), quotes=quotes)
    flagged = {row.text: row.quoted_by for row in rows if row.quoted_by}
    assert flagged["Global queue depth"] == ("tests/test_settings_page_labels.py",)
    assert flagged.get("Log level", ()) == (), "a label no test names is not flagged"


def test_an_assertion_message_is_not_mistaken_for_a_quote_of_the_ui(tmp_path):
    """The flag has to stay worth trusting: tests are full of text that merely resembles a label."""
    module = _write(tmp_path, "settings_catalog.py", 'SETTING_LABELS: dict[str, str] = {"log_level": '
                                                     '"Log level"}\n')
    _write(tmp_path / "tests", "test_noise.py",
           'def test_the_message():\n'
           '    raise ValueError("no such file: log level, please check the path")\n')
    rows = rows_for(module, tmp_path, kinds=("label",), quotes=quote_index(tmp_path))
    assert rows[0].quoted_by == ()


def test_every_documented_setting_text_is_visible_to_scan(tmp_path):
    """The runtime catalog is the source of truth; `scan` must see every one of its strings.

    Checked against the imported module rather than against the scanner's own rules, so this fails if a
    constant is added, a dict is composed differently, or an extraction rule starts skipping a shape it
    used to report.
    """
    from buncha_ai import settings_catalog

    module = REPO_ROOT / "packages/router/src/buncha_ai/settings_catalog.py"
    seen = {row.text for row in rows_for(module, REPO_ROOT, kinds=CATALOG_KINDS, quotes=[])}
    missing = [
        text for constant in (settings_catalog.SETTING_LABELS, settings_catalog.SETTING_MEANINGS)
        for text in constant.values() if text.strip() not in seen
    ]
    assert missing == [], f"{len(missing)} catalog strings are invisible to scan, e.g. {missing[:2]}"


def test_a_string_that_is_only_a_placeholder_is_markup_not_a_rewrite_candidate(tmp_path, capsys):
    """`markup` is not a verdict about the English: there is nothing left to read once spans are lifted."""
    body = 'CARD_TITLES: dict[str, str] = {"thing": "{{ THING_TITLE }}"}\n'
    module = _write(tmp_path, "settings_catalog.py", body)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "markup"


def test_scan_needs_no_key_and_makes_no_model_call(tmp_path, capsys):
    """Reading the corpus has to work where there is no credential and no endpoint — including in CI."""

    def _forbidden(*args, **kwargs):
        raise AssertionError("scan must not call a model")

    module = _write(tmp_path, "settings_catalog.py", CATALOG_SAMPLE)
    assert main(["scan", "--path", str(module), "--state", "todo"], completer=_forbidden) == 0
    out = capsys.readouterr().out
    assert "Global queue depth" in out and "strings ·" in out


def test_scan_reports_a_template_marker_in_the_template_comment_syntax(tmp_path, capsys):
    """The marker lives in the comment syntax the file already uses: `{# … #}` in a template."""
    from scripts.docwriter.state import fingerprint

    tip = "Re-probe the engine now: re-detect its engine family and re-read context and capabilities for every advertised model."
    template = (
        '<h1>Servers</h1>\n'
        f'{{# copy ok {fingerprint(tip)} #458 #}}\n'
        f'<button title="{tip}">Refresh</button>\n'
    )
    path = _write(tmp_path, "servers.html", template)
    assert main(["scan", "--path", str(path), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["state"] for row in rows] == ["ok"] and rows[0]["ticket"] == 458


# --- the claim written beside the string it reviewed (#457, #458) ------------------------------

TOOLTIPS = """\
SETTING_LABELS: dict[str, str] = {
    "queue_depth": "Global queue depth",
    "log_level": "Log level",
}
ROUTING_HELP: dict[str, str] = {
    "queue_depth": "How many requests the router holds in its queue at once, past which it refuses.",
}
"""

QUEUED = "How many requests the router holds in its queue at once. Past that many, a new request is refused."


def _forbidden(*args, **kwargs):
    raise AssertionError("this command must not call a model")


def _catalog(root: Path, body: str = TOOLTIPS) -> Path:
    return _write(root, "settings_catalog.py", body)


def _catalog_values(path: Path) -> dict[str, dict[str, str]]:
    """The constants of a catalog module, read back through Python's own parser.

    A rewritten value may be spread over several adjacent literals, so the only fair way to ask "is that
    the sentence that was reviewed?" is to let Python say what the module holds.
    """
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"), filename="settings_catalog.py")
    return {node.target.id: ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, (ast.Assign, ast.AnnAssign))}


def _catalog_args(path: Path, extra: list[str]) -> list[str]:
    return ["rewrite", "--path", str(path), "--context", "Settings tooltip for an operator.",
            *(["--api-key", "sk-lr-test"] if "--candidate" not in extra else []), *extra]


def test_apply_writes_the_review_claim_above_the_string_it_changed(tmp_path, capsys):
    """A write is now a claim: `copy ok <fp> #<ticket>`, beside the string, and `scan` reads it back."""
    from scripts.docwriter.state import fingerprint

    module = _catalog(tmp_path)
    candidate = _write(tmp_path, "cand.txt", QUEUED)
    assert main(_catalog_args(module, ["--line", "6", "--kind", "help", "--candidate", str(candidate),
                                       "--apply", "--ticket", "458"]), completer=_forbidden) == 0
    lines = module.read_text(encoding="utf-8").splitlines()
    assert lines[5] == f"    # copy ok {fingerprint(QUEUED)} #458", "the claim sits directly above"
    assert _catalog_values(module)["ROUTING_HELP"]["queue_depth"] == QUEUED
    assert _catalog_values(module)["SETTING_LABELS"] == {"queue_depth": "Global queue depth",
                                                         "log_level": "Log level"}, \
        "no other entry moved or changed"

    capsys.readouterr()  # the apply report is not part of the scan's JSON
    assert main(["scan", "--path", str(module), "--json"]) == 0
    reviewed = [row for row in json.loads(capsys.readouterr().out) if row["kind"] == "help"]
    assert reviewed[0]["state"] == "ok" and reviewed[0]["ticket"] == 458


def test_a_long_catalog_value_is_written_as_python_that_reads_back_as_the_same_string(tmp_path):
    """The catalog is a module, so a rewrite has to survive being parsed again (#458)."""
    module = _catalog(tmp_path, 'ROUTING_HELP: dict[str, str] = {\n'
                                '    "queue_depth": "Placeholder tooltip text."\n}\n')
    longer = " ".join(["Requests that may wait on one server: this many times the server's own slot"
                       " count."] * 4)
    candidate = _write(tmp_path, "cand.txt", longer)
    assert main(_catalog_args(module, ["--line", "2", "--kind", "help", "--candidate", str(candidate),
                                       "--apply", "--ticket", "458"]), completer=_forbidden) == 0
    written = module.read_text(encoding="utf-8")
    assert _catalog_values(module)["ROUTING_HELP"]["queue_depth"] == " ".join(longer.split()), \
        "the wrapped adjacent literals concatenate back to exactly the reviewed sentence"
    lines = written.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith('    "queue_depth":'))
    entry = lines[start:-1]
    assert len(entry) > 1, "a value too long for one line is wrapped as the file already wraps one"
    assert max(len(line) for line in entry) <= 120, "wrapping stays inside the width the repo lints at"
    assert all(line.startswith('    "') for line in entry), "the continuation lines carry the entry's indent"


def test_a_string_the_marker_says_is_reviewed_is_not_offered_to_the_model_again(tmp_path, capsys):
    """The refusal that makes `scan`'s state mean something: reviewed prose is not rewritten again."""
    from scripts.docwriter.state import fingerprint

    body = ('ROUTING_HELP: dict[str, str] = {\n'
            f'    # copy ok {fingerprint(QUEUED)} #456\n'
            f'    "queue_depth": "{QUEUED}",\n}}\n')
    module = _catalog(tmp_path, body)
    assert main(_catalog_args(module, ["--line", "3", "--kind", "help", "--ticket", "458"]),
                completer=_forbidden) == 2
    err = capsys.readouterr().err
    assert "already reviewed: ok" in err and "#456" in err and "--force" in err
    assert module.read_text(encoding="utf-8") == body, "a refusal touches nothing"


def test_force_reopens_a_reviewed_string_and_updates_the_claim_instead_of_stacking_another(tmp_path):
    """`--force` is the way to take a reviewed string up again, and one string carries one claim."""
    from scripts.docwriter.state import fingerprint

    body = ('ROUTING_HELP: dict[str, str] = {\n'
            f'    # copy ok {fingerprint(QUEUED)} #456\n'
            f'    "queue_depth": "{QUEUED}",\n}}\n')
    module = _catalog(tmp_path, body)
    candidate = _write(tmp_path, "cand.txt",
                       "How many requests the router holds in its queue at once, across all servers.")
    assert main(_catalog_args(module, ["--line", "3", "--kind", "help", "--candidate", str(candidate),
                                       "--apply", "--ticket", "462", "--force"]), completer=_forbidden) == 0
    written = module.read_text(encoding="utf-8")
    short = "How many requests the router holds in its queue at once, across all servers."
    claims = [line for line in written.splitlines() if "copy ok" in line]
    assert claims == [f"    # copy ok {fingerprint(short)} #462"], \
        "the claim was replaced in place, not piled on top of the old one"


def test_a_string_edited_by_hand_since_its_review_is_rewritten_and_its_stale_claim_replaced(tmp_path,
                                                                                           capsys):
    """`drift` is not a refusal: the text moved, so the review is open again and the claim follows."""
    from scripts.docwriter.state import fingerprint

    body = ('ROUTING_HELP: dict[str, str] = {\n'
            f'    # copy ok {fingerprint(QUEUED)} #456\n'
            '    "queue_depth": "Queue depth, fleet wide, across every server at once."\n}\n')
    module = _catalog(tmp_path, body)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "drift"

    candidate = _write(tmp_path, "cand.txt", QUEUED)
    assert main(_catalog_args(module, ["--line", "3", "--kind", "help", "--candidate", str(candidate),
                                       "--apply", "--ticket", "462"]), completer=_forbidden) == 0
    lines = module.read_text(encoding="utf-8").splitlines()
    assert lines[1] == f"    # copy ok {fingerprint(QUEUED)} #462"
    assert sum(1 for line in lines if "copy ok" in line) == 1


def test_a_claim_sharing_its_line_with_a_real_comment_keeps_that_comment(tmp_path):
    """`# #333: the model-thrash axis` explains why an entry exists; a rewrite must not eat it."""
    from scripts.docwriter.state import fingerprint

    body = ('ROUTING_HELP: dict[str, str] = {\n'
            f'    # #333: the model-thrash axis — copy ok {fingerprint(QUEUED)} #456\n'
            f'    "queue_depth": "{QUEUED}",\n}}\n')
    module = _catalog(tmp_path, body)
    candidate = _write(tmp_path, "cand.txt",
                       "How many requests the router holds in its queue at once, per server.")
    assert main(_catalog_args(module, ["--line", "3", "--kind", "help", "--candidate", str(candidate),
                                       "--apply", "--ticket", "462", "--force"]), completer=_forbidden) == 0
    line = next(entry for entry in module.read_text(encoding="utf-8").splitlines() if "copy ok" in entry)
    assert line.startswith("    # #333: the model-thrash axis — copy ok ") and line.endswith("#462")


def test_keep_records_a_string_as_read_without_changing_a_single_character(tmp_path, capsys):
    """`--keep` is the verdict that would otherwise leave no trace: read, checked, left alone."""
    from scripts.docwriter.state import fingerprint

    module = _catalog(tmp_path)
    assert main(["rewrite", "--path", str(module), "--key", "log_level", "--kind", "label", "--keep",
                 "--apply", "--ticket", "458"], completer=_forbidden) == 0
    lines = module.read_text(encoding="utf-8").splitlines()
    assert lines[3] == '    "log_level": "Log level",', "the text is byte-for-byte the same"
    assert lines[2] == f"    # copy keep {fingerprint('Log level')} #458"
    assert "applied to" in capsys.readouterr().out
    assert main(["scan", "--path", str(module), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[1]["state"] == "keep", "keep is a state scan counts"


def test_keep_without_apply_previews_the_claim_and_writes_nothing(tmp_path, capsys):
    module = _catalog(tmp_path)
    assert main(["rewrite", "--path", str(module), "--key", "log_level", "--kind", "label", "--keep",
                 "--ticket", "458"], completer=_forbidden) == 0
    assert module.read_text(encoding="utf-8") == TOOLTIPS, "reading the preview is not a write"
    out = capsys.readouterr().out
    assert "copy keep" in out and "not written" in out


def test_a_key_names_the_string_after_a_marker_has_moved_every_line_below_it(tmp_path):
    """Line numbers are what `scan` prints and what a marker moves; a settings key is the stable name."""
    module = _catalog(tmp_path)
    assert main(_catalog_args(module, ["--key", "queue_depth", "--kind", "label", "--keep", "--apply",
                                       "--ticket", "458"]), completer=_forbidden) == 0
    candidate = _write(tmp_path, "cand.txt", QUEUED)
    assert main(_catalog_args(module, ["--key", "queue_depth", "--kind", "help", "--candidate",
                                       str(candidate), "--apply", "--ticket", "458"]),
                completer=_forbidden) == 0
    written = module.read_text(encoding="utf-8")
    values = _catalog_values(module)
    assert values["ROUTING_HELP"]["queue_depth"] == QUEUED, "the tooltip, not the label, was rewritten"
    assert values["SETTING_LABELS"]["queue_depth"] == "Global queue depth", "the label kept its wording"
    assert written.count("copy keep") == 1 and written.count("copy ok") == 1


def test_a_key_that_names_both_a_label_and_a_tooltip_is_not_guessed_at(tmp_path, capsys):
    """`queue_depth` is a field's name on one line and its tooltip on another: asking which is cheap."""
    module = _catalog(tmp_path)
    candidate = _write(tmp_path, "cand.txt", QUEUED)
    assert main(_catalog_args(module, ["--key", "queue_depth", "--candidate", str(candidate),
                                       "--apply", "--ticket", "458"]), completer=_forbidden) == 2
    err = capsys.readouterr().err
    assert "names 2 strings" in err and "label" in err and "help" in err


def test_a_string_the_tool_cannot_locate_in_the_source_is_refused_rather_than_spliced():
    """A catalog entry whose literal span could not be proved is never guessed at (#458)."""
    from scripts.docwriter.catalog import CatalogString

    unreachable = CatalogString(kind="help", path="settings_catalog.py", line=4, text="Copy a reader sees",
                                start=-1, end=-1, constant="ROUTING_HELP", key="queue_depth")
    assert unreachable.rewritable is False
    with pytest.raises(ValueError, match="could not locate"):
        unreachable.replace('ROUTING_HELP = {"queue_depth": "Copy a reader sees"}\n', "Rewritten copy.")


GENERATED_DOC = """\
# Settings reference

Intro paragraph, long enough to be worth rewriting on its own for the review here.

<!-- generated by settings_catalog.render_reference() (#303): edit the catalogue, not these tables -->

## Runtime-editable settings

A paragraph the generator wrote, long enough that the tool would rewrite it if it were allowed to.

<!-- end of the generated reference -->

## Tuning

Tuning paragraph, long enough to be worth rewriting on its own for the review here.
"""


def test_a_generated_block_is_refused_because_another_file_generates_it(tmp_path, capsys):
    """Editing the generated half of a document is a divergence, not a fix: the generator's test fails."""
    path = _write(tmp_path, "settings.md", GENERATED_DOC)
    assert main(_document_args(path, ["--apply"])) == 2
    assert "generated by settings_catalog.render_reference()" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == GENERATED_DOC, "a refusal touches nothing"


def test_a_section_outside_the_generated_block_is_still_rewritten(tmp_path, capsys):
    """The guard is about the block, not about the whole file: the authored sections stay open."""
    path = _write(tmp_path, "settings.md", GENERATED_DOC)
    completer = _reword({"Tuning paragraph, long enough": "Tuning notes, long enough"})
    assert main(_document_args(path, ["--heading", "Tuning", "--apply"]), completer=completer) == 0
    written = path.read_text(encoding="utf-8")
    assert "Tuning notes, long enough" in written
    assert "Intro paragraph, long enough" in written, "the sections outside the selection are untouched"
    assert "generated by settings_catalog" in written, "the generated block itself survived the write"


def test_a_reviewed_corpus_reports_nothing_to_do(tmp_path, capsys):
    """The progress answer #458 was filed for: a page somebody has read reads back as finished."""
    from scripts.docwriter.state import fingerprint

    body = ('SETTING_LABELS: dict[str, str] = {\n'
            f'    # copy ok {fingerprint("Global queue depth")} #456\n'
            '    "queue_depth": "Global queue depth",\n'
            f'    # copy keep {fingerprint("Log level")} #457\n'
            '    "log_level": "Log level",\n}\n')
    module = _catalog(tmp_path, body)
    assert main(["scan", "--path", str(module), "--state", "todo"]) == 0
    assert "nothing to do" in capsys.readouterr().out


# --- the explanation filed beside the string, and the context it saves (#460) -------------------

NOTE = "Only read when the queue is full: this is the number behind a 503 queue_full."

CATALOG_WITH_GROUP = """\
ROUTING_GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("queue", "Queue", "How deep the queue is and how long a request may wait in it.",
     ("queue_depth",)),
)
BOOT_ONLY_HELP: dict[str, str] = {
    "data_dir": "Read once at boot: the router opens its database where it starts.",
}
ROUTING_HELP: dict[str, str] = {
    "queue_depth": "How many requests the router holds in its queue at once, past which it refuses.",
    "data_dir": "Where the router keeps its database and its request log.",
}
"""


def _note_args(path: Path, extra: list[str]) -> list[str]:
    return ["note", "--path", str(path), *extra]


def test_note_files_an_explanation_above_the_string_in_the_files_own_comment(tmp_path, capsys):
    """`# copy note:` in a module, `{# copy note: … #}` in a template: a comment, never page content."""
    module = _catalog(tmp_path)
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", NOTE])) == 0
    out = capsys.readouterr().out
    assert f"# copy note: {NOTE}" in out and "not written" in out
    assert module.read_text(encoding="utf-8") == TOOLTIPS, "a preview writes nothing"

    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", NOTE,
                                    "--apply"])) == 0
    lines = module.read_text(encoding="utf-8").splitlines()
    assert lines[5] == f"    # copy note: {NOTE}", "the note sits directly above the string it explains"
    assert lines[6] == '    "queue_depth": "How many requests the router holds in its queue at once, ' \
                       'past which it refuses.",', "the string itself is byte-for-byte the same"

    path = _write(tmp_path, "servers.html", TEMPLATE)
    assert main(_note_args(path, ["--line", "8", "--kind", "title", "--text", "Shown on the Servers page.",
                                  "--apply"])) == 0
    assert "{# copy note: Shown on the Servers page. #}" in path.read_text(encoding="utf-8")


def test_a_note_in_a_template_renders_as_the_same_page(tmp_path):
    """`{# … #}` is a Jinja comment, so the page a browser gets is byte-for-byte what it was.

    This is the one failure mode a copy tool must not have: a line written beside a tooltip showing up as
    text on the Settings page.
    """
    from jinja2 import Environment

    path = _write(tmp_path, "servers.html", TEMPLATE)
    variables = {"servers": [], "SLUG_HINT": "a slug"}
    rendered = Environment().from_string(TEMPLATE).render(**variables)

    assert main(_note_args(path, ["--line", "8", "--kind", "title", "--text",
                                  "Shown on the Servers page, on the row's Refresh button.",
                                  "--apply"])) == 0
    assert Environment().from_string(path.read_text(encoding="utf-8")).render(**variables) == rendered
    assert "Shown on the Servers page" not in rendered, "and the explanation never reaches the reader"


def test_note_needs_no_client_key_and_makes_no_model_call(tmp_path):
    """Reading or filing an explanation asks nothing of a model, so it works with no credential at all."""
    module = _catalog(tmp_path)
    assert main(_note_args(module, ["--key", "log_level", "--kind", "label", "--text", "A label.",
                                    "--apply"]), completer=_forbidden) == 0
    assert main(_note_args(module, ["--key", "log_level", "--kind", "label"]),
                completer=_forbidden) == 0


def test_a_note_changes_what_a_file_says_about_its_strings_and_not_the_strings(tmp_path, capsys):
    """#460's acceptance line: the entry's own text is unchanged, and nothing else moved.

    A note is a comment, so the module the copy lives in must still hold exactly the same strings. The
    check is Python's own parser rather than a text diff, because the thing that would break is the module
    reading back as something other than what it held.
    """
    module = _catalog(tmp_path, CATALOG_WITH_GROUP)
    before = _catalog_values(module)
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", NOTE,
                                    "--apply"]), completer=_forbidden) == 0
    assert _catalog_values(module) == before, "a comment was added, not a value changed"
    capsys.readouterr()
    assert main(["scan", "--path", str(module)]) == 0
    assert "nothing to do" not in capsys.readouterr().out, "and the strings are still reported"


def test_note_without_a_payload_reports_what_is_filed_and_what_the_module_states(tmp_path, capsys):
    """A pass has to be able to ask "does anything explain this string" without opening the file."""
    module = _catalog(tmp_path, CATALOG_WITH_GROUP)
    assert main(_note_args(module, ["--key", "data_dir", "--kind", "help"])) == 0
    out = capsys.readouterr().out
    assert "state   todo" in out
    assert "filed   (nothing — a rewrite here is guessing)" in out
    assert "stated  Boot environment only: no control on the Settings page changes this key" in out, \
        "the module already says this key is boot-only, and the tool knows it"


def test_a_filed_note_becomes_the_next_rewrites_context_without_anyone_typing_it(tmp_path, capsys):
    """The point of #460: the explanation an agent worked out from the code is typed once, not every run."""
    module = _catalog(tmp_path, CATALOG_WITH_GROUP)
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", NOTE,
                                    "--apply"]), completer=_forbidden) == 0
    capsys.readouterr()

    reply = "How many requests the router holds in its queue at once. Past that many, it refuses."
    completer = _fake_completer(reply)
    # No --context anywhere in these arguments.
    assert main(["rewrite", "--path", str(module), "--key", "queue_depth", "--kind", "help",
                 "--api-key", "sk-lr-test", "--ticket", "460"], completer=completer) == 0
    sent = completer.calls[0]["context"]
    assert NOTE in sent, "the note a reader filed is what the model is briefed with"
    assert "Queue card" in sent, "and the card the string renders on comes along with it"
    assert "briefed by: note filed beside it" in capsys.readouterr().out, \
        "the report says the model was briefed by the note, not by anyone typing the same sentence again"


def test_the_context_a_module_states_about_its_own_keys_is_sent_without_being_written(tmp_path):
    """Which card a setting is on, and that no control changes it, are already in the file (#460)."""
    module = _catalog(tmp_path, CATALOG_WITH_GROUP)
    completer = _fake_completer("Where the router keeps its database and its request log.")
    assert main(["rewrite", "--path", str(module), "--key", "data_dir", "--kind", "help", "--context",
                 "Settings tooltip for an operator.", "--api-key", "sk-lr-test", "--ticket", "460"],
                completer=completer) == 0
    sent = completer.calls[0]["context"]
    assert "Settings tooltip for an operator." in sent, "what the caller typed is not replaced"
    assert "Boot environment only: no control on the Settings page changes this key" in sent, \
        "the boot-only fact is inherited from BOOT_ONLY_HELP"
    assert "Queue card" not in sent, "a key in no group is not given a card it is not on"


def test_a_string_with_nothing_filed_beside_it_still_needs_context(capsys):
    """The saved guesswork is the point; refusing to guess is what keeps the rule honest."""
    assert main(["rewrite", "--text", "Some tooltip about the queue.", "--api-key", "sk-lr-test"],
                completer=_fake_completer("x")) == 2
    err = capsys.readouterr().err
    assert "--context is required" in err and "`note`" in err and "#460" in err


def test_scan_says_which_strings_have_an_explanation_and_which_are_guesswork(tmp_path, capsys):
    """`explained=written`, `explained=inherited`, or neither: the state a copy pass drives to zero."""
    module = _catalog(tmp_path, CATALOG_WITH_GROUP)
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", NOTE,
                                    "--apply"]), completer=_forbidden) == 0
    capsys.readouterr()
    assert main(["scan", "--path", str(module), "--json"]) == 0
    rows = {row["key"]: row for row in json.loads(capsys.readouterr().out) if row["key"]}
    assert rows["queue_depth"]["kind"] == "help" and rows["queue_depth"]["explained"] == "written"
    assert rows["queue_depth"]["note"] == NOTE
    assert rows["data_dir"]["explained"] == "inherited" and rows["data_dir"]["note"] == ""
    assert any("Queue card" in line for line in rows["queue_depth"]["inherited"])
    assert main(["scan", "--path", str(module)]) == 0
    assert "3 explained" in capsys.readouterr().out, "the summary counts what a pass still has to brief"


def test_an_unbriefed_string_reads_as_no_explanation_rather_than_a_blank_one(tmp_path, capsys):
    """`none` is a state, not an empty column: it is the row a pass should work down to zero of."""
    module = _catalog(tmp_path, CATALOG_WITH_GROUP)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    unexplained = [row for row in rows if row["explained"] == "none"]
    assert [row["kind"] for row in unexplained] == ["group", "label"], \
        "a group title and its blurb explain other keys; nothing explains them"

    capsys.readouterr()
    assert main(["scan", "--path", str(module), "--explained", "none", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == unexplained, \
        "`--explained none` is that list on its own: the backlog a pass drives to zero"
    capsys.readouterr()
    assert main(["scan", "--path", str(module), "--explained", "inherited", "--json"]) == 0
    assert [row["key"] for row in json.loads(capsys.readouterr().out)] == ["data_dir", "queue_depth",
                                                                          "data_dir"], \
        "and the inherited half is what the module states, listed by the key it states it for"


def test_changing_the_note_reopens_the_review_that_was_about_it(tmp_path, capsys):
    """A verdict was about the prose *and* the explanation beside it; move the explanation, reopen it."""
    from scripts.docwriter.state import unit_fingerprint

    body = ('ROUTING_HELP: dict[str, str] = {\n'
            f'    # copy note: {NOTE}\n'
            f'    # copy ok {unit_fingerprint(QUEUED, NOTE)} #456\n'
            f'    "queue_depth": "{QUEUED}",\n}}\n')
    module = _catalog(tmp_path, body)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "ok", "the claim matches text plus note"

    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text",
                                    "Actually this one is read on every page load.", "--apply"])) == 0
    out = capsys.readouterr().out
    assert "state   ok → drift" in out
    assert "the ok claim in #456 is now about a different explanation" in out
    assert module.read_text(encoding="utf-8").count("copy note") == 1, \
        "the old explanation is replaced in place, not left stacked under the new one"

    assert main(["scan", "--path", str(module), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "drift", "and `scan` agrees"


def test_a_note_written_beside_a_reviewed_string_reopens_it_rather_than_joining_the_claim(tmp_path,
                                                                                           capsys):
    """Adding an explanation to text somebody already ticked is a change of claim, not paperwork."""
    from scripts.docwriter.state import fingerprint

    body = ('ROUTING_HELP: dict[str, str] = {\n'
            f'    # copy ok {fingerprint(QUEUED)} #456\n'
            f'    "queue_depth": "{QUEUED}",\n}}\n')
    module = _catalog(tmp_path, body)
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", NOTE,
                                    "--apply"]), completer=_forbidden) == 0
    written = module.read_text(encoding="utf-8").splitlines()
    assert written[1] == f"    # copy note: {NOTE}" and written[2] == f"    # copy ok {fingerprint(QUEUED)} #456", \
        "the note goes above the claim, so the file reads explanation, verdict, string"
    capsys.readouterr()
    assert main(["scan", "--path", str(module), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "drift", \
        "the ok was about this sentence with no explanation, and now there is one"


def test_a_note_is_removed_without_touching_the_string_or_the_claim_beside_it(tmp_path):
    """The note is maintained, which includes being taken back out again."""
    from scripts.docwriter.state import fingerprint

    body = ('ROUTING_HELP: dict[str, str] = {\n'
            f'    # copy note: {NOTE}\n'
            f'    # copy keep {fingerprint(QUEUED)} #456\n'
            f'    "queue_depth": "{QUEUED}",\n}}\n')
    module = _catalog(tmp_path, body)
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--remove",
                                    "--apply"]), completer=_forbidden) == 0
    assert module.read_text(encoding="utf-8") == ('ROUTING_HELP: dict[str, str] = {\n'
                                                  f'    # copy keep {fingerprint(QUEUED)} #456\n'
                                                  f'    "queue_depth": "{QUEUED}",\n}}\n')


def test_a_note_that_would_end_its_own_comment_is_refused(tmp_path, capsys):
    """A note truncated mid-sentence by a brace is worse than no note, and silently so."""
    path = _write(tmp_path, "servers.html", TEMPLATE)
    assert main(_note_args(path, ["--line", "8", "--kind", "title",
                                  "--text", "A tooltip holding #} inside it."])) == 2
    err = capsys.readouterr().err
    assert "cannot contain '#}'" in err and "lost" in err


def test_a_string_written_as_a_triple_quoted_literal_is_refused_before_the_file_breaks(tmp_path, capsys):
    """A comment above a `\"\"\"` value lands *inside* the string, and the module stops parsing.

    Every value in the real catalog is written as quoted literals, so this is the guard against the shape
    appearing later rather than a limitation someone finds by corrupting a module.
    """
    module = _catalog(tmp_path, 'ROUTING_HELP: dict[str, str] = {\n'
                                '    "queue_depth": """How many requests the router holds.\n'
                                'Past that many, it refuses.""",\n}\n')
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", NOTE,
                                    "--apply"]), completer=_forbidden) == 2
    err = capsys.readouterr().err
    assert "multi-line string literal" in err and "Edit it by hand" in err
    assert _catalog_values(module)["ROUTING_HELP"]["queue_depth"].startswith("How many"), \
        "and the refusal left the module exactly as it found it"


def test_a_note_stays_with_the_string_it_was_filed_on(tmp_path, capsys):
    """Positional again: a note above one entry must not explain its neighbour.

    The failure mode is the same as the marker's, and just as quiet — a dict where the first tooltip has
    an explanation and every entry below it appears explained too.
    """
    body = ('ROUTING_HELP: dict[str, str] = {\n'
            f'    # copy note: {NOTE}\n'
            f'    "queue_depth": "{QUEUED}",\n'
            '    "queue_wait": "How long a request may wait in a queue before it is refused.",\n}\n')
    module = _catalog(tmp_path, body)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    rows = {row["key"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["queue_depth"]["note"] == NOTE
    assert rows["queue_wait"]["note"] == "", "the neighbour below is not explained by it"


def test_a_note_only_explains_the_string_it_is_adjacent_to(tmp_path, capsys):
    """Adjacency is the whole rule, and it is what `note` itself writes.

    A module comment explaining a constant is not #460's note, and a note explaining a constant is not an
    explanation of the first entry inside it. Without adjacency the two are indistinguishable, and every
    entry below a note would inherit it — the same quiet failure #457's marker rule refuses.
    """
    body = ('# Set by the deployment, not by the page.\n'
            f'# copy note: {NOTE}\n'
            'ROUTING_HELP: dict[str, str] = {\n'
            f'    "queue_depth": "{QUEUED}",\n'
            f'    # copy note: {NOTE}\n'
            '    "queue_wait": "How long a request may wait in a queue before it is refused.",\n}\n')
    module = _catalog(tmp_path, body)
    assert main(["scan", "--path", str(module), "--json"]) == 0
    rows = {row["key"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["queue_depth"]["note"] == "", "the line of code between them is the edge"
    assert rows["queue_wait"]["note"] == NOTE, "the note written directly above does attach"


def test_rewriting_a_string_with_a_note_claims_the_pair_not_the_sentence_alone(tmp_path, capsys):
    """The fingerprint has to cover what a reader actually read, or every note makes a lie of `ok`."""
    from scripts.docwriter.state import unit_fingerprint

    module = _catalog(tmp_path, CATALOG_WITH_GROUP)
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", NOTE,
                                    "--apply"]), completer=_forbidden) == 0
    capsys.readouterr()
    reply = "How many requests the router holds in its queue at once. Past that many, it refuses."
    assert main(["rewrite", "--path", str(module), "--key", "queue_depth", "--kind", "help",
                 "--api-key", "sk-lr-test", "--ticket", "460", "--apply"],
                completer=_fake_completer(reply)) == 0
    written = module.read_text(encoding="utf-8")
    assert f"    # copy ok {unit_fingerprint(reply, NOTE)} #460" in written
    capsys.readouterr()
    assert main(["scan", "--path", str(module), "--json"]) == 0
    rows = {row["key"]: row for row in json.loads(capsys.readouterr().out) if row["kind"] == "help"}
    assert rows["queue_depth"]["state"] == "ok", "the claim still matches text plus note"
    assert main(["rewrite", "--path", str(module), "--key", "queue_depth", "--kind", "help",
                 "--context", "Settings tooltip.", "--api-key", "sk-lr-test", "--ticket", "460"],
                completer=_forbidden) == 2
    assert "already reviewed: ok" in capsys.readouterr().err, "and it is still refused as reviewed"


def test_rewriting_note_lines_are_kept_one_per_line_and_read_back_as_one_explanation(tmp_path):
    """A long explanation wraps as several comment lines, and still hashes as one claim."""
    from scripts.docwriter.state import note_above, unit_fingerprint

    module = _catalog(tmp_path)
    long_note = f"{NOTE} It is the number a 503 names, and it is not the per-server limit."
    assert main(_note_args(module, ["--key", "queue_depth", "--kind", "help", "--text", long_note,
                                    "--apply"]), completer=_forbidden) == 0
    lines = module.read_text(encoding="utf-8").splitlines()
    index = next(i for i, line in enumerate(lines) if "queue_depth" in line and i > 4)
    assert note_above(lines, index + 1) == long_note
    assert unit_fingerprint(QUEUED, long_note) != unit_fingerprint(QUEUED, NOTE)


# --- the model call ----------------------------------------------------------------------------

def test_the_prompt_carries_the_context_the_limit_and_the_last_rejection():
    prompt = gemma.build_user_prompt("Some [[P0]] prose.", "Settings label for admins.", 30,
                                     "It added a claim about retries.")
    assert "Settings label for admins." in prompt
    assert "at most 30 words" in prompt
    assert "retries" in prompt
    assert "[[P0]]" in prompt
    assert "ticket numbers like #140" in gemma.SYSTEM_PROMPT


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self) -> dict:
        return self._payload


class _Client:
    def __init__(self, response: _Response, models: _Response | None = None) -> None:
        self.response = response
        self.models = models
        self.request: dict = {}
        self.gets: list[str] = []
        self.closed = False

    def post(self, url, headers=None, json=None):
        self.request = {"url": url, "headers": headers, "json": json}
        return self.response

    def get(self, url, headers=None):
        self.gets.append(url)
        if self.models is None:
            raise AssertionError("this call was not expected to ask for the model list")
        return self.models

    def close(self) -> None:
        self.closed = True


def test_the_call_is_one_completion_request_through_the_proxy():
    client = _Client(_Response(200, {"choices": [{"message": {"content": "  The new text.  "}}]}))
    text = gemma.complete("Old [[P0]] text", base_url="http://router", api_key="sk-lr-x",
                          model="box-d-omlx/gemma-4-26B-A4B-it-MLX-8bit", context="A hint.",
                          client=client)
    assert text == "The new text."
    assert client.request["url"] == "/v1/chat/completions"
    assert client.request["headers"]["Authorization"] == "Bearer sk-lr-x"
    assert client.request["json"]["model"] == "box-d-omlx/gemma-4-26B-A4B-it-MLX-8bit"
    assert client.closed is False, "an injected client is the caller's; the tool closes only its own"


def test_an_endpoint_copied_with_a_v1_suffix_is_not_asked_twice():
    """`https://host` and `https://host/v1` name the same endpoint; a caller copies it either way.

    The path belongs to the tool, so the version prefix is stripped from what the caller wrote rather than
    appended to it: `https://host/v1` was asked for `/v1/v1/chat/completions`, which is a 404 that reads
    like a missing model.
    """
    for written in ("https://router.example", "https://router.example/", "https://router.example/v1",
                    "https://router.example/v1/"):
        with httpx.Client(base_url=gemma.api_origin(written)) as client:
            request = client.build_request("POST", gemma.CHAT_PATH)
            assert request.url.path == "/v1/chat/completions"
            assert request.url.host == "router.example"
    assert gemma.api_origin("http://127.0.0.1:8000") == "http://127.0.0.1:8000"


def test_auto_takes_the_first_model_the_endpoint_advertises_as_a_gemma():
    """The default used to name one model on one server, so no other endpoint could be used at all."""
    client = _Client(
        _Response(200, {"choices": [{"message": {"content": "The new text."}}]}),
        models=_Response(200, {"data": [{"id": "some-embedding"}, {"id": "gpu1/gemma-4-26B-A4B-it"}]}),
    )
    text = gemma.complete("Old text", base_url="https://router.example/v1", api_key="sk-lr-x",
                          model="auto", context="A hint.", client=client)
    assert text == "The new text."
    assert client.gets == [gemma.MODELS_PATH]
    assert client.request["json"]["model"] == "gpu1/gemma-4-26B-A4B-it"


def test_auto_prefers_the_maintainer_models_by_name_whatever_server_hosts_them():
    """The maintainer named two models for the copy pass; the prefix is fleet state, not the choice.

    The router serves ids as `<server>/<model>`, so the preference matches the name: today
    `box-d/gemma-4-26B-A4B-it-MLX-8bit`, tomorrow the same weights on another host.
    """
    models = [{"id": "box-d/gemma-4-12B-it-MLX-8bit"}, {"id": "box-e/google/gemma-4-e4b"},
              {"id": "gpu2/gemma-4-31B-it-MLX-8bit"}, {"id": "box-d/gemma-4-26B-A4B-it-MLX-8bit"}]
    client = _Client(_Response(200, {"choices": [{"message": {"content": "x"}}]}),
                     models=_Response(200, {"data": models}))
    gemma.complete("x", base_url="https://router.example", api_key="k", model="auto", context="c",
                   client=client)
    assert client.request["json"]["model"] == "box-d/gemma-4-26B-A4B-it-MLX-8bit"

    # And the second preference when the first is not on offer.
    client = _Client(_Response(200, {"choices": [{"message": {"content": "x"}}]}),
                     models=_Response(200, {"data": [{"id": "box-d/gemma-4-12B-it-MLX-8bit"},
                                                      {"id": "gpu2/gemma-4-31B-it-MLX-8bit"}]}))
    gemma.complete("x", base_url="https://router.example", api_key="k", model="auto", context="c",
                   client=client)
    assert client.request["json"]["model"] == "gpu2/gemma-4-31B-it-MLX-8bit"


def test_auto_never_picks_an_embedding_model():
    """A real fleet advertises `embeddinggemma` beside the chat Gemmas, and the hint matches both.

    "First id containing gemma" chose the embedding model, whose chat completion cannot answer.
    """
    client = _Client(_Response(200, {"choices": [{"message": {"content": "x"}}]}),
                     models=_Response(200, {"data": [{"id": "box-d/embeddinggemma-2-bf16"},
                                                      {"id": "box-d/embeddinggemma-300m-bf16"},
                                                      {"id": "box-h/gemma-4-e4b-qat"}]}))
    gemma.complete("x", base_url="https://router.example", api_key="k", model="auto", context="c",
                   client=client)
    assert client.request["json"]["model"] == "box-h/gemma-4-e4b-qat"


def test_auto_says_what_the_endpoint_does_serve_when_it_has_no_gemma():
    client = _Client(_Response(200, {"choices": [{"message": {"content": "x"}}]}),
                     models=_Response(200, {"data": [{"id": "llama-3.3-70b"}, {"id": "qwen3-32b"}]}))
    with pytest.raises(gemma.RewriteError) as raised:
        gemma.complete("x", base_url="https://other.example", api_key="k", model="auto", context="c",
                       client=client)
    assert "no chat model containing" in str(raised.value)
    assert "llama-3.3-70b" in str(raised.value), "the refusal names what is actually there"


def test_auto_says_to_pass_a_model_id_when_the_model_list_is_not_available():
    """A key may be allowed to complete but not to list, and some gateways hide the list entirely."""
    client = _Client(_Response(200, {"choices": [{"message": {"content": "x"}}]}),
                     models=_Response(403, text="keys may not list models"))
    with pytest.raises(gemma.RewriteError) as raised:
        gemma.complete("x", base_url="https://other.example", api_key="k", model="auto", context="c",
                       client=client)
    assert "--model" in str(raised.value) and "403" in str(raised.value)


def test_a_named_model_is_sent_as_it_was_written_without_asking():
    client = _Client(_Response(200, {"choices": [{"message": {"content": "x"}}]}))
    gemma.complete("x", base_url="https://other.example", api_key="k", model="gpu1/gemma-4", context="c",
                   client=client)
    assert client.gets == [] and client.request["json"]["model"] == "gpu1/gemma-4"


def test_a_fenced_or_quoted_answer_is_stripped_to_the_text():
    for reply in ('```\nThe new text.\n```', '"The new text."', "```text\nThe new text.\n```"):
        client = _Client(_Response(200, {"choices": [{"message": {"content": reply}}]}))
        assert gemma.complete("x", base_url="u", api_key="k", model="m", context="c",
                              client=client) == "The new text."


def test_an_error_or_an_empty_answer_is_a_failure_not_an_empty_rewrite():
    with pytest.raises(gemma.RewriteError, match="404"):
        gemma.complete("x", base_url="u", api_key="k", model="gemma-missing", context="c",
                       client=_Client(_Response(404, text="model not found")))
    with pytest.raises(gemma.RewriteError, match="empty"):
        gemma.complete("x", base_url="u", api_key="k", model="m", context="c",
                       client=_Client(_Response(200, {"choices": [{"message": {"content": "   "}}]})))
    with pytest.raises(gemma.RewriteError, match="shape"):
        gemma.complete("x", base_url="u", api_key="k", model="m", context="c",
                       client=_Client(_Response(200, {})))


class _FailingClient:
    """A network that never answers: an httpx transport error rather than a status code."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.closed = False

    def post(self, *args, **kwargs):
        raise self.error

    def get(self, *args, **kwargs):
        raise AssertionError("a named model needs no model list")

    def close(self) -> None:
        self.closed = True


def test_a_transport_failure_is_a_model_failure_not_a_traceback():
    """The completion call had no transport guard, so the one call that does the work crashed (#462).

    Measured against a real router, not invented: a completion the endpoint was still holding came back as
    forty lines of httpx internals, where every other failure prints one line the caller can act on. Since
    #409 the router may hold a caller for 600 s — longer than this tool's own 180 s read timeout — so a
    request that was *working* looked like a crash. `list_models` already had this guard; the message names
    the timeout in force because `--timeout` is the thing the caller can change.
    """
    for error in (httpx.ReadTimeout("The read operation timed out"),
                  httpx.ConnectError("[Errno 111] Connection refused")):
        client = _FailingClient(error)
        with pytest.raises(gemma.RewriteError) as raised:
            gemma.complete("x", base_url="https://router.example", api_key="k",
                           model="box-d/gemma-4-26B-A4B-it-MLX-8bit", context="c",
                           timeout=180.0, client=client)
        message = str(raised.value)
        assert "could not get a completion" in message
        assert "180" in message and "--timeout" in message
        assert "gemma-4-26B-A4B-it-MLX-8bit" in message
        assert "router.example" in message


# --- whole blocks: one call for a section, an article, or a template chunk --------------------

ARTICLE = """# Queue behaviour

The router puts a request in the server's own queue. A full queue answers 503 `queue_full`, and a
waiter still queued after `queue_wait_timeout_s` answers 504.

```bash
curl -s localhost:8000/v1/chat/completions
```

| Code | Status | When it fires |
|---|---|---|
| `queue_full` | 503 | the queue is at its depth |
| `queue_timeout` | 504 | the waiter gave up |

## Tuning

Lower `queue_wait_timeout_s` to 30 to fail sooner, and raise `queue_max` to deepen the queue.
"""


def _reword(replacements: dict[str, str]):
    """A stand-in model: rewords the guarded prose and leaves every ``[[Pn]]`` exactly where it was."""
    calls: list[dict] = []

    def _complete(prose, **kwargs):
        calls.append({"prose": prose, **kwargs})
        text = prose
        for old, new in replacements.items():
            assert old in text, f"the block sent to the model does not contain {old!r}"
            text = text.replace(old, new)
        return text

    _complete.calls = calls  # type: ignore[attr-defined]
    return _complete


def _document_args(path: Path, extra: list[str] | None = None) -> list[str]:
    return ["rewrite", "--document", str(path), "--context", "Queue docs for an operator.",
            "--api-key", "sk-lr-test", *(extra or [])]


def test_a_whole_document_is_one_call_and_its_layout_is_held_aside(tmp_path, capsys):
    path = _write(tmp_path, "queue.md", ARTICLE)
    completer = _reword({"The router puts a request in the server's own queue.":
                         "A request waits in the queue of the server it landed on."})
    assert main(_document_args(path), completer=completer) == 0
    out = capsys.readouterr().out
    assert len(completer.calls) == 1, "the whole block is one request, not one per paragraph"
    assert completer.calls[0]["block"] is True, "a block gets the block-level brief"
    assert "Queue docs for an operator." in completer.calls[0]["context"]
    assert "protected blocks" in out and "not written" in out
    assert "```bash" in out and "| `queue_full` |" in out, "the held-aside blocks come back in the rewrite"
    assert path.read_text(encoding="utf-8") == ARTICLE


def test_a_named_section_is_rewritten_and_the_rest_of_the_file_is_untouched(tmp_path):
    path = _write(tmp_path, "queue.md", ARTICLE)
    before = path.read_text(encoding="utf-8")
    head, _, _ = before.partition("## Tuning")
    assert head.endswith("\n\n")
    completer = _reword({"Lower": "Set", "fail sooner": "give up sooner", "raise": "increase"})
    assert main(_document_args(path, ["--heading", "Tuning", "--apply", "--ticket", "109"]), completer=completer) == 0
    updated = path.read_text(encoding="utf-8")
    assert updated[:len(head)] == head, "everything above the section is byte-for-byte the same"
    assert "Set `queue_wait_timeout_s` to 30 to give up sooner, and increase `queue_max`" in updated
    assert "```bash" in updated and "| `queue_full` |" in updated, "the section's blocks survived"


def test_a_rewrite_that_drops_a_code_block_is_rejected(tmp_path, capsys):
    path = _write(tmp_path, "queue.md", ARTICLE)
    assert main(_document_args(path, ["--apply", "--ticket", "109"]), completer=_reword({"[[P0]]": ""})) == 1
    assert "protected blocks" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == ARTICLE, "a rejected layout is not written"


def test_a_rewrite_that_adds_a_heading_is_rejected(tmp_path, capsys):
    path = _write(tmp_path, "queue.md", ARTICLE)
    assert main(_document_args(path, ["--apply", "--ticket", "109"]),
                completer=_reword({"## Tuning": "## Tuning\n\n## Extra"})) == 1
    assert "heading spine" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == ARTICLE


def test_a_reworded_heading_passes_and_a_re_leveled_one_does_not(tmp_path, capsys):
    """The spine check compares levels, not heading titles (#109).

    The refusal promises that "a rewrite may reword a heading but not add, drop or re-level one". A
    renamed section title is a normal clarity edit; comparing titles as well rejected it, so a faithful
    rewrite came back as a layout fault and the block was never offered for use.
    """
    path = _write(tmp_path, "queue.md", ARTICLE)
    assert main(_document_args(path, ["--apply", "--ticket", "109"]),
                completer=_reword({"## Tuning": "## Tuning the queue"})) == 0
    updated = path.read_text(encoding="utf-8")
    assert "## Tuning the queue" in updated and "# Queue behaviour" in updated

    path = _write(tmp_path, "relevel.md", ARTICLE)
    assert main(_document_args(path, ["--apply", "--ticket", "109"]),
                completer=_reword({"## Tuning": "### Tuning"})) == 1
    assert "heading spine" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == ARTICLE, "a re-leveled heading is not written"


def test_an_unknown_heading_lists_the_ones_the_file_has(tmp_path, capsys):
    path = _write(tmp_path, "queue.md", ARTICLE)
    assert main(_document_args(path, ["--heading", "No such section"])) == 2
    err = capsys.readouterr().err
    assert "Queue behaviour" in err and "Tuning" in err


def test_a_context_document_is_sent_with_the_text(tmp_path, capsys):
    path = _write(tmp_path, "queue.md", ARTICLE)
    context = _write(tmp_path, "context.md", "The queue code is in routing/scheduler.py:436-500.")
    completer = _reword({"Lower": "Set"})
    assert main(["rewrite", "--document", str(path), "--heading", "Tuning", "--context", "Tuning help.",
                 "--context-file", str(context), "--api-key", "sk-lr-test"],
                completer=completer) == 0
    sent = completer.calls[0]["context"]
    assert "routing/scheduler.py:436-500" in sent and "Tuning help." in sent


def test_a_block_lifted_into_a_file_is_rewritten_to_a_new_file(tmp_path, capsys):
    block = _write(tmp_path, "block.md", "Lower `queue_max` only when the fleet is small.\n")
    out = tmp_path / "rewritten.md"
    assert main(["rewrite", "--text-file", str(block), "--context", "A settings hint.",
                 "--api-key", "sk-lr-test", "--out", str(out)],
                completer=_reword({"only when the fleet is small": "when the fleet is small"})
                ) == 0
    assert out.read_text(encoding="utf-8") == "Lower `queue_max` when the fleet is small.\n"
    assert block.read_text(encoding="utf-8") == "Lower `queue_max` only when the fleet is small.\n"
    assert "written to" in capsys.readouterr().out


def test_a_template_block_is_guarded_as_markup_and_keeps_every_attribute(tmp_path):
    """A chunk of markup is guarded as markup: what the model may reword is the text between the tags.

    Attribute values are held aside whole, so a block of template markup cannot have an attribute
    re-quoted, a class renamed or a tooltip rewritten by the block path — the tooltip is rewritten with
    the node path (`--kind title`), which extracts the attribute's own text.
    """
    row = ('<td><span class="muted" title="Owner-only (#206): how loaded someone else\'s engine is, '
           'and how many slots it allows, is its owner\'s operating picture.">owner-only</span></td>\n')
    block = _write(tmp_path, "row.html", row)
    out = tmp_path / "row-new.html"
    assert main(["rewrite", "--text-file", str(block), "--context", "One stats cell, shown as a word.",
                 "--api-key", "sk-lr-test", "--out", str(out)],
                completer=_reword({"owner-only": "not shown to you"})) == 0
    written = out.read_text(encoding="utf-8")
    assert written == row.replace("owner-only", "not shown to you")
    assert 'class="muted"' in written and 'title="Owner-only (#206)' in written, "held aside, come back intact"


def test_a_truncated_answer_is_refused_rather_than_half_applied():
    client = _Client(_Response(200, {"choices": [{"message": {"content": "half a document"},
                                                 "finish_reason": "length"}]}))
    with pytest.raises(gemma.RewriteError, match="ran out of room"):
        gemma.complete_block("[[P0]] text", base_url="u", api_key="k", model="m", context="c",
                             client=client, max_tokens=10)


def test_a_block_call_asks_for_room_to_answer_in_full():
    client = _Client(_Response(200, {"choices": [{"message": {"content": "text"}}]}))
    gemma.complete_block("text", base_url="u", api_key="k", model="m", context="c", client=client)
    assert client.request["json"]["max_tokens"] == gemma.DOCUMENT_MAX_TOKENS
    assert "friendlier English" in client.request["json"]["messages"][0]["content"]

def test_a_table_does_not_swallow_the_prose_after_it():
    """The combined span pattern must not run a table to the end of the file.

    A greedy "." in the table branch, compiled with re.DOTALL, reads "| ... \n" and then keeps going;
    every heading and sentence after the first table disappears, and the model rewrites a document with
    large parts missing while every check still passes.
    """
    guarded = guard_document(ARTICLE)
    assert "Lower" in guarded.prose, "the sentence after the table must reach the model"
    assert "## Tuning" in guarded.prose, "a heading after a table is still a heading"
    assert "`" not in guarded.prose, "every backtick belongs to a protected span"


def test_an_orphan_backtick_cannot_lift_paragraphs_as_a_single_span():
    """A code span may wrap once, but never over a blank line or a second line break.

    Scratch prose with an unmatched backtick pairs with the *next* span's opening backtick. Left
    unbounded, that lifts paragraphs and the heading between them as one "span": the prose silently
    stops reaching the model and every check still passes, which is the failure a guard must not have.
    """
    text = "Notes: `orphan and then\n\n---\n\n## Section\n\n- Run `buncha-ai` here.\n"
    guarded = guard_document(text)
    assert guarded.spans == ("`buncha-ai`",), "the orphan backtick is prose, not the start of a span"
    assert "## Section" in guarded.prose and "Run" in guarded.prose
    assert all("\n\n" not in span for span in guarded.spans), "no code span crosses a blank line"


def test_a_code_span_that_wraps_across_two_lines_is_lifted_whole():
    text = (
        "The router records `response_id to (server, key,\nmodel)` only — it stores no body.\n\n"
        "Next paragraph.\n"
    )
    guarded = guard_document(text)
    assert guarded.spans[0].startswith("`response_id"), "a wrapped code span is one span"
    assert guarded.prose.count("[[P") == 1, "the second paragraph is not part of it"
    assert "Next paragraph." in guarded.prose



def test_the_repo_root_is_on_sys_path_for_the_suite() -> None:
    """#256: this file imports the repo-root `scripts` package, and nothing else makes it importable.

    There is no `tests/__init__.py`, so pytest's default `prepend` import mode puts `tests/` on
    `sys.path`, and `tests/conftest.py` does not touch the path. Without `[tool.pytest.ini_options]
    pythonpath = ["."]` collection of this module aborts with `ModuleNotFoundError: No module named
    'scripts'` — and a collection failure means **zero tests run**, not a red suite. The assertion is
    cheap and lives here because that failure is invisible from inside any run that worked around it
    (`python -m pytest`, or an explicit `PYTHONPATH=.`), which is exactly how it survived #109.
    """
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    options = pyproject["tool"]["pytest"]["ini_options"]
    assert "." in options.get("pythonpath", []), (
        "pythonpath must include the repo root: `uv run pytest` and `make test` cannot import `scripts`"
    )
