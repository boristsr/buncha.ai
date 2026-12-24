"""#303: one catalogue owns the settings prose, so the page and the reference cannot drift.

The Settings page and the settings reference this ticket adds (`docs/settings.md`) are two readers
of the same facts. Before this ticket the
page owned the wording — labels in `settings_runtime`, tooltip text and card grouping in
`admin/web.py` — which meant a reference had to copy sentences, and a second language would give
every sentence two copies to keep in step. `settings_catalog` is now the only place a sentence about
a settings key is written, and these tests pin what that guarantees:

* every runtime key has a label and a meaning in the catalogue (the page renders both),
* the page renders the catalogue's words verbatim, so the extraction changed where a sentence lives
  and not what a reader sees (#303's acceptance: the page renders identically),
* nothing restates the catalogue inside the page module — a sentence copied back into `admin/web.py`
  is the drift this ticket exists to prevent, and it fails here rather than diverging quietly.

Grouping, the Advanced tier and the per-card membership are asserted by
`tests/test_settings_page_labels.py` and `tests/test_settings_advanced_tier.py`, which now read the
catalogue instead of `web.py`'s private dictionaries.
"""
from __future__ import annotations

import ast
import asyncio
import os
import re
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models, settings_catalog
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import RUNTIME_SETTINGS, env_var_name

REPO = Path(__file__).resolve().parents[1]


def _escaped(text: str) -> str:
    """How Jinja's autoescape renders `text` in an attribute.

    Jinja's own table differs from `html.escape`: it writes `&#39;` and `&#34;` rather than `&#x27;`
    and `&#x22;`, so a verbatim comparison has to use Jinja's spelling or it fails on an apostrophe
    that both sides agree about.
    """
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&#34;").replace("'", "&#39;"))
ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def test_every_runtime_key_has_a_label_and_a_meaning():
    """The two lookups the page performs, over the whole runtime registry.

    A key that reaches `RUNTIME_SETTINGS` without a label appears on the page as a raw snake_case
    identifier, and one without a meaning loses its tooltip — both are the bug #205 removed, so the
    catalogue must cover the registry completely, not merely the keys it happens to describe.
    """
    assert set(settings_catalog.SETTING_LABELS) == set(RUNTIME_SETTINGS), (
        "a runtime key has no display name: set the catalogue, not the page"
    )
    missing = set(RUNTIME_SETTINGS) - set(settings_catalog.SETTING_MEANINGS)
    assert missing == set(), f"runtime keys with no meaning: {sorted(missing)}"


def test_every_meaning_is_one_line_of_prose():
    """The reference prints one meaning per row, so a meaning must not carry a paragraph break.

    The page renders a meaning inside a tooltip and the reference inside a table cell; a newline
    breaks the table rather than the tooltip, so the constraint belongs to the catalogue. Long is
    fine — the tooltips are the definitions of these keys — but a blank line is not.
    """
    for key, text in settings_catalog.SETTING_MEANINGS.items():
        assert "\n" not in text, key
        assert text.strip() == text and text.endswith((".", ")")), f"{key}: {text[-30:]!r}"


def _settings_page() -> str:
    async def _seed() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                ))
                await session.commit()

    asyncio.run(_seed())
    with TestClient(app) as client:
        client.get("/login")
        r = client.post(
            "/login",
            data={"username": ADMIN_USER, "password": ADMIN_PASS,
                  "csrf_token": client.cookies.get("lr_csrf")},
            follow_redirects=False,
        )
        assert r.status_code == 303, r.text
        return client.get("/settings").text


def test_the_catalogue_covers_every_settings_field():
    """Every `Settings` field has a meaning line, including the boot-only ones (#303).

    The page cannot show a boot-only key, so the reference is the only surface that can — which is
    why the meaning has to exist for a key no control edits. #108's answer is that every settings
    field is documented *somewhere*, and this assertion is that rule made mechanical: a field added
    to `config.Settings` without a line in the catalogue fails here rather than turning the
    reference into a document with a silent hole in it. The two derived startup flags are fields
    too, so they get a line; their line says what they are instead of pretending they are tunable.
    """
    from buncha_ai.config import Settings

    fields = set(Settings.model_fields)
    assert set(settings_catalog.SETTING_MEANINGS) == fields, (
        "a settings field has no meaning line: add it to the catalogue, or the reference omits a "
        "field it claims to name"
    )
    assert len(fields) == 151 and len(RUNTIME_SETTINGS) == 126, (
        "the 151-field / 126-runtime-editable signposts in the guides need restating (#106; #293 "
        "added the vault's window and its own boot secret, #322 the dispatched cancel switch, #325 "
        "Gotify's URL and app token, #333 the model-swap cooldown's two windows and its cap, #352 "
        "the pin-displacement shadow's switch and its window, #353 the interface language, #344 "
        "the resident-model eviction shadow, #334 the idle-time pre-warm and its three tuning knobs, "
        "#315 the shared-backlog shadow's kill switch, #400 the model-swap quiet period, #413 the "
        "three knobs of an on-demand benchmark, #381 the rotation-lease shadow's kill switch, #432 "
        "the tunneled wait for an engine's first byte, #439 the switch that lets a residency hold "
        "act and the two knobs that price it, #478 the model lease with its idle release — the "
        "quiet period's rename and the ceiling it never had, whose retired name stays a field that "
        "startup reads and no write may name, #342 the bound on how much one key may have waiting, "
        "#480 the reply half of the residency slice and its floor, #494 and SPEC-R1 each taking one "
        "back by *retiring* a switch nothing succeeds, #664 taking one back the same way by retiring "
        "the slice's reply cap when the yield became an AND of the window and the floor, #355 the "
        "chain-reconstructability shadow, "
        "one field defaulting on because its ruling's evidence has to come from a live fleet, and "
        "#475 the start-vs-wait shadow's kill switch, on by default for the same reason, and #716 the "
        "cadence the database file is rewritten on, and #452 the sign-up budget for the whole "
        "deployment with the cap on the wait it announces, and #793 the bound on the paste-a-key "
        "identify door — one runtime field on the guards card, charged per account because the "
        "door is authenticated, and #668 the retired name of the residency reply minimum, which "
        "stays a field so a stored value still folds at boot and no write may name, and #616 the "
        "ceiling over a request's whole life that its queue wait never bounded, and #381 again — the "
        "swap-defer price test, the one field this ticket adds that ships **off**, because a "
        "measurement earning a deciding role is a ruling a deployment takes rather than a default "
        "it inherits, and #954 the bound on the three doors that ask a signed-in account for its "
         "password again — one runtime field on the guards card, keyed per account like #793's "
         "because the door is already authenticated)"
    )
    for key in fields - set(RUNTIME_SETTINGS):
        assert settings_catalog.SETTING_MEANINGS[key], key


def test_the_reference_names_the_cards_the_page_renders():
    """The reference's `Where you change it` column says "Settings page — <card>", so the card has
    to be called that. A card renamed in the template while the catalogue keeps the old name would
    point a reader at a heading that does not exist, which is a worse guide than no guide.
    """
    page = _settings_page()
    for name, title in settings_catalog.CARD_TITLES.items():
        assert f"<h2>{_escaped(title)}</h2>" in page, f"card {name}: no such heading on the page"
    for _name, title, _blurb, _keys in settings_catalog.ROUTING_GROUPS:
        # #1124: every group keeps an `<h2>` card of its own, demoted wholesale or not.
        assert _escaped(title) in page, f"group {title}: not on the page"
    assert settings_catalog.card_of("ip_allowlist") == "Client IP allow list"
    assert settings_catalog.card_of("conv_shadow_enabled") == "Prefill Thrash Prevention"


def test_no_boot_only_field_renders_as_a_control():
    """The 24 boot-only keys have wording and no control, and the page must keep it that way.

    A `name=` for a boot-only key would mean the form posts something `RUNTIME_SETTINGS` refuses
    with `422 Unknown setting`, so the reference would promise an edit the write path rejects. This
    is the other half of #303: the extra wording must not become a fake affordance.
    """
    page = _settings_page()
    for key in settings_catalog.BOOT_ONLY_HELP:
        assert f'name="{key}"' not in page, f"{key} is boot-only but rendered as an input"


def test_the_page_renders_the_catalogues_words_verbatim():
    """The extraction is a move, not a rewrite: each key's label and meaning appear as written.

    Every runtime key is checked, including the demoted ones — each card's own Advanced section
    renders the same `?` badge, so a demoted key loses nothing by moving. The comparison uses Jinja's own escaping:
    the meanings contain apostrophes and quotes, and an escaped mismatch is exactly the kind of
    silent change this ticket could otherwise ship.
    """
    page = _settings_page()
    for key in RUNTIME_SETTINGS:
        meaning = settings_catalog.SETTING_MEANINGS[key]
        # The Notifications card's checkboxes show their own plain-words label (#144), so that is
        # the string a reader sees for these six keys; the registry label is still in the catalogue
        # and is what the reference prints.
        label = settings_catalog.NOTIFY_TOGGLES.get(key, settings_catalog.SETTING_LABELS[key])
        assert _escaped(meaning) in page, f"{key}: its meaning is not on the page verbatim"
        assert _escaped(label) in page, f"{key}: its label is not on the page"
        # #205's identifier line, so the control can still be matched to `.env`.
        assert _escaped(f"{key} · {env_var_name(key)}") in page, key
        assert f'aria-label="More about {_escaped(label)} ({key})"' in page, key


def test_no_settings_sentence_is_copied_back_into_the_page_module():
    """The guard against the failure this ticket exists to prevent: a second home for the prose.

    Only `settings_catalog` is allowed to hold a settings description. A dictionary of help strings
    reappearing in `admin/web.py` — or the labels reappearing in `settings_runtime` — means a page
    edit and a reference edit can now disagree, which is what comment 8096 chose the extraction to
    avoid. The check is on the source text rather than on attributes because the failure mode is a
    future edit adding a local copy, not a rename.
    """
    web_source = (REPO / "packages/router/src/buncha_ai/admin/web.py").read_text(encoding="utf-8")
    runtime_source = (
        REPO / "packages/router/src/buncha_ai/settings_runtime.py"
    ).read_text(encoding="utf-8")

    assert not re.search(r"^[A-Z_]+_HELP: dict\[str, str\]", web_source, re.M), (
        "a help dictionary is defined in the page module again"
    )
    assert "SETTING_LABELS: dict[str, str]" not in runtime_source, (
        "labels belong to the catalogue, which the reference reads too"
    )
    assert web_source.count("settings_catalog.") > 5, "the page stopped reading the catalogue"
    for text in settings_catalog.SETTING_MEANINGS.values():
        assert text[:60] not in web_source, "a meaning line was copied into the page module"


def test_the_advanced_tier_is_membership_only():
    """#251's rule, restated against the catalogue: a demoted key keeps its label and meaning.

    The tier decides where a control renders. It must not decide what a key is called or what is
    said about it, because the reference prints every key in one table and a demoted key cannot lose
    its description there.
    """
    assert set(settings_catalog.ADVANCED_KEYS) <= set(RUNTIME_SETTINGS)
    assert len(settings_catalog.ADVANCED_KEYS) < len(RUNTIME_SETTINGS), (
        "the whole registry cannot be demoted — the default page would hold nothing"
    )
    for key in settings_catalog.ADVANCED_KEYS:
        assert settings_catalog.SETTING_MEANINGS[key] and settings_catalog.SETTING_LABELS[key]
        # Each demoted key is claimed by a card, so it cannot fall through to the "Other" fail-safe.
        claimed = {k for _n, _t, _b, ks in settings_catalog.ROUTING_GROUPS for k in ks}
        claimed |= set(settings_catalog.NOTIFY_ADVANCED_GROUP[3])
        assert key in claimed, f"{key} is demoted but belongs to no card"


_TRACKER_REF = re.compile(r"(?<!&)#\d{2,}")


def test_the_catalogues_prose_never_quotes_the_issue_tracker():
    r"""#488's rule, applied to the second copy source.

    The catalogue's sentences are a reader's tooltips (`data-tip` on every field) and the Notes column
    of `docs/settings.md`, so a `#292` in one of them reads as a version number or a broken character.
    The template guard in `tests/test_ui_locale.py` covers the corpus, but it works off *extracted*
    message ids and this module's copy is not extracted, so nothing else would notice a reference
    arriving here.

    Docstrings and `#` comments are exempt and keep their references — they are where the ticket history
    of a setting's wording belongs, and no reader renders them. That exemption is why this walks the
    syntax tree rather than the file's text: in Python the character being looked for is also the
    character that starts a comment.
    """
    source = (REPO / "packages" / "router" / "src" / "buncha_ai" / "settings_catalog.py")
    tree = ast.parse(source.read_text(encoding="utf-8"))

    doc_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                doc = body[0].value
                if isinstance(doc.value, str):
                    doc_lines.update(range(doc.lineno, (doc.end_lineno or doc.lineno) + 1))

    offenders = [
        f":{node.lineno}  {node.value[:90]}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and node.lineno not in doc_lines and _TRACKER_REF.search(node.value)
    ]
    assert offenders == [], (
        "settings copy quotes the issue tracker to a reader (#488):\n  " + "\n  ".join(offenders)
    )
