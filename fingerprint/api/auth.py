"""Who may call the API.

With ``AUDIOFP_API_KEY`` set, every request under ``/api/v1`` has to carry a key, either as ``X-API-Key: <key>``
or as ``Authorization: Bearer <key>``. The health probe and the OpenAPI document stay public. The optional
``AUDIOFP_SEARCH_KEY`` may search and read, and nothing else. Comparisons are constant-time.

A browser can't put headers on ``<audio src=...>``, so the audio endpoint also accepts a stream token in
``?token=``. The token comes from ``GET /api/v1/tracks/<id>/stream-token``, is HMAC-signed with the API key,
expires after :data:`STREAM_TOKEN_TTL` seconds and only works for that one track. If it ends up in a proxy log
or the browser history it is useless soon after and never exposes the key itself.

Without a key the server is meant for one person on one machine, and the danger is the other tabs in that
person's browser. Two checks deal with those. The Host header has to be a local name or an IP address, so a
website can't point its own domain at this server and then read the answers (DNS rebinding). And a request that
changes something must not come from another website's page (cross-site request forgery). With a key neither
attack works, because a foreign page doesn't have the key.

If you need more than two shared keys (per-user keys, SSO, rate limits), put a reverse proxy or an API gateway
in front. See ``docs/DEPLOYMENT.md``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import time
from urllib.parse import urlsplit

from flask import Request

from ..config import Settings
from ..utils.exceptions import AuthenticationError, ForbiddenError

ADMIN = "admin"
SEARCH_ONLY = "search"

PUBLIC_PATHS = frozenset({"/api/v1/health", "/api/v1/openapi.json"})
LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})  # health checks on the machine itself use these
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# GET /api/v1/tracks/<track_id>/audio  or  .../play  (and the deprecated /songs alias)
STREAM_PATH = re.compile(r"^/api/v1/(?:tracks|songs)/([^/]+)/(?:audio|play)$")
STREAM_TOKEN_TTL = 3600  # seconds


def extract_key(request: Request) -> str | None:
    header = request.headers.get("X-API-Key")
    if header:
        return header.strip()
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def _signature(api_key: str, track_id: str, expires: int) -> str:
    message = f"{track_id}:{expires}".encode()
    return hmac.new(api_key.encode("utf-8"), message, hashlib.sha256).hexdigest()[:40]


def make_stream_token(api_key: str, track_id: str, ttl: int = STREAM_TOKEN_TTL) -> tuple[str, int]:
    """Return ``(token, expires_at)`` for streaming *track_id*."""
    expires = int(time.time()) + int(ttl)
    raw = f"{expires}.{_signature(api_key, track_id, expires)}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("="), expires


def verify_stream_token(api_key: str, track_id: str, token: str) -> bool:
    try:
        padded = token + "=" * (-len(token) % 4)
        expires_str, sig = base64.urlsafe_b64decode(padded.encode()).decode().split(".", 1)
        expires = int(expires_str)
    except ValueError:  # includes the Unicode and base64 errors
        return False
    if expires < time.time():
        return False
    return hmac.compare_digest(sig.encode(), _signature(api_key, track_id, expires).encode())


def _same(supplied: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


# ---------------------------------------------------------------------------
# browsers
# ---------------------------------------------------------------------------


def _hostname(host: str) -> str:
    """``example.com:5000`` -> ``example.com``, ``[::1]:5000`` -> ``::1``."""
    try:
        return (urlsplit(f"//{host}").hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def _is_local_name(name: str) -> bool:
    """Names that a stranger can't register: localhost, IP addresses, single labels and .local names."""
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return bool(name) and ("." not in name or name.endswith((".local", ".localhost", ".internal")))


def check_host(request: Request, settings: Settings) -> None:
    name = _hostname(request.host)
    allowed = [h.lower() for h in settings.allowed_hosts]
    if "*" in allowed or name in allowed or name in LOOPBACK_NAMES:
        return
    if not allowed and (settings.api_key or _is_local_name(name)):
        return
    raise ForbiddenError(
        "This server doesn't answer to that host name. Add it to AUDIOFP_ALLOWED_HOSTS if it is yours.",
        code="host_not_allowed",
        details={"host": name[:200]},
    )


def _check_not_cross_site(request: Request, settings: Settings) -> None:
    origin = request.headers.get("Origin")
    if origin:
        if urlsplit(origin).netloc.lower() == request.host.lower() or origin in settings.cors_origins or "*" in settings.cors_origins:
            return
    elif request.headers.get("Sec-Fetch-Site", "none") in ("none", "same-origin"):
        return  # not a browser, or our own page
    raise ForbiddenError(
        "This request comes from another website. If that site is yours, add its origin to AUDIOFP_CORS_ORIGINS. "
        "Behind a reverse proxy, AUDIOFP_TRUST_PROXY=true may be missing.",
        code="cross_site_request",
        details={"origin": (origin or "")[:200]},
    )


# ---------------------------------------------------------------------------
# the check itself
# ---------------------------------------------------------------------------


def check_request(request: Request, settings: Settings) -> str:
    """Return the role of the caller, or raise if *request* is not allowed."""
    if request.method == "OPTIONS":
        return SEARCH_ONLY
    if not settings.api_key:
        if request.method not in READ_METHODS:
            _check_not_cross_site(request, settings)
        return ADMIN
    if request.path in PUBLIC_PATHS:
        return SEARCH_ONLY
    supplied = extract_key(request)
    if supplied is None and request.method in READ_METHODS:
        match = STREAM_PATH.match(request.path)
        token = request.args.get("token")
        if match and token:
            if verify_stream_token(settings.api_key, match.group(1), token):
                return SEARCH_ONLY
            raise AuthenticationError("The stream token is invalid or has expired. Request a new one from /stream-token.")
    if not supplied:
        raise AuthenticationError(
            "This server requires an API key. Send it as the X-API-Key header or as 'Authorization: Bearer <key>'.",
            details={"hint": "The key is the value of AUDIOFP_API_KEY on the server."},
        )
    if _same(supplied, settings.api_key):
        return ADMIN
    if _same(supplied, settings.search_key):
        if request.method in READ_METHODS or request.path.rstrip("/") == "/api/v1/search":
            return SEARCH_ONLY
        raise ForbiddenError("This key may only search and read.", code="search_key_only")
    raise AuthenticationError("Invalid API key.")
