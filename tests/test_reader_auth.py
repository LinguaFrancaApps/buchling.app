"""Tests for the Buchling authentication gate.

The cookie/identity logic is tested directly; the route gate is tested with the
test bypass turned OFF so we exercise the real redirect/401 behaviour. No network
is used -- `authenticate_openlibrary` is only checked on the paths that reject
before any HTTP call (wrong email / empty password).
"""

import pytest

from reader import auth

SECRET = "test-secret"


# --------------------------------------------------------------------------- #
# Signed cookie + identity pin
# --------------------------------------------------------------------------- #

def test_cookie_roundtrip_returns_allowed_email():
    value = auth.issue_cookie_value(SECRET, auth.ALLOWED_EMAIL)
    assert auth.verify_cookie_value(SECRET, value) == auth.ALLOWED_EMAIL


def test_cookie_rejected_under_wrong_secret():
    value = auth.issue_cookie_value(SECRET, auth.ALLOWED_EMAIL)
    assert auth.verify_cookie_value("other-secret", value) is None


def test_cookie_for_other_email_is_rejected():
    # Even a validly-signed cookie for a different account must not pass the pin.
    value = auth.issue_cookie_value(SECRET, "someone.else@example.com")
    assert auth.verify_cookie_value(SECRET, value) is None


@pytest.mark.parametrize("bad", ["", "garbage", "not.a.token"])
def test_cookie_rejects_empty_or_tampered(bad):
    assert auth.verify_cookie_value(SECRET, bad) is None


def test_authenticate_static_password(monkeypatch):
    monkeypatch.setenv("BUCHLING_PASSWORD", "s3cret")
    assert auth.authenticate(auth.ALLOWED_EMAIL, "s3cret") is True
    assert auth.authenticate(auth.ALLOWED_EMAIL, "wrong") is False
    assert auth.authenticate(auth.ALLOWED_EMAIL, "") is False
    # Right password, wrong account -> still rejected.
    assert auth.authenticate("intruder@example.com", "s3cret") is False


def test_authenticate_rejects_wrong_email_without_network():
    # Short-circuits before any HTTP request.
    assert auth.authenticate_openlibrary("intruder@example.com", "pw") is False


def test_authenticate_rejects_empty_password_without_network():
    assert auth.authenticate_openlibrary(auth.ALLOWED_EMAIL, "") is False


# --------------------------------------------------------------------------- #
# GitHub mode + allowlist (authorization)
# --------------------------------------------------------------------------- #

def test_allowlist_parsing(monkeypatch):
    monkeypatch.setenv("BUCHLING_ALLOWLIST", "Alice, bob  charlie")
    assert auth.allowlist() == {"alice", "bob", "charlie"}


def test_can_spend_password_mode_allows_the_single_account(monkeypatch):
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)
    assert auth.can_spend("anyone") is True
    assert auth.can_spend(None) is False


def test_can_spend_github_mode_checks_allowlist(monkeypatch):
    monkeypatch.setenv("GITHUB_CLIENT_ID", "x")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUCHLING_ALLOWLIST", "mek")
    assert auth.can_spend("mek") is True
    assert auth.can_spend("MEK") is True          # case-insensitive
    assert auth.can_spend("stranger") is False
    assert auth.can_spend(None) is False


def test_github_mode_cookie_accepts_any_login(monkeypatch):
    monkeypatch.setenv("GITHUB_CLIENT_ID", "x")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "y")
    value = auth.issue_cookie_value(SECRET, "SomeUser")
    assert auth.verify_cookie_value(SECRET, value) == "someuser"


@pytest.fixture
def github_client(monkeypatch):
    monkeypatch.delenv("BUCHLING_SKIP_AUTH", raising=False)
    monkeypatch.setenv("GITHUB_CLIENT_ID", "x")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "y")
    monkeypatch.setenv("BUCHLING_ALLOWLIST", "mek_allowed")
    from reader import db
    db.init_db(":memory:")
    import app as appmod
    application, _ = appmod.create_app()
    application.testing = True
    secret = application.config["SECRET_KEY"]
    client = application.test_client()
    yield client, secret
    db._conn = None


def _login_as(client, secret, login):
    client.set_cookie(auth.COOKIE_NAME, auth.issue_cookie_value(secret, login))


def test_allowlisted_user_can_create_story(github_client):
    client, secret = github_client
    _login_as(client, secret, "mek_allowed")
    r = client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1", "target_chapters": 1,
    })
    assert r.status_code == 200


def test_non_allowlisted_user_cannot_create_story(github_client):
    client, secret = github_client
    _login_as(client, secret, "random_reader")
    r = client.post("/api/stories", json={
        "prompt": "x", "genre": "mystery", "level": "A1", "target_chapters": 1,
    })
    assert r.status_code == 403
    assert r.get_json()["error"] == "not_allowed"


def test_non_allowlisted_user_can_still_read(github_client):
    client, secret = github_client
    _login_as(client, secret, "random_reader")
    assert client.get("/").status_code == 200
    assert client.get("/practice").status_code == 200


# --------------------------------------------------------------------------- #
# Route gate (real behaviour, bypass OFF)
# --------------------------------------------------------------------------- #

@pytest.fixture
def gated_client(monkeypatch):
    monkeypatch.delenv("BUCHLING_SKIP_AUTH", raising=False)
    from reader import db
    db.init_db(":memory:")
    import app as appmod
    application, _ = appmod.create_app()
    application.testing = True
    yield application.test_client()
    db._conn = None


def test_pages_redirect_to_login_when_unauthenticated(gated_client):
    r = gated_client.get("/")
    assert r.status_code == 302
    assert "/login" in r.headers["Location"]


def test_login_page_is_open(gated_client):
    r = gated_client.get("/login")
    assert r.status_code == 200
    assert b"Buchling" in r.data


def test_pwa_manifest_and_sw_are_public(gated_client):
    # The browser must fetch these before the user is authenticated.
    m = gated_client.get("/manifest.webmanifest")
    assert m.status_code == 200 and b"Buchling" in m.data
    assert gated_client.get("/sw.js").status_code == 200


def test_api_returns_401_when_unauthenticated(gated_client):
    r = gated_client.post("/api/lookup", json={"lemma": "hund"})
    assert r.status_code == 401


def test_valid_cookie_grants_access(gated_client):
    import app as appmod
    secret = appmod.create_app()[0].config["SECRET_KEY"]
    gated_client.set_cookie(
        auth.COOKIE_NAME, auth.issue_cookie_value(secret, auth.ALLOWED_EMAIL)
    )
    r = gated_client.get("/")
    assert r.status_code == 200
