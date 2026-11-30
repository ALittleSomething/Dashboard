#!/usr/bin/env python3
"""Auth for the two front doors: the web session and the JSON API key."""
import hmac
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


