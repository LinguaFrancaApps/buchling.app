"""Authentication + authorization for Buchling.

Two tiers, because the app is publicly reachable (via a reverse proxy) and
chapter generation spends Claude subscription tokens:

1. **Authentication (login to read).** Everyone must sign in. In production that
   is **GitHub OAuth** (set ``GITHUB_CLIENT_ID`` / ``GITHUB_CLIENT_SECRET``): any
   GitHub user who completes the flow gets a signed ``buchling`` cookie carrying
   their GitHub login, and may read existing stories and practice. When GitHub is
   not configured we fall back to a single shared password (``BUCHLING_PASSWORD``)
   for the ``BUCHLING_ALLOWED_EMAIL`` account -- handy for local/dev.

2. **Authorization (allowlist to generate).** Only GitHub logins listed in
   ``BUCHLING_ALLOWLIST`` may hit token-spending endpoints (create story, next
   chapter, on-demand translation). The allowlist is read live from the
   environment on every request, so adding someone doesn't require them to log in
   again. In password/dev mode the single account can do everything.

Everything uses the stdlib (urllib + itsdangerous, already a Flask dep) so the
container needs no extra packages.
"""

import hmac
import http.cookiejar
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

from itsdangerous import BadSignature, URLSafeTimedSerializer

log = logging.getLogger("wordguess.reader.auth")

COOKIE_NAME = "buchling"
COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
_SALT = "buchling-auth-v1"
_STATE_SALT = "buchling-oauth-state-v1"
_STATE_MAX_AGE = 600  # 10 min to complete the OAuth round-trip

GITHUB_AUTHORIZE = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN = "https://github.com/login/oauth/access_token"
GITHUB_USER = "https://api.github.com/user"

OL_BASE = os.environ.get("OPENLIBRARY_BASE_URL", "https://openlibrary.org").rstrip("/")
ALLOWED_EMAIL = os.environ.get(
    "BUCHLING_ALLOWED_EMAIL", "michael.karpeles@gmail.com"
).strip().lower()


# --------------------------------------------------------------------------- #
# Modes
# --------------------------------------------------------------------------- #

def gate_disabled() -> bool:
    """True only when BUCHLING_SKIP_AUTH is set -- for the offline test suites.
    Never set this in production."""
    return bool(os.environ.get("BUCHLING_SKIP_AUTH"))


def _gh_client_id() -> str:
    return (os.environ.get("BUCHLING_GITHUB_OAUTH_CLIENT")
            or os.environ.get("GITHUB_CLIENT_ID") or "")


def _gh_client_secret() -> str:
    return (os.environ.get("BUCHLING_GITHUB_OAUTH_SECRET")
            or os.environ.get("GITHUB_CLIENT_SECRET") or "")


def github_enabled() -> bool:
    """True when GitHub OAuth is configured (the production login path)."""
    return bool(_gh_client_id() and _gh_client_secret())


def allowlist() -> set[str]:
    """GitHub logins permitted to spend tokens, lowercased. From BUCHLING_ALLOWLIST
    (comma- or space-separated)."""
    raw = os.environ.get("BUCHLING_ALLOWLIST", "")
    return {p.strip().lower() for p in raw.replace(",", " ").split() if p.strip()}


def can_spend(identity: str | None) -> bool:
    """Whether ``identity`` may run token-spending actions (generation/translation).

    In password/dev mode (GitHub off) the single signed-in account can do
    everything. In GitHub mode, only logins on the allowlist may.
    """
    if not github_enabled():
        return bool(identity)
    return bool(identity) and identity.strip().lower() in allowlist()


# --------------------------------------------------------------------------- #
# Signed cookie
# --------------------------------------------------------------------------- #

def _serializer(secret: str, salt: str = _SALT) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret, salt=salt)


def issue_cookie_value(secret: str, identity: str) -> str:
    """A signed, tamper-proof cookie payload for an authenticated identity
    (a GitHub login in production, the allowed email in password/dev mode)."""
    return _serializer(secret).dumps({"u": (identity or "").strip().lower()})


def verify_cookie_value(secret: str, value: str):
    """Return the signed-in identity if the cookie is valid, else None.

    In GitHub mode any validly-signed cookie is accepted (we only ever sign one
    after a successful OAuth login). In password/dev mode the identity is pinned
    to the allowed account.
    """
    if not value:
        return None
    try:
        data = _serializer(secret).loads(value, max_age=COOKIE_MAX_AGE)
    except (BadSignature, Exception):  # noqa: BLE001 -- any decode failure = not authed
        return None
    identity = str((data or {}).get("u") or (data or {}).get("email") or "").strip().lower()
    if not identity:
        return None
    if github_enabled():
        return identity
    return identity if identity == ALLOWED_EMAIL else None


# --------------------------------------------------------------------------- #
# GitHub OAuth
# --------------------------------------------------------------------------- #

def github_authorize_url(secret: str, redirect_uri: str, next_url: str) -> str:
    """Build the GitHub authorize URL with a signed ``state`` carrying ``next``."""
    state = _serializer(secret, _STATE_SALT).dumps({"next": next_url or "/"})
    params = {
        "client_id": _gh_client_id(),
        "redirect_uri": redirect_uri,
        "scope": "read:user",
        "state": state,
        "allow_signup": "false",
    }
    return GITHUB_AUTHORIZE + "?" + urllib.parse.urlencode(params)


def verify_oauth_state(secret: str, state: str) -> str | None:
    """Return the ``next`` URL from a valid, unexpired OAuth state, else None."""
    if not state:
        return None
    try:
        data = _serializer(secret, _STATE_SALT).loads(state, max_age=_STATE_MAX_AGE)
    except (BadSignature, Exception):  # noqa: BLE001
        return None
    return str((data or {}).get("next") or "/")


def github_exchange_code(redirect_uri: str, code: str) -> str | None:
    """Exchange an OAuth ``code`` for the user's GitHub login, or None on failure.

    Posts to GitHub's token endpoint, then reads ``/user``. Uses the stdlib so no
    extra dependency; never raises -- a failure just means "not authenticated".
    """
    if not code:
        return None
    try:
        token = _github_post_json(GITHUB_TOKEN, {
            "client_id": _gh_client_id(),
            "client_secret": _gh_client_secret(),
            "code": code,
            "redirect_uri": redirect_uri,
        }).get("access_token")
        if not token:
            return None
        user = _github_get_json(GITHUB_USER, token)
        login = str(user.get("login") or "").strip()
        return login or None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        log.warning("GitHub OAuth exchange failed: %s", e)
        return None


def _github_post_json(url: str, form: dict) -> dict:
    body = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Accept": "application/json", "User-Agent": "buchling"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode() or "{}")


def _github_get_json(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url, method="GET",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "buchling",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode() or "{}")


# --------------------------------------------------------------------------- #
# Password / OpenLibrary fallback (local & dev)
# --------------------------------------------------------------------------- #

def authenticate(email: str, password: str) -> bool:
    """Verify a password login against the allowed account (dev/local path).

    Used only when GitHub OAuth is not configured. When ``BUCHLING_PASSWORD`` is
    set, that single shared password is accepted; otherwise we verify against
    OpenLibrary. Either way the email must be the allowed one.
    """
    if (email or "").strip().lower() != ALLOWED_EMAIL:
        return False
    static = os.environ.get("BUCHLING_PASSWORD", "")
    if static:
        return bool(password) and hmac.compare_digest(password, static)
    return authenticate_openlibrary(email, password)


def authenticate_openlibrary(email: str, password: str) -> bool:
    """True iff `email` is the allowed account AND OpenLibrary accepts its password."""
    email = (email or "").strip()
    if email.lower() != ALLOWED_EMAIL or not password:
        return False

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    body = urllib.parse.urlencode({"username": email, "password": password}).encode()
    req = urllib.request.Request(
        OL_BASE + "/account/login",
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "buchling-auth",
        },
        method="POST",
    )
    try:
        opener.open(req, timeout=20)
    except urllib.error.HTTPError:
        pass  # a failed login may be a 4xx; the cookie check below is the verdict
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        log.warning("OpenLibrary login request failed: %s", e)
        return False

    return any(c.name == "ol_session" and c.value for c in jar)
