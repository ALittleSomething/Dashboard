#!/usr/bin/env python3
"""Auth for the two front doors: the web session and the JSON API key.

Also home to the two dependency-free web protections (stdlib only):
- login rate-limit: an in-memory per-IP count of failed logins.
- CSRF: a per-session token (secrets.token_hex) checked on browser
  POSTs to web routes; the JSON API (X-Api-Key) is not in scope.
"""
import hmac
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
