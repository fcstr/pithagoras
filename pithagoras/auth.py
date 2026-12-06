"""Shared-password gate — port of auth.ts.

This portal can run arbitrary code on the host, so even on a Tailscale-only
network it should not be drivable by anything that happens to reach the port.
The cookie is an HMAC of an expiry stamp — no session store needed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from typing import Optional

PASSWORD = os.environ.get("PORTAL_PASSWORD", "")
SECRET = os.environ.get("PORTAL_SECRET") or secrets.token_hex(32)
COOKIE = (
    "pi_portal_sequential_auth"
    if os.environ.get("VOICE_COMPARISON") == "true" or os.environ.get("VOICE_PIPELINE_MODE") == "sequential"
    else "pi_portal_auth"
)
MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000  # 30 days

AUTH_ENABLED = len(PASSWORD) > 0

if not AUTH_ENABLED:
    print(
        "\n  WARNING: PORTAL_PASSWORD is not set — the portal is open to anyone who\n"
        "  can reach it, and it can run arbitrary commands on this machine.\n"
        "  Set PORTAL_PASSWORD (and PORTAL_SECRET to keep logins across restarts).\n"
    )


def _sign(expiry: int) -> str:
    mac = hmac.new(SECRET.encode(), str(expiry).encode(), hashlib.sha256).hexdigest()
    return f"{expiry}.{mac}"


def _verify(token: Optional[str]) -> bool:
    if not token:
        return False
    expiry_str, _, mac = token.partition(".")
    try:
        expiry = int(expiry_str)
    except ValueError:
        return False
    if expiry < time.time() * 1000:
        return False
    expected = hmac.new(SECRET.encode(), expiry_str.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, expected)


def issue_cookie_value() -> tuple[str, str, int]:
    """Returns (cookie name, cookie value, max-age seconds)."""
    return COOKIE, _sign(int(time.time() * 1000) + MAX_AGE_MS), MAX_AGE_MS // 1000


def check_password(candidate) -> bool:
    if not isinstance(candidate, str) or not AUTH_ENABLED:
        return False
    return hmac.compare_digest(candidate.encode(), PASSWORD.encode())


def is_authed(req) -> bool:
    return not AUTH_ENABLED or _verify(req.cookies.get(COOKIE))


def is_https_request(req) -> bool:
    proto = (req.headers.get("X-Forwarded-Proto") or "").lower()
    if "https" in proto:
        return True
    origin = (req.headers.get("Origin") or "").lower()
    if origin.startswith("https://"):
        return True
    referer = (req.headers.get("Referer") or "").lower()
    return referer.startswith("https://")


def _normalize_host(raw: str) -> str:
    host = raw.split(",")[0].strip().lower()
    if host.endswith(":443"):
        return host[:-4]
    if host.endswith(":80"):
        return host[:-3]
    return host


def _allowed_hosts(req) -> set[str]:
    import urllib.parse

    hosts: set[str] = set()
    for header in ("X-Forwarded-Host", "Host"):
        val = req.headers.get(header)
        if val:
            hosts.add(_normalize_host(val))
    for env_key in ("APP_URL", "SHARED_APP_URL"):
        val = os.environ.get(env_key, "").strip()
        if val:
            parsed = urllib.parse.urlsplit(val)
            if parsed.netloc:
                hosts.add(_normalize_host(parsed.netloc))
    return hosts


def _origin_matches_host(req) -> bool:
    """Protect cookie-authenticated state-changing requests against cross-site forgery."""
    import urllib.parse

    sec_fetch_site = (req.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        return False
    if sec_fetch_site == "same-origin":
        return True

    origin = req.headers.get("Origin")
    if not origin:
        return True

    parsed = urllib.parse.urlsplit(origin)
    origin_host = _normalize_host(parsed.netloc or "")
    if not origin_host:
        return False
    return origin_host in _allowed_hosts(req)


def require_auth(req):
    """Middleware: None to continue, a 401/403 response to short-circuit."""
    from .httpd import error_response

    if not AUTH_ENABLED:
        return None
    if not _verify(req.cookies.get(COOKIE)):
        return error_response(401, "Unauthorized")
    if req.method in ("POST", "PUT", "PATCH", "DELETE") and not _origin_matches_host(req):
        return error_response(403, "Origin mismatch")
    return None
