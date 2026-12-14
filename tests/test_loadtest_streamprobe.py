"""`streamprobe`'s verdict rules (#434), driven without a router.

The probe exists so that an engine family's `stream_to_upstream_default` arrives behind a measurement
(ruling 23215) rather than as enthusiasm, so the rules worth pinning are the ones that decide
`earns-on` / `keep-off` / `inconclusive`: which agreement counts, which disagreement refuses, and what a
run that cannot read the router's log is allowed to claim. The legs here are hand-built, because it is the
comparison between them that the verdict reads — the real exchange is pinned in
`tests/test_stream_upstream_proxy.py` and the chunk rules in `tests/test_stream_reassembly.py`. No socket.
"""
from __future__ import annotations

import json
from pathlib import Path

from scripts.loadtest.run import _build_parser
from scripts.loadtest.streamprobe import (
    EXIT_CODES,
    REASSEMBLY_REFUSAL,
    Leg,
    Sample,
    _pick_model,
    _select_server,
    _sse_text,
    build_verdict,
    evidence_sentence,
    read_log_events,
)

USAGE = (17, 5)
REPLIES = 3
LOG_OK = {"stream_answer_reassembled": REPLIES, "stream_reassembled_without_usage": 0,
          "stream_reassembly_failed": 0}


def _leg(name: str, *samples: Sample) -> Leg:
    return Leg(name, list(samples))


def _ok(text: str = "an answer", usage: tuple[int, int] = USAGE, latency: int = 100) -> Sample:
    return Sample(True, 200, latency, text=text, prompt_tokens=usage[0], completion_tokens=usage[1])


def _refused(code: str = REASSEMBLY_REFUSAL, status: int = 502) -> Sample:
    return Sample(False, status, 50, error_code=code)


def _steady(text: str = "an answer", usage: tuple[int, int] = USAGE) -> Leg:
    """A leg whose replies agree with each other — the shape every rule below starts from."""
    return _leg("leg", *[_ok(text=text, usage=usage) for _ in range(REPLIES)])


def _verdict(a: Leg, b: Leg, c: Leg | None = None, *, family: str | None = "llama.cpp",
             log: dict[str, int] | None = LOG_OK) -> tuple[str, list[str], list[str]]:
    return build_verdict(a, b, c or _leg("C", *[_ok() for _ in range(REPLIES)]),
                         reps=REPLIES, family=family, log_counts=log)


# --------------------------------------------------------------------------- what earns the lever
def test_a_run_where_every_leg_agrees_earns_the_lever():
    got, reasons, _ = _verdict(_steady(), _steady())
    assert got == "earns-on", reasons
    assert reasons == []


def test_each_verdict_has_its_own_exit_code():
    assert EXIT_CODES == {"earns-on": 0, "keep-off": 1, "inconclusive": 2}


def test_the_evidence_sentence_names_machine_version_build_date_and_counts():
    """#329's shape: a sentence that cannot be reused for a second machine is the point of naming them."""
    line = evidence_sentence(family="llama.cpp", server="gpu1", engine_version="b9123",
                             router_build="dev-abc1234", reps=REPLIES, usage=USAGE, model="gpu1/tiny")
    for needle in ("llama.cpp", "gpu1", "b9123", "dev-abc1234", "3/3", "gpu1/tiny",
                   "prompt_tokens=17", "completion_tokens=5", REASSEMBLY_REFUSAL):
        assert needle in line, line


# --------------------------------------------------------------------------- what refuses it
def test_a_stream_that_was_refused_to_reassemble_keeps_the_family_off():
    got, reasons, _ = _verdict(_steady(), _leg("B", _ok(), _ok(), _refused()))
    assert got == "keep-off"
    assert any(REASSEMBLY_REFUSAL in r for r in reasons), reasons


def test_usage_that_does_not_survive_reassembly_keeps_the_family_off():
    """Ruling 23210's gate is the counts and not only the body: identical text at different counts is a
    ledger that prices an answer at something the engine did not report."""
    got, reasons, _ = _verdict(_steady(), _steady(usage=(17, 0)))
    assert got == "keep-off"
    assert any("do not survive reassembly" in r for r in reasons), reasons


def test_a_stream_that_reported_no_usage_at_all_names_both_causes():
    """Measured on #434's own smoke run against `fake_engine`: the buffered body had counts, the
    reassembled one had none, and the two fixes live in different places — the engine's stream, or
    #159's usage ask, which reaches only the families it probed. A reason that named one would send
    somebody to the wrong machine."""
    got, reasons, _ = _verdict(_steady(), _steady(usage=(None, None)))
    assert got == "keep-off"
    assert any("do not survive reassembly" in r and "#159" in r for r in reasons), reasons


def test_an_engine_that_reports_no_usage_in_either_shape_cannot_earn_it():
    """The reading stated on #434: no counts either way means the gate cannot be met, perfect text or not."""
    got, reasons, _ = _verdict(_steady(usage=(None, None)), _steady(usage=(None, None)))
    assert got == "keep-off"
    assert any("no usage in either shape" in r for r in reasons), reasons


def test_a_reassembled_body_that_is_not_the_buffered_answer_keeps_the_family_off():
    got, reasons, _ = _verdict(_steady(text="one"), _steady(text="two"))
    assert got == "keep-off"
    assert any("not the buffered answer" in r for r in reasons), reasons


def test_a_sse_answer_that_disagrees_with_the_reassembled_body_keeps_the_family_off():
    """Leg C is the engine's own stream, so a leg B that differs from it lost content whatever A said."""
    got, reasons, _ = _verdict(_steady(), _steady(), _leg("C", *[_ok(text="part") for _ in range(REPLIES)]))
    assert got == "keep-off"
    assert any("lost or added content" in r for r in reasons), reasons


def test_a_log_with_a_reassembly_failure_refuses_even_when_this_run_answered():
    got, reasons, _ = _verdict(_steady(), _steady(), log=dict(LOG_OK, stream_reassembly_failed=1))
    assert got == "keep-off"
    assert any("stream_reassembly_failed" in r for r in reasons), reasons


# --------------------------------------------------------------------------- what answers nothing
def test_a_baseline_that_is_itself_nondeterministic_answers_nothing():
    a = _leg("A", _ok(text="one"), _ok(text="two"), _ok(text="three"))
    got, reasons, _ = _verdict(a, _steady())
    assert got == "inconclusive"
    assert any("not deterministic" in r for r in reasons), reasons


def test_a_leg_that_did_not_answer_answers_nothing():
    a = _leg("A", _ok(), _refused("queue_full", 503), _refused("queue_full", 503))
    got, reasons, _ = _verdict(a, _steady())
    assert got == "inconclusive"
    assert any("leg A" in r and "queue_full" in r for r in reasons), reasons


def test_a_leg_b_that_only_partly_answered_answers_nothing():
    """One 500 in leg B is not a verdict about answer shape — the engine, or the queue, said something else."""
    b = _leg("B", _ok(), _ok(), _refused("engine_error", 500))
    got, reasons, _ = _verdict(_steady(), b)
    assert got == "inconclusive"
    assert any("engine_error" in r for r in reasons), reasons


def test_engagement_needs_the_log_and_says_so_without_it():
    """Without the router's log, a body that matched could also have come from an engine that never
    streamed — and a family default earned that way is a false claim about the family (#159)."""
    got, reasons, _ = _verdict(_steady(), _steady(), log=None)
    assert got == "inconclusive"
    assert any("engagement not confirmed" in r for r in reasons), reasons


def test_a_log_with_no_reassembled_line_answers_nothing_though_the_bodies_matched():
    got, reasons, _ = _verdict(_steady(), _steady(), log=dict.fromkeys(LOG_OK, 0))
    assert got == "inconclusive"
    assert any("stream_answer_reassembled" in r for r in reasons), reasons


def test_a_log_showing_fewer_reassemblies_than_leg_b_answers_nothing():
    """Some leg B answers came from an engine that answered a body, so the family is only partly measured."""
    got, reasons, _ = _verdict(_steady(), _steady(), log=dict(LOG_OK, stream_answer_reassembled=2))
    assert got == "inconclusive"
    assert any("never went upstream as a stream" in r for r in reasons), reasons


def test_a_log_saying_answers_came_without_usage_contradicts_the_bodies():
    got, reasons, _ = _verdict(_steady(), _steady(), log=dict(LOG_OK, stream_reassembled_without_usage=1))
    assert got == "inconclusive"
    assert any("cannot both be true" in r for r in reasons), reasons


def test_a_server_with_no_fingerprinted_family_has_no_family_to_record():
    got, reasons, _ = _verdict(_steady(), _steady(), family=None)
    assert got == "inconclusive"
    assert any("no fingerprinted engine family" in r for r in reasons), reasons


# --------------------------------------------------------------------------- the probe's own plumbing
def test_read_log_events_counts_only_the_events_this_probe_reads(tmp_path: Path) -> None:
    lines = [
        json.dumps({"event": "stream_answer_reassembled", "server_id": 1}),
        json.dumps({"event": "request_served", "model": "x"}),
        "a uvicorn access line that is not JSON at all",
        json.dumps({"event": "stream_reassembly_failed", "reason": "no finish_reason"}),
        '{"event": "stream_answer_reassembled"',  # a truncated line is not evidence
    ]
    path = tmp_path / "router.log"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert read_log_events(path) == {"stream_answer_reassembled": 1,
                                     "stream_reassembled_without_usage": 0,
                                     "stream_reassembly_failed": 1}


def test_read_log_events_starts_where_this_run_began(tmp_path: Path) -> None:
    """A router's log outlives a run, so a run that read the whole file would credit itself with the
    reassemblies of the run before it — evidence that reads as proof and is not. `cmd_streamprobe` passes
    the file's size at start, which is the byte offset of everything this run wrote."""
    path = tmp_path / "router.log"
    earlier = json.dumps({"event": "stream_answer_reassembled", "server_id": 1}) + "\n"
    path.write_text(earlier, encoding="utf-8")
    offset = len(earlier.encode("utf-8"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": "stream_answer_reassembled", "server_id": 2}) + "\n")
    assert read_log_events(path)["stream_answer_reassembled"] == 2
    assert read_log_events(path, start_offset=offset)["stream_answer_reassembled"] == 1


def test_sse_text_joins_deltas_and_reads_the_usage_frame() -> None:
    raw = (
        'data: {"choices":[{"index":0,"delta":{"content":"hel"}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":17,"completion_tokens":5}}\n\n'
        "data: [DONE]\n\n"
    )
    assert _sse_text(raw) == ("hello", (17, 5))


def test_sse_text_survives_a_frame_that_is_not_json() -> None:
    raw = 'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\ndata: <<<broken>>>\n\n'
    assert _sse_text(raw) == ("hi", (None, None))


def test_the_model_pick_stays_on_the_server_the_probe_switched() -> None:
    """Advertised ids are `ServerName/model`, so the prefix is what keeps leg B on the row it patched."""
    models = ["other/tiny", "gpu1/tiny", "gpu1/other"]
    assert _pick_model(models, "gpu1", None) == "gpu1/tiny"
    assert _pick_model(models, "gpu1", "anything") == "anything"
    assert _pick_model(models, "gpu9", None) is None


def test_the_server_lookup_accepts_id_then_exact_name_then_folded_name() -> None:
    rows = [{"id": 7, "name": "GPU1"}, {"id": 8, "name": "gpu2"}]
    assert _select_server(rows, "7") is rows[0]
    assert _select_server(rows, "GPU1") is rows[0]
    assert _select_server(rows, "gpu1") is rows[0], "the stored spelling wins (#677 keeps it visible)"
    assert _select_server(rows, "gpu2") is rows[1]
    assert _select_server(rows, "nope") is None


def test_the_cli_takes_the_probe_flags() -> None:
    args = _build_parser().parse_args([
        "streamprobe", "--server", "gpu1", "--api-key", "sk-lr-x", "--admin-token", "tok",
        "--reps", "5", "--log-file", "router.log", "--json-out", "out.jsonl",
    ])
    assert (args.command, args.server, args.reps, args.log_file) == ("streamprobe", "gpu1", 5, "router.log")
    assert args.model is None and args.token_file is None
    assert args.request_timeout == 600.0 and args.retry_after_max == 30.0
    assert args.prompt, "the built-in prompt is a real sentence, so a run without --prompt still measures"
    assert args.temperature == 0.0, "the legs are compared as text, so determinism is the default"
