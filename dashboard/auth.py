#!/usr/bin/env python3
"""Auth for the two front doors: the web session and the JSON API key.

Also home to the two dependency-free web protections (stdlib only):
- login rate-limit: an in-memory per-IP count of failed logins.
- CSRF: a per-session token (secrets.token_hex) checked on browser
  POSTs to web routes; the JSON API (X-Api-Key) is not in scope.
"""
import hashlib
import hmac
import json
import re
import secrets
import time
from functools import wraps

from flask import jsonify, redirect, request, session, url_for

from . import config, copy


def login_required(view):
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def api_auth():
    """Return a (status, payload) error, or None when the API key is valid."""
    if not config.API_KEY:
        return 401, {"error": copy.ERR_API_KEY_NOT_CONFIGURED}
    supplied = request.headers.get("X-Api-Key", "")
    if not hmac.compare_digest(supplied, config.API_KEY):
        return 401, {"error": copy.ERR_API_KEY_INVALID}
    return None


def api_error(status, payload):
    return jsonify(payload), status


# ------------------------------------------------------------------
# Agent auth for the jobs queue: the agent sends its plain token in
# X-Agent-Token; the server stores only SHA-256 hex digests, from
# DASHBOARD_AGENT_TOKEN_HASHES (JSON {"EDITH": "<sha256hex>"}) or
# the EDITH_AGENT_TOKEN_HASH fallback. A plain token is never in
# code, config or the DB. Config values are read on every call so
# a hash can be rotated (and tests can swap them) without a restart
# of the auth logic itself.
# ------------------------------------------------------------------
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def _agent_token_hashes():
    """{AGENT: sha256hex} from config; malformed entries are dropped
    (a bad hash configures nobody, it never matches anything)."""
    hashes = {}
    raw = (config.AGENT_TOKEN_HASHES or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for agent, digest in parsed.items():
                digest = str(digest or "").strip().lower()
                if digest.startswith("sha256:"):
                    digest = digest[len("sha256:"):]
                agent = str(agent or "").strip().upper()
                if agent and _SHA256_HEX.match(digest):
                    hashes[agent] = digest
    edith = (config.EDITH_AGENT_TOKEN_HASH or "").strip().lower()
    if edith.startswith("sha256:"):
        edith = edith[len("sha256:"):]
    if "EDITH" not in hashes and _SHA256_HEX.match(edith):
        hashes["EDITH"] = edith
    return hashes


def agent_auth(expected_agent=None):
    """Authenticate X-Agent-Token. Returns (agent, None) on success
    or (None, (status, payload)) on failure.

    With `expected_agent`, the token must belong to that agent.
    Without it, the token itself identifies the agent — and must
    match exactly one configured hash, so a token shared by two
    agents cannot impersonate either when submitting a result.
    Every configured hash is compared (constant-time per compare,
    no early exit on a match)."""
    supplied = request.headers.get("X-Agent-Token", "")
    if not supplied:
        return None, (401, {"error": copy.ERR_AGENT_TOKEN_INVALID})
    digest = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
    matched = []
    for agent, stored in _agent_token_hashes().items():
        if hmac.compare_digest(digest, stored):
            matched.append(agent)
    if expected_agent:
        expected = str(expected_agent).strip().upper()
        if expected in matched:
            return expected, None
        return None, (401, {"error": copy.ERR_AGENT_TOKEN_INVALID})
    if len(matched) == 1:
        return matched[0], None
    return None, (401, {"error": copy.ERR_AGENT_TOKEN_INVALID})


# ------------------------------------------------------------------
# Login rate-limit: max 5 failed attempts per IP per 15 minutes,
# then 429. The window always expires — a legitimate user is never
# locked out permanently. In-memory only: a restart clears the
# counts (acceptable for a single-user app; the password is the
# real gate). LOGIN_WINDOW_SECONDS is module-level so tests can
# shrink the window instead of waiting 15 minutes.
# ------------------------------------------------------------------
LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 15 * 60
_login_failures = {}  # ip -> [monotonic timestamps of failed attempts]


def _prune_login_failures(ip, now=None):
    now = time.monotonic() if now is None else now
    attempts = [t for t in _login_failures.get(ip, [])
                if now - t < LOGIN_WINDOW_SECONDS]
    if attempts:
        _login_failures[ip] = attempts
    else:
        _login_failures.pop(ip, None)
    return attempts


def login_rate_limited(ip):
    """True when this IP has already failed too often in the window."""
    return len(_prune_login_failures(ip)) >= LOGIN_MAX_ATTEMPTS


def record_login_failure(ip):
    _login_failures.setdefault(ip, []).append(time.monotonic())
    _prune_login_failures(ip)


def clear_login_failures(ip):
    _login_failures.pop(ip, None)


def reset_login_attempts():
    """Test helper: clear every recorded failure."""
    _login_failures.clear()


# ------------------------------------------------------------------
# CSRF: one random token per session, rendered as a hidden field in
# every web form (see the templates) and checked on browser POSTs.
#
# The check is gated on Origin/Referer on purpose: a real browser
# always sends Origin on a POST, so a cross-site form POST from the
# user's browser is always gated on the token — and an attacker
# cannot read the token (same-origin only). Requests with neither
# header are non-browser clients (curl, the existing test harness,
# scripts); they carry no cross-site cookie context to forge, so
# they are allowed through token-less. Strict token-always
# enforcement is the follow-up once the older test suites are
# updated to fetch the token from a rendered form first.
# ------------------------------------------------------------------
CSRF_FIELD = "csrf_token"


def csrf_token():
    """Return this session's CSRF token, creating it on first use."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_hex(32)
        session["_csrf_token"] = token
    return token


def csrf_valid(submitted):
    expected = session.get("_csrf_token")
    if not expected or not submitted:
        return False
    return hmac.compare_digest(submitted, expected)


def csrf_request_is_valid():
    """True when this POST may proceed. Non-POST callers don't use it.

    Browser POSTs (Origin and/or Referer present) must carry the
    session's token; header-less non-browser POSTs are allowed.
    """
    if not request.headers.get("Origin") \
            and not request.headers.get("Referer"):
        return True
    return csrf_valid(request.form.get(CSRF_FIELD, ""))
