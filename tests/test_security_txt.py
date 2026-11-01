"""#281 commit 4: `/.well-known/security.txt`, and the one setting that decides whether it exists.

RFC 8252 gives a deployment one well-known path to say "report a vulnerability here". The router had
nothing at that path, so a reporter had no stated channel and a scanner got a 404 like any other. The
file is **public and unauthenticated** — the same surface `/healthz` and the docs pages occupy — so the
only thing it can carry is what an operator chose to publish. That is the whole design:

* the default is blank and blank answers **404**, exactly like any other unknown path. A deployment with
  no stated contact says nothing rather than inventing a contact nobody reads;
* the one field, `security_contact`, is validated on the write, not at the render: `mailto:` or
  `https://`, and nothing else. `http://` is refused outright, because a disclosure report usually
  arrives with a working proof of an unpatched flaw and plain HTTP carries it unencrypted — the same
  transport #284 warns an operator about on the Servers page;
* it is runtime-editable, because the person who reads a disclosure mailbox changes more often than the
  deployment does, and because retiring a contact has to be something the operator can do from the page.

Three halves are pinned here: the app's responses (404 when blank, the file when set, headers either
way), the validation on both write paths (the boot through pydantic, the Settings page and the config
API through `settings_runtime._coerce`), and `secprobe` (#195) — which had this path in its battery
expecting a 404 and now has to allow a legitimate 200 without letting *any* 200 through.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import re
import sys
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from llm_router.config import Settings, normalize_security_contact
from llm_router.main import SECURITY_TXT_PATH, app, security_txt_body
from llm_router.security_headers import CSP_STRICT
from llm_router.settings_runtime import (
    clear_runtime_setting,
    get_runtime_overrides,
    set_runtime_setting,
)

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.loadtest.secprobe import _is_security_txt, classify  # noqa: E402

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303


def _contact(value: str) -> None:
    """Publish `value` as the runtime override, the way the Settings page and the API write it."""
    asyncio.run(set_runtime_setting("security_contact", value))


def _unpublish() -> None:
    asyncio.run(clear_runtime_setting("security_contact"))


def _published(value: str):
    """GET the path with `value` published, then put the deployment back as the suite found it.

    The clearing is in the `finally` because `conftest` shares one database across the suite: a
    leftover `Setting` row here would publish an operator's address on every later run, and it would
    show as an override on the Settings page tests that assert their own rows.
    """
    with TestClient(app) as c:
        _contact(value)
        try:
            return c.get(SECURITY_TXT_PATH)
        finally:
            _unpublish()


# --------------------------------------------------------------------------- what the path answers
def test_no_contact_publishes_nothing():
    """Blank is the default, and the default says nothing.

    Compared with an unknown path on purpose: "this deployment publishes no contact" must not be
    distinguishable from "there is nothing at this path", or the file advertises that the router is
    here and configured, which is the only thing a stranger gains from a blank setting.
    """
    _unpublish()
    with TestClient(app) as c:
        blank = c.get(SECURITY_TXT_PATH)
        unknown = c.get("/no-such-path-at-all")
    assert blank.status_code == 404
    assert "contact" not in blank.text.lower()
    assert (blank.status_code, blank.text) == (unknown.status_code, unknown.text)


def test_a_mailto_contact_is_published_the_way_rfc_8252_reads_it():
    resp = _published("mailto:security@example.org")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    lines = [line for line in resp.text.splitlines() if line.strip()]
    assert lines[0] == "Contact: mailto:security@example.org", resp.text
    assert len(lines) == 2, "the file is Contact and Expires, and nothing invented"
    assert lines[1].startswith("Expires: ")


def test_an_https_contact_is_published_verbatim():
    resp = _published("https://example.org/security/report")
    assert resp.status_code == 200
    assert resp.text.splitlines()[0] == "Contact: https://example.org/security/report"


def test_the_expiry_is_a_year_out_and_still_in_the_future():
    """`Expires:` is recomputed per response, so the file cannot go quietly stale.

    Nothing in this router maintains a contact expiry. A date nobody maintains keeps asserting that a
    contact is live after it has passed, which is worse than no date; a rolling year means the line
    reads "still current as of now", and the operator's real expiry lever is blanking the setting, which
    takes the path back down to a 404.
    """
    resp = _published("mailto:security@example.org")
    stamp = resp.text.splitlines()[1].partition(": ")[2].strip()
    assert ISO_UTC.match(stamp), f"Expires must be RFC 8252's YYYY-MM-DDThh:mm:ssZ, got {stamp!r}"
    expires = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    now = datetime.now(UTC)
    assert expires > now
    assert timedelta(days=364) < expires - now < timedelta(days=367)


def test_the_body_is_the_two_lines_and_nothing_else():
    """The file is `Contact:` then `Expires:`. Pinned byte for byte, because parsers read it literally.

    RFC 8252 also allows `Acknowledgements`, `Policy`, `For-Bots` and `Preferred-Languages`. Each would
    be a second setting to keep true, and a file promising a bounty programme or a safe-harbour policy
    this deployment does not offer is a false claim in a security file — which is why they are absent
    rather than defaulted.
    """
    assert security_txt_body("mailto:sec@example.org", datetime(2026, 11, 1, 12, 0, tzinfo=UTC)) == (
        "Contact: mailto:sec@example.org\nExpires: 2027-11-01T12:00:00Z\n")


def test_the_file_is_public_and_carries_the_hardening_headers():
    """No credential is needed to read it, so the browser-facing controls (#281 commit 1) still apply.

    The strict policy rather than the docs exemption: this is a page the router authors, so nothing here
    gets `'unsafe-inline'` or a CDN grant.
    """
    resp = _published("mailto:security@example.org")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "same-origin"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["content-security-policy"] == CSP_STRICT


def test_a_blank_override_retires_the_file():
    """Publishing nothing is itself a value an operator can set, over an environment value.

    If blank were refused, the only way to take a stale contact down would be a restart with a different
    environment — and a contact that outlives the person who reads it is the failure this file creates.
    """
    with TestClient(app) as c:
        _contact("mailto:someone@example.org")
        assert c.get(SECURITY_TXT_PATH).status_code == 200
        _contact("")
        try:
            assert c.get(SECURITY_TXT_PATH).status_code == 404
            assert asyncio.run(get_runtime_overrides())["security_contact"] == ""
        finally:
            _unpublish()


# --------------------------------------------------------------------------- what is accepted
@pytest.mark.parametrize("value, expected", [
    ("mailto:security@example.org", "mailto:security@example.org"),
    ("  mailto:security@example.org  ", "mailto:security@example.org"),
    ("mailto:Security@Example.org", "mailto:Security@Example.org"),
    ("https://example.org/security", "https://example.org/security"),
    ("HTTPS://example.org/security/report", "https://example.org/security/report"),
    ("", ""),
    ("   ", ""),
])
def test_a_contact_that_can_be_acted_on_is_accepted(value: str, expected: str) -> None:
    assert normalize_security_contact(value) == expected


@pytest.mark.parametrize("value", [
    "security at example.org",              # prose nobody can follow
    "security@example.org",                 # an address without a scheme is not a contact line
    "http://example.org/report",            # the report would travel unencrypted
    "ftp://example.org/report",             # not a shape RFC 8252 names
    "mailto:",                              # a scheme with nothing after it
    "mailto:two@example.org other@example.org",
    "mailto:no-address",
    "https://",                             # a scheme with no host
    "https://localhost:8080/form",          # a form on this machine is not a public contact
])
def test_a_contact_nobody_can_act_on_is_refused(value: str) -> None:
    with pytest.raises(ValueError):
        normalize_security_contact(value)


def test_the_environment_refuses_a_bad_contact_at_the_boot():
    """A bad `LLM_ROUTER_SECURITY_CONTACT` fails the boot and names the key.

    pydantic-settings ignores an unknown variable silently (`docs/deployment.md` says so plainly), so an
    operator who misspells a *known* variable's value must hear about it at startup rather than find a
    404 where they meant to publish a contact.
    """
    with pytest.raises(ValidationError) as exc:
        Settings(security_contact="http://example.org/report")
    assert "security_contact" in str(exc.value)


def test_the_runtime_write_refuses_and_changes_nothing():
    """The Settings page and `PUT /settings` refuse the same shapes, as a refusal, not a published file."""
    for bad in ("http://example.org/report", "security at example.org", "mailto:"):
        with pytest.raises(ValueError):
            asyncio.run(set_runtime_setting("security_contact", bad))
    assert asyncio.run(get_runtime_overrides()).get("security_contact") is None
    with TestClient(app) as c:
        assert c.get(SECURITY_TXT_PATH).status_code == 404


# --------------------------------------------------------------------------- the Settings page
def test_the_settings_page_has_a_disclosure_card_that_says_what_is_published():
    """The field has its own card because the decision inside it is not a formatting choice.

    A `mailto:` is an address. An `https://` URL advertises an endpoint on the operator's own
    infrastructure that any stranger can reach without signing in. That tradeoff is the operator's to
    make, so the card states it rather than leaving it to a tooltip a reader may never open.
    """
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings")
    assert page.status_code == 200
    assert "<h2>Vulnerability disclosure</h2>" in page.text
    assert 'name="security_contact"' in page.text
    assert "/.well-known/security.txt" in page.text
    for phrase in ("any stranger can reach", "unencrypted", "404"):
        assert phrase in page.text, f"the card stopped saying {phrase!r}"


def test_saving_a_contact_through_the_page_publishes_it_and_a_bad_save_moves_nothing():
    with TestClient(app) as c:
        _login(c)
        csrf = c.cookies.get("lr_csrf")
        ok = c.post("/settings", data={"csrf_token": csrf, "security_contact":
                                       "mailto:panel@example.org"},
                    follow_redirects=False)
        assert ok.status_code == 303
        assert c.get(SECURITY_TXT_PATH).text.startswith("Contact: mailto:panel@example.org")
        try:
            bad = c.post("/settings", data={"csrf_token": csrf,
                                            "security_contact": "http://example.org/form"},
                         follow_redirects=False)
            assert bad.status_code == 303
            flash = c.get("/settings").text
            assert "Invalid value for security_contact" in flash, flash[:400]
            # Refused as a whole document (#259): the live value is still the one that saved cleanly.
            assert c.get(SECURITY_TXT_PATH).text.startswith("Contact: mailto:panel@example.org")
        finally:
            _unpublish()


def test_the_admin_api_reports_the_key_and_refuses_a_bad_value_without_writing_it():
    with TestClient(app) as c:
        _login(c)
        effective = c.get("/admin/api/v1/settings").json()["effective"]
        assert "security_contact" in effective, "a runtime key must be listed by GET /settings"
        bad = c.put("/admin/api/v1/settings", json={"security_contact": "nope"})
        assert bad.status_code == 422
        assert c.get(SECURITY_TXT_PATH).status_code == 404
        good = c.put("/admin/api/v1/settings", json={"security_contact":
                                                     "mailto:api@example.org"})
        assert good.status_code == 200, good.text
        try:
            assert c.get(SECURITY_TXT_PATH).status_code == 200
        finally:
            _unpublish()


# --------------------------------------------------------------------------- the deployment half
def test_secprobe_allows_a_published_contact_and_still_reads_a_page_as_a_finding():
    """`/.well-known/security.txt` is the one battery path that may answer 200 (#195's list, #281).

    The path stays probed because scrapers ask for it, and because a front end answering it with a page
    of its own is the misconfiguration the pass exists to catch — so the 200 is allowed only for a body
    that is actually a disclosure file, and a HEAD's status is still the whole verdict.
    """
    headers = {"x-content-type-options": "nosniff", "referrer-policy": "same-origin",
               "x-frame-options": "DENY", "cache-control": "no-store",
               "content-security-policy": CSP_STRICT}
    ok = classify("GET", SECURITY_TXT_PATH, 200,
                  "Contact: mailto:security@example.org\nExpires: 2027-11-01T12:00:00Z\n", headers)
    assert ok.verdict == "ok", ok.detail
    assert not ok.finding
    assert classify("HEAD", SECURITY_TXT_PATH, 200, "", headers).verdict == "ok"
    assert classify("GET", SECURITY_TXT_PATH, 404, "", headers).verdict == "ok"

    page = classify("GET", SECURITY_TXT_PATH, 200, "<html><body>Directory listing</body></html>",
                    headers)
    assert page.verdict == "unexpected-200", page.detail
    assert page.finding, "a proxy serving its own page at that path must decide the exit code"


def test_the_disclosure_body_is_recognised_by_shape_not_by_path():
    assert _is_security_txt("Contact: mailto:a@b.example\nExpires: 2027-01-01T00:00:00Z\n")
    assert _is_security_txt("Contact: https://a.example/security")
    assert not _is_security_txt("")
    assert not _is_security_txt("Expires: 2027-01-01T00:00:00Z\n")  # no Contact is not a disclosure file
    assert not _is_security_txt("<html><body>Contact us</body></html>")
    assert not _is_security_txt("Contact us today!\nWe answer within 3 days.")


def test_a_leak_at_that_path_outranks_the_allowed_200():
    """The allowance is about the status, never about the body: a file served there is still a leak."""
    row = classify("GET", SECURITY_TXT_PATH, 200, "SQLite format 3\nContact: mailto:a@b.example", {})
    assert row.verdict == "config-leak"
