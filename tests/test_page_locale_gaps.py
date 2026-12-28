"""#546: the per-page locale guard, run over a fixture locale that answers in Han.

A catalog reports coverage over the ids extraction found. That number says nothing about a *page*: the
Settings page's labels and help prose, the flash strings route handlers pass, and the bare `title="…"`
attributes are not ids (#543 measured 115 labels, 9,285 words, 91 flashes and 38 tooltips), so a locale can
read 100 % while the page still prints English. #544's follow-up (comment 15751) ruled the answer —
**enforce per page, with declared gaps** — and `scripts/locale/page_gaps.py` is the enforcement. What this
file pins is the mechanism in both directions, plus the one table the product and the guard share.

* A page that shows Latin prose the guard cannot account for is refused, whether that prose is a template
  line nobody wrapped or a Python string that never reaches a catalog.
* A region may show English **only** under a gap declared in `buncha_ai.locale_gaps`, and only up to the
  number of words it declared: translating costs no edit here, adding English costs one, and a declaration
  whose English has gone is refused as a stale claim.
* A declaration is not a private note. A page that declares a gap renders the notice (`base.html`), so the
  reader is not left hunting for Chinese wording that does not exist — the claim #388 was filed against.
* The guide's *Kept Latin* words, its *Kept shapes*, and the values the router itself prints are exempt,
  for four different reasons that stay separate lists (#544 comment 15751). Merging them is how a missing
  translation hides behind "this is a proper noun".

The locale is a **fixture**: a catalog built over the real English corpus, answered in Han, held in a
temporary directory. Pirate cannot stand in — it answers in Latin, so every word on a Pirate page is Latin
and the question has no meaning. #546 wrote it at the tag `zh`, because that is where a Chinese catalog would
land; #558 landed `zh-Hans`, so the fixture now sits **on that tag** — a fixture at `zh` would be normalised
onto the real locale and the guard would measure the shipped catalog instead of the Han one. The guard is
unchanged either way: the discriminator is the script of the answers (`i18n.answers_in_other_script`), not a
locale name.
"""
from __future__ import annotations

import asyncio
import os
import re
from base64 import b64encode
from datetime import timedelta
from pathlib import Path

import pytest
from babel.messages.catalog import Catalog
from babel.messages.pofile import read_po, write_po
from fastapi.testclient import TestClient
from scripts.locale import page_gaps
from scripts.locale.terminology import parse
from sqlmodel import select

from buncha_ai import i18n, locale_gaps, models
from buncha_ai.auth.flash import FLASH_COOKIE
from buncha_ai.auth.serializers import flash_serializer
from buncha_ai.auth.tokens import generate_admin_token, generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ClientKey,
    ConnectMode,
    Peer,
    PeerState,
    RequestLog,
    Server,
    ServerModel,
    User,
    utcnow,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

REPO = Path(__file__).resolve().parents[1]
EN_CATALOG = REPO / "packages/router/src/buncha_ai/locale/en/messages.po"

# The fixture's tag: the real one. #546 wrote this file while no Chinese catalog existed, and `zh` was the
# tag `normalize_locale` produced from a browser's `zh-CN` — the shape the real language would sit in. #558
# shipped `zh-Hans` (#540's tag ruling), so `zh` now *resolves to* that locale: a fixture kept at `zh` would
# render the shipped catalog instead of the Han one, and the guard would measure nothing. The fixture stays a
# stand-in — Han answers over the real corpus, fixed rather than random — and sits on the real tag, which is
# what `zh-Hans` landing was supposed to do "with no change to the guard".
FIXTURE = i18n.ZH_HANS_LOCALE

# URL → the template it renders, because a gap is declared against a template name: a URL can be reached by
# more than one page (`/servers` renders `servers.html` or a 422 re-render of it), and a declaration has to
# name the markup that holds the copy.
PAGES = {
    "/": "dashboard.html",
    "/analytics": "analytics.html",
    "/servers": "servers.html",
    "/models": "models.html",
    "/requests": "requests.html",
    "/model-costs": "model_costs.html",
    "/virtual": "virtual.html",
    "/keys": "keys.html",
    "/tokens": "tokens.html",
    "/settings": "settings.html",
    "/users": "users.html",
    "/profile": "profile.html",
    "/model-params": "model_params.html",
    "/digest": "digest.html",
    "/leaderboard": "leaderboard.html",
    "/peers": "peers.html",
}

# The pages that need the id of a row this module seeded, so the fixture fills them in after the world exists.
# A detail page is where a template's own copy lives — `request_detail.html` is the whole story of one request
# — and skipping them would let the guard certify a build by its index pages alone.
ROW_PAGES = {
    "/servers/{server_id}/edits": "server_edits.html",
    "/keys/{key_id}/config": "keys_config.html",
    "/requests/{log_id}": "request_detail.html",
}

# What a stranger sees. A page whose `user` is None renders different copy from the same path signed in
# (`/` is the landing page, not the dashboard), and it is still copy the guard has to account for.
ANON_PAGES = {"/login": "login.html", "/signup": "signup.html", "/": "landing.html"}

# The names this module seeds, which are the only operator data on the pages and therefore the only names
# the guard may exempt as `name the operator typed`. Written out so a failure names them, and checked
# against the database by `test_the_exempt_names_are_the_ones_the_fixture_seeded` so the list cannot grow
# into a whitelist of English words. `gap-srv/gap-model` is in it because a model qualified by its server is
# what the virtual-profile picker prints, and the scanner reads it as one token.
SEED_NAMES = frozenset({"admin", "gap-srv", "gap-model", "gap-key", "gap-token", "sk-lr-gap",
                        "gap-srv/gap-model", "gap-peer", "gap-label"})

# A Han stand-in table. The fixture is not a translation — it is a catalog whose answers are *not Latin*,
# which is the only property the guard reads. Fixed rather than random, so a failure names the same words
# on every run.
_HAN = "中文明白话语词文句表数意"

# What a page that declares a gap has to render with it (`base.html` writes the same markup), so the
# what-if tests below can grant a gap without tripping the rule that a gap the reader cannot see is refused.
NOTICE = f'<p class="{locale_gaps.NOTICE_CLASS}" role="note">{_HAN[:6]}</p>'

# Whole `<code>`/`<pre>` blocks are kept intact, not just their tags: the guide rules their contents as
# verbatim router output (#353), and an answer that Han-ified `queue_full` would be the fixture breaking the
# rule the guard is meant to enforce.
_PROTECTED = re.compile(
    r"%\([^)]*\)[sdf]|\{\{[^}]*\}\}|&#?\w+;|</?(?:code|pre|kbd|samp|var)\b[^>]*>.*?</(?:code|pre|kbd|samp|var)>"
    r"|</?[A-Za-z][A-Za-z0-9]*\b[^>]*/?>|`[^`]*`",
    re.DOTALL,
)
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9@._/+-]*[A-Za-z0-9]|[A-Za-z]")


def _keeps() -> frozenset[str]:
    """The guide's *Kept Latin* words for the language the fixture stands in for."""
    return frozenset(parse()["zh-Hans"].latin)


def _standin(word: str, keeps: frozenset[str]) -> str:
    """One Latin word as Han, deterministically."""
    if word.casefold() in {one.casefold() for one in keeps}:
        return word
    seed = sum(ord(one) for one in word.casefold())
    length = 1 + (len(word) - 1) // 4
    return "".join(_HAN[(seed + index * 7) % len(_HAN)] for index in range(length))


def _prose(text: str, keeps: frozenset[str]) -> str:
    """Han words in the original spacing.

    Packing the Han out without spaces would glue a kept Latin word onto its neighbour — `EWMA tok/s`
    becoming the one token `EWMAtok` — which the guard would then report as Latin residue the fixture itself
    invented. Real Chinese copy leaves a space around a Latin term, so the fixture keeps the whitespace the
    English had.
    """
    return _TOKEN.sub(lambda match: _standin(match.group(0), keeps), text)


def _answer(text: str, keeps: frozenset[str]) -> str:
    """One id answered in Han, with everything that is not prose kept byte-for-byte."""
    pieces: list[str] = []
    position = 0
    for span in _PROTECTED.finditer(text):
        pieces.append(_prose(text[position:span.start()], keeps))
        pieces.append(span.group(0))
        position = span.end()
    pieces.append(_prose(text[position:], keeps))
    return "".join(pieces)


def _fixture_catalog(keeps: frozenset[str]) -> Catalog:
    """The real English corpus, answered in Han.

    A plural site gets the **same** answer for every form, which is what #539 rules for a language with one
    plural form: `msgid` and `msgid_plural` hold the same text, and `i18n` drops the extra form when the
    catalog loads. Answering only the first form would leave the second empty, and an empty answer falls back
    to the English `msgid_plural` — which is how a catalog that looks complete prints English.
    """
    # Babel's own spelling, the same boundary `sync` crosses when it writes a catalog (#540): the tag the
    # product exposes is `zh-Hans`, the tag Babel parses is `zh_Hans`.
    catalog = Catalog(locale=i18n.babel_tag(FIXTURE))
    for message in read_po(EN_CATALOG.open("rb")):
        if not message.id:
            continue
        if isinstance(message.id, tuple):
            catalog.add(message.id, tuple(_answer(one, keeps) for one in message.id))
        else:
            catalog.add(message.id, _answer(str(message.string or message.id), keeps))
    return catalog


def _flash(text: str) -> tuple[str, str]:
    """A real flash cookie: `auth/flash.py`'s own serializer, so the page treats it as one of its own."""
    return FLASH_COOKIE, flash_serializer().dumps({"category": "info", "text": text})


@pytest.fixture(scope="module")
def han_pages(tmp_path_factory):
    """Every admin page, rendered under a locale whose words are Han, each carrying a flash.

    The flash is part of the state being measured, not decoration: the 91 `message=` strings route handlers
    pass to `add_flash` are Python literals with no message id (#543), and a page rendered without one would
    let the build forget that half the corpus exists. The world is seeded by this module (conftest gives every
    module a fresh schema), so the row counts behind a ceiling are the same on every run.

    The fixture locale is installed for the whole module rather than only while the pages are rendered,
    because the guard reads the product's own language list when it decides what a language tag is: a page
    that prints `zh-Hans` in its locale picker is showing a tag the build knows, and that is true when the
    tests run just as it was when the page was rendered. The other shipped catalogs are copied alongside the
    Han one — the fixture overwrites the real `zh-Hans` file in the copy, so the Han answers are what the
    pages render — and `catalog_answers_in_other_script` can be asked about them while the fixture is in place.
    """
    keeps = _keeps()
    root = tmp_path_factory.mktemp("han-catalog")
    for shipped in i18n.SUPPORTED_LOCALES:
        shipped_path = i18n.LOCALE_DIR / shipped / i18n.CATALOG_FILENAME
        if not shipped_path.exists():
            continue  # a locale whose catalog nobody has filled in yet has nothing to copy
        target = root.joinpath(shipped)
        target.mkdir()
        target.joinpath(i18n.CATALOG_FILENAME).write_bytes(shipped_path.read_bytes())
    root.joinpath(FIXTURE).mkdir(exist_ok=True)
    root.joinpath(FIXTURE, i18n.CATALOG_FILENAME).write_bytes(_po_bytes(_fixture_catalog(keeps)))
    original_dir, original_locales = i18n.LOCALE_DIR, i18n.SUPPORTED_LOCALES
    i18n.LOCALE_DIR = root
    i18n.SUPPORTED_LOCALES = original_locales if FIXTURE in original_locales else (*original_locales, FIXTURE)
    i18n.reset_catalog_cache()
    try:
        ids = _seed_world()
        pages: dict[str, str] = {}
        name, value = _flash("Signed out.")
        # Two clients: one that never signed in, so the anonymous pages render their anonymous copy, and one
        # that did, which is who the admin pages exist for.
        with TestClient(app) as stranger:
            for path, template in ANON_PAGES.items():
                stranger.cookies.set(name, value)
                response = stranger.get(path, params={"lang": FIXTURE})
                assert response.status_code == 200, f"{path} did not render for a stranger under {FIXTURE}"
                pages[template] = response.text
        with TestClient(app) as client:
            _login(client)
            for path, template in {**PAGES, **ROW_PAGES}.items():
                client.cookies.set(name, value)
                response = client.get(path.format(**ids), params={"lang": FIXTURE})
                assert response.status_code == 200, f"{path} did not render under {FIXTURE}"
                pages[template] = response.text
        yield pages
    finally:
        i18n.LOCALE_DIR, i18n.SUPPORTED_LOCALES = original_dir, original_locales
        i18n.reset_catalog_cache()


def _po_bytes(catalog: Catalog) -> bytes:
    import io

    buffer = io.BytesIO()
    write_po(buffer, catalog)
    return buffer.getvalue()


def _login(client: TestClient) -> None:
    client.get("/login")
    response = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert response.status_code == 303


def _seed_world() -> dict[str, int]:
    """One server, one priced model, one key, one admin token, one request row: every table has a row.

    A guard over pages that render no rows checks no headers, no cells and no per-row tooltips, and a check
    over nothing passes by saying nothing (#219 learned this the same way). The ids come back because the
    detail pages (`/servers/…/edits`, `/keys/…/config`, `/requests/…`) are addressed by them.
    """
    async def _go() -> dict[str, int]:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None, "conftest's bootstrap admin is missing"
            await session.refresh(admin)
            key = ClientKey(user_id=admin.id, name="gap-key", key_hash=hash_token(generate_client_key()),
                            key_prefix="sk-lr-gap")
            session.add(key)
            await session.commit()
            await session.refresh(key)
            session.add(AdminApiToken(user_id=admin.id, created_by=admin.id, name="gap-token",
                                      token_hash=hash_token(generate_admin_token())))
            srv = Server(owner_id=admin.id, name="gap-srv", connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:9/")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            model = ServerModel(server_id=srv.id, model_id="gap-model", context_length=8192,
                                cost_in_per_mtok=1.25, cost_out_per_mtok=2.5)
            session.add(model)
            row = RequestLog(
                ts=utcnow(), model_requested="gap-model", model_resolved="gap-model",
                user_id=admin.id, key_id=key.id, server_id=srv.id, status=200, latency_ms=120,
                ttft_ms=40, queue_wait_ms=15, warm_gate_ms=8, prompt_tokens=500,
                completion_tokens=70, cached_tokens=200, streamed=True, client_ip="203.0.113.7",
                pin_state="created", model_status="ready",
            )
            session.add(row)
            # #1203: one federation, verified and paused, so the peer card renders its identity block,
            # its code lines and its Resume control rather than an empty list — a guard over a page with
            # no rows checks nothing (#219's lesson).
            peer = Peer(owner_id=admin.id, handle="gap-peer", display_name="gap-label",
                        base_url="https://gap-peer.invalid", state=PeerState.paused,
                        peering_code_hash=hash_token("gap-peer-code"),
                        peering_code_expires_at=utcnow() + timedelta(days=7),
                        remote_code_enc="stub", remote_instance_id="gap-instance",
                        remote_public_key=b64encode(b"\x00" * 32).decode("ascii"),
                        verified_at=utcnow())
            session.add(peer)
            await session.commit()
            await session.refresh(row)
            return {"server_id": srv.id, "key_id": key.id, "log_id": row.id}

    return asyncio.run(_go())


def _judge(markup: str, declared: tuple[locale_gaps.Gap, ...] = (),
           data: frozenset[str] = SEED_NAMES) -> page_gaps.PageReport:
    """Judge markup that is not a product page: the guard's own arithmetic, with no declarations implied.

    `declared=()` is what keeps these tests about the rule rather than about whatever copy a real page
    happens to hold today, and `data` is the fixture's own seeded names, which is what the exemption for an
    operator's name needs in order to be a rule about names rather than a licence for any Latin word.
    """
    return page_gaps.check_page("fixture.html", markup, declared=declared, keeps=_keeps(), data=data)


def _residue(report: page_gaps.PageReport) -> dict[str, int]:
    return {one: count for one, count in report.residue.items() if count}


# --- the rule over the product's own pages -------------------------------------------------------------

def test_every_page_accounts_for_the_english_it_shows(han_pages):
    """The rule as #546 means it: each page says its words in the locale, or declares the gap.

    The declarations come from `buncha_ai.locale_gaps` — the same table `base.html` renders the reader's
    notice from — so this test refuses a page that shows English no one admitted to, English beyond what was
    admitted, a declaration whose English is gone, and a gap the reader cannot see.
    """
    problems = []
    for template, markup in han_pages.items():
        report = page_gaps.check_page(template, markup, keeps=_keeps(), data=SEED_NAMES)
        if report.problems:
            detail = "; ".join(report.problems)
            problems.append(f"{template}: {detail}\n  residue by region: {report.residue}")
    assert not problems, "\n".join(problems)


def test_the_pages_the_router_renders_are_the_pages_the_guard_judges(han_pages):
    """The guard's page list cannot quietly be a subset of the build.

    A gap is declared page by page, so the cheapest way for this guard to stop meaning anything is a new
    template nobody renders here: it would be judged by no one and declare nothing, which is the state #546
    exists to end. So the pages the router can answer are read out of the route source — where a new page
    appears first — and matched against what the fixture actually rendered.
    """
    source = (REPO / "packages/router/src/buncha_ai/admin/web.py").read_text(encoding="utf-8")
    rendered = set(re.findall(r"render\(\s*request,\s*\"([^\"]+\.html)\"", source))
    assert rendered, "no template is rendered in admin/web.py, so this test is reading the wrong file"
    judged = set(han_pages)
    # `base.html` is the shell every page extends and `_server_stats.html` a component one page includes:
    # neither is a page a request answers with, and the copy they hold is judged on the pages that show it.
    shells = {one for one in rendered if one == "base.html" or one.startswith("_")}
    unjudged = sorted(rendered - shells - judged)
    assert not unjudged, (f"the router renders pages the guard never looks at: {unjudged} — render them in "
                          "PAGES, ROW_PAGES or ANON_PAGES and declare whatever English they hold")
    stale = sorted(judged - rendered - shells)
    assert not stale, f"the fixture judges templates no route answers with: {stale}"


def test_a_ceiling_is_a_measurement_not_a_number_chosen_to_never_be_hit(han_pages):
    """Every ceiling sits just above what the fixture world actually measured.

    The first test says a page stays inside its declarations; this one says the declarations are *near* the
    measurement, which is the half that keeps the table honest. A ceiling written far above the count is how a
    gap quietly absorbs the next hundred unwrapped sentences, and the failure message is the table a reviewer
    reads to set the numbers.
    """
    reports = {template: page_gaps.check_page(template, markup, keeps=_keeps(), data=SEED_NAMES)
               for template, markup in han_pages.items()}
    table = []
    for template, gaps in locale_gaps.PAGE_GAPS.items():
        residue = reports[template].residue
        for gap in gaps:
            measured = sum(one for context, one in residue.items() if locale_gaps.covers(gap, context))
            table.append(f"{template} / {gap.name}: measured {measured}, declared {gap.max_words}")
            assert measured <= gap.max_words, table[-1] + " — the page holds more than it declared"
            assert gap.max_words <= measured * 1.4 + 20, table[-1] + " — declared far above what was measured"
    # A shared gap is written once for every page, so it is sized against the page that holds the most of it.
    for gap in locale_gaps.SHARED_GAPS:
        biggest = max(sum(one for context, one in reports[template].residue.items()
                          if locale_gaps.covers(gap, context)) for template in han_pages)
        assert gap.max_words >= biggest, f"{gap.name}: {biggest} words sit in it, the declaration allows {gap.max_words}"
        table.append(f"shared / {gap.name}: largest page holds {biggest}, declared {gap.max_words}")
    assert table, "no gap is declared anywhere, which means the build claims every page is fully translated"


def test_the_exempt_names_are_the_ones_the_fixture_seeded(han_pages):
    """`name the operator typed` needs the caller to say which names exist, so the list has to be auditable.

    Without this the exemption is a licence: pass enough English words as `data` and the guard stops refusing
    English. The list here is exactly the rows `_seed_world` wrote, read back out of the database — which is
    why this test asks for `han_pages`: the seeded world is the fixture's, and a test that ran before it would
    be reading an empty database and concluding the exemption needs no names at all.
    """
    async def _read() -> set[str]:
        names: set[str] = set()
        async with get_session_factory()() as session:
            for one in await session.exec(select(Server.name)):
                names.add(one)
            for one in await session.exec(select(ServerModel.model_id)):
                names.add(one)
            for one in await session.exec(select(ClientKey.name)):
                names.add(one)
            # What the Keys page prints for a key is its prefix, not its label, and the prefix is part of the
            # operator's own credential rather than the product's copy.
            for one in await session.exec(select(ClientKey.key_prefix)):
                names.add(one)
            for one in await session.exec(select(AdminApiToken.name)):
                names.add(one)
            for one in await session.exec(select(User.username)):
                names.add(one)
            # #1203: a peer card prints its handle and the operator's label for it, and both are the
            # operator's own words rather than the product's copy.
            for one in await session.exec(select(Peer.handle)):
                names.add(one)
            for one in await session.exec(select(Peer.display_name)):
                if one:
                    names.add(one)
            for model, server in await session.exec(
                    select(ServerModel.model_id, Server.name)
                    .where(ServerModel.server_id == Server.id)):
                names.add(f"{server}/{model}")
        return names

    assert asyncio.run(_read()) == set(SEED_NAMES)


def test_every_declaration_names_the_ruling_behind_it():
    """A gap is a decision, and the reason string is the half a reviewer reads.

    Each reason names the ticket that decided this English stands (#543 is the inventory of the residue;
    #544's follow-up is the rule that a gap must be declared rather than implied). A declaration without a
    ticket reference is somebody giving up on copy without asking.
    """
    for template, gaps in locale_gaps.PAGE_GAPS.items():
        for gap in gaps:
            assert re.search(r"#\d+", gap.reason), f"{template}: {gap.name} names no ticket"
    for gap in locale_gaps.SHARED_GAPS:
        assert re.search(r"#\d+", gap.reason), f"shared gap {gap.name} names no ticket"


def test_a_page_that_declares_a_gap_says_so_to_the_reader(han_pages):
    """Every declaring page renders the notice, and the notice is itself a catalog id.

    This is the #388 failure mode: a page that reports 100 % coverage while printing English is a page the
    reader cannot diagnose. The sentence is in the English catalog, so a language that leaves it untranslated
    fails the coverage report rather than shipping a blank.
    """
    for template, markup in han_pages.items():
        if locale_gaps.gaps_for(template):
            assert page_gaps.renders_notice(markup), f"{template} declares a gap and shows no notice"
    ids = {str(message.id) for message in read_po(EN_CATALOG.open("rb")) if message.id}
    notice = "Some of this page is still English: that copy has no translation yet."
    assert notice in ids, "the notice is not an id the catalogs have to answer"


def test_the_fixture_answers_in_han_wherever_the_catalog_has_an_answer(han_pages):
    """The fixture has to be the thing the guard is asking about, or every test here proves nothing.

    A fixture catalog that failed to load would leave the pages English, and the guard would report the whole
    build as residue: a failure that looks dramatic and measures nothing. So the check is that specific ids
    the catalog answers are on the page in their Han form — not merely that some Han exists.
    """
    keeps = _keeps()
    catalog = read_po(EN_CATALOG.open("rb"))
    answers = {str(message.id): _answer(str(message.string or message.id), keeps)
               for message in catalog if message.id and not isinstance(message.id, tuple)}
    assert page_gaps.uses_non_latin_answers(list(answers.values()))
    dashboard = han_pages["dashboard.html"]
    assert f"<html lang=\"{FIXTURE}\"" in dashboard, "the page did not render under the fixture locale"
    # Three ids the dashboard prints as its own words, not inside a tooltip or an attribute. Plain
    # ids only: #917 made the count tiles plural entries, and a plural entry's id is a tuple here,
    # which the answers dict above deliberately skips.
    for message_id in ("Servers", "Avg latency (ms)", "Total tokens (24h)"):
        han = answers.get(message_id)
        assert han, f"{message_id!r} is not an id in the English catalog any more"
        assert han != message_id, f"{message_id!r} answered itself"
        assert han in dashboard, f"the dashboard does not print {message_id!r} as {han}"
    residue = page_gaps.check_page("dashboard.html", dashboard, keeps=keeps, data=SEED_NAMES).residue
    assert any(context.endswith("[title]") for context in residue), (
        f"the guard found no attribute residue on the dashboard, so it is not reading attributes: {residue}")


# --- the exemptions, each for its own reason -----------------------------------------------------------

def test_the_guide_s_kept_words_are_not_residue():
    """A locale writes some words in Latin on purpose, and the guard has to know that is not a gap.

    `API`, `URL`, `OpenAI`, `tok/s` and the product's own name are ruled in `docs/terminology.md` for this
    language. If they counted as untranslated English every page would fail for copy the guide itself chose,
    and the first thing a maintainer does with a guard that cries about ruled terms is turn it off. The markup
    is what a translated page actually looks like: Han around the Latin terms, with the Latin ones spelled as
    the guide spells them.
    """
    markup = ('<h2>buncha.ai</h2><p>中文明白话语读取 API URL 与 OpenAI 端点，保留 tok/s 与 TTFT。'
              'HTTPS 与 IP 同样写作拉丁字母。</p>')
    report = _judge(markup)
    assert report.total == 0, {one.word: one.context for one in page_gaps.scan(markup, keeps=_keeps())
                               if not one.exempt}
    kept = {one.word for one in page_gaps.scan(markup, keeps=_keeps()) if one.kept}
    # The product's name is reported as the one word the guide rules it to be. A ruled phrase whose parts
    # were separate words — which is what the old two-word name was — reached this assertion as its halves,
    # because the scanner names the words a reader sees inside the permitted span. The dot makes the new name
    # one word, so it is named whole: the guard now reports exactly the spelling the guide rules, and a page
    # that writes the brand some other way is residue rather than a permitted half.
    assert {"buncha.ai", "API", "URL", "OpenAI", "tok/s", "TTFT", "HTTPS", "IP"} <= kept, kept


def test_a_quoted_literal_a_code_element_a_header_and_a_figure_are_not_residue():
    """The *Kept shapes* rows that key on how a string is written need no permission from the page.

    #353 ruled them in prose — never translate a backquoted literal, a refusal code, a model id or a
    credential — and #546 reads them in the served markup: a refusal code inside `<code>`, a `…`-quoted string
    in copy, a header as the wire spells it, a figure with its unit on it (#112 and #40 keep number formatting
    out of localisation, so `24 h` is Latin in every language by rule).
    """
    markup = ('<p>中文回答 <code>queue_full</code> 并发送 X-Forwarded-For；窗口 `Retry-After` 为 24 h，'
              '上限 512MB，主机 203.0.113.7，记录于 2026-12-01T07:46:02Z。</p>')
    report = _judge(markup)
    assert report.total == 0, [one.word for one in page_gaps.scan(markup, keeps=_keeps()) if not one.exempt]


def test_a_value_the_router_prints_is_exempt_only_where_a_value_stands():
    """`medium` in a table cell is a stored priority; `medium` in a sentence is an adjective.

    The guide rules the printed value (`buncha_ai.models`' own enums, plus the ledger's documented columns)
    as Latin because the reader meets the same word in a JSON response and in `docs/routing.md`. That is not
    the UI's status *word*: a card says 在线 rather than `online`, because a status word is product copy and
    translates (#533 decision 4a). The gate is the markup region, and without it the value rule would
    swallow prose — which is #546's warning about a gap hiding behind a proper noun.
    """
    cell = _judge('<table><tr><td>degraded</td><td class="muted">blocklist</td></tr></table>')
    assert cell.total == 0, cell.residue
    prose = _judge('<p>中文说明 The engine reported degraded and chose blocklist for it.</p>')
    assert {"degraded", "blocklist"} <= set(prose.undeclared[0].words), prose.problems


def test_an_operator_s_name_is_exempt_only_when_it_stands_alone():
    """A name somebody typed is their data, not the product's copy — where a value stands on its own.

    The guide's `name the operator typed` row rules a server name or a key label verbatim, because a
    translation of it would mislabel the thing they named. Inside a sentence the same letters are the page
    talking about that name, and the page has to say it in its own language or declare the gap.
    """
    cell = _judge('<table><tr><td>gap-srv</td><td><span class="tag">gap-model</span></td></tr></table>')
    assert cell.total == 0, cell.residue
    prose = _judge('<p>中文说明 gap-srv answered that request.</p>')
    assert prose.total, "the guard let a page write a sentence in English because one word was a name"


def test_a_placeholder_is_an_example_and_not_copy():
    """`placeholder="qwen"` is what the field asks you to type, and #533 keeps that Latin.

    Reading placeholders as copy would declare half the form fields in the build as translation gaps without
    translating one word the reader is asked to read.
    """
    report = _judge('<input placeholder="e.g. qwen or box-d-lms"><p>说明</p>')
    assert report.total == 0, report.residue


def test_a_script_and_a_style_block_are_not_copy():
    """A guard that reads JavaScript strings as page prose spends its findings on the wrong thing."""
    markup = ('<script>const message = "Nothing here";</script>'
              '<style>.panel { color: rebeccapurple; }</style><p>中文词汇</p>')
    report = _judge(markup)
    assert not report.undeclared, report.undeclared


# --- the declared half ---------------------------------------------------------------------------------

def test_an_unwrapped_english_line_is_refused():
    """English that never became an id is the residue a coverage report cannot see.

    The template line this stands in for is real: until #546 the dashboard's streamed cell printed
    `{{ 'yes' if r.streamed else 'no' }}`, which is a verdict the page gives rather than a value the router
    printed, and it stayed English under every locale while the catalog read 100 %.
    """
    markup = '<table><tr><td>{{ yes-or-no }}</td></tr></table><p>中文说明 A sentence nobody wrapped.</p>'
    report = _judge(markup)
    assert report.total, report.problems
    assert any("sentence" in " ".join(one.words) for one in report.undeclared), report.problems


def test_a_declaration_permits_its_region_and_its_ceiling_is_real():
    """A gap permits the English it names, and no more than the words it declared.

    The asymmetry is the point: translating a region costs no edit in the declaration table, adding a new
    sentence to one costs an edit there and in the review that goes with it. Each case carries the reader's
    notice, because a declaration without it is refused by `test_a_gap_the_reader_cannot_see_is_refused`.
    """
    markup = ('<div class="stat" title="A long English explanation of one tile"><span>说明</span></div>' + NOTICE)
    declared = (locale_gaps.Gap("tile tooltip", ("div.stat[title]",), 8, "bare `title=…` copy (#543)"),)
    report = _judge(markup, declared=declared)
    assert not report.problems, report.problems
    assert report.total == 7, report.residue

    tightened = _judge(markup, declared=(locale_gaps.Gap("tile tooltip", ("div.stat[title]",), 3,
                                                         "same reason (#543)"),))
    assert tightened.over, "a region showed more English than it declared and nothing said so"


def test_a_declaration_covers_the_regions_below_its_own():
    """A declaration names an element, not every class and attribute spelling it appears with.

    `button.tip` is one declaration for a control that carries its help text in three attributes; `td`
    covers `td.muted`. Without this the table would be a list of markup spellings nobody maintains.
    """
    markup = ('<button class="tip" data-tip="Help prose here" aria-label="Label prose" title="More prose">'
              '说明</button><td class="muted">说明</td>' + NOTICE)
    declared = (locale_gaps.Gap("help prose", ("button.tip", "td"), 8, "Python-side help strings (#543)"),)
    report = _judge(markup, declared=declared)
    assert not report.problems, report.problems


def test_a_declaration_whose_english_is_gone_is_a_stale_claim():
    """A gap list that keeps a finished gap reads as work still to do.

    This is the half that makes the table shrink: when a commit wraps the copy, the declaration has to go in
    the same commit, or the guard reports a gap that no longer exists.
    """
    markup = '<div class="stat" title="中文说明"><span>说明</span></div>' + NOTICE
    report = _judge(markup, declared=(locale_gaps.Gap("tile tooltip", ("div.stat[title]",), 8,
                                                       "bare `title=…` copy (#543)"),))
    assert report.stale, report.problems
    assert not report.undeclared, report.undeclared


def test_a_gap_the_reader_cannot_see_is_refused():
    """A declaration has to be shown, not only recorded.

    A page that declares a gap in a Python table and renders nothing about it claims to be translated, which
    is the claim #388 was filed against.
    """
    markup = '<div class="stat" title="English explanation of one tile"><span>说明</span></div>'
    report = _judge(markup, declared=(locale_gaps.Gap("tile tooltip", ("div.stat[title]",), 8,
                                                       "bare `title=…` copy (#543)"),))
    assert report.missing_notice, report.problems
    assert page_gaps.NOTICE_CONTEXT.startswith("p."), page_gaps.NOTICE_CONTEXT
    assert locale_gaps.NOTICE_CLASS in page_gaps.NOTICE_CONTEXT, (
        "the guard looks for a different context than the markup `base.html` writes")
    assert not report.over and not report.stale, "the notice being missing is the only complaint here"


def test_the_notice_is_rendered_only_where_the_locale_cannot_answer(han_pages):
    """`en` and `pir` answer in Latin, so they have nothing untranslated to admit.

    `render()` decides the notice from the script of the locale's answers, which is why no English or Pirate
    page carries the sentence, and why a language joins the enforced set by writing its catalog rather than by
    being added to a list. The majority rule is checked in both directions: a Han catalog that keeps some
    terms Latin is still a Han catalog, and a Latin catalog with one stray answer is not.
    """
    assert not i18n.catalog_answers_in_other_script("en"), "the English catalog answers in another script"
    assert not i18n.catalog_answers_in_other_script("pir"), "Pirate answers in Latin"
    assert i18n.catalog_answers_in_other_script(FIXTURE), "the fixture locale's answers are not read as Han"
    assert i18n.answers_in_other_script(["中文说明", "中文句子", "API"])
    assert not i18n.answers_in_other_script(["English words only", "More English", "中文"])
    # A tie is not a majority: a catalog that answers half its ids in another script is not yet that language,
    # and enforcing the residue rule on it would refuse copy its own catalog chose to keep.
    assert not i18n.answers_in_other_script(["中文说明", "API"])
    assert not i18n.answers_in_other_script([])
    assert not i18n.answers_in_other_script(["", "  "]), "an empty answer falls back to English"
