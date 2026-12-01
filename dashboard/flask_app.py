#!/usr/bin/env python3
"""The Flask app object: created once here, shared by the route modules.

Routes live in dashboard/routes/ and decorate this `app` at import time;
services and the DB layer never import it (they take a connection or
return data). Templates are in <repo>/templates.
"""
import os
import sys

from flask import Flask

from . import config, copy
from .auth import csrf_token
from .db import close_db

app = Flask(__name__, template_folder=os.path.join(config.ROOT, "templates"))
# DASHBOARD_SECRET_KEY is required: the old fallback (a fresh random
# secret per start) silently reset every session on restart. Fail
# loudly at startup instead — set it in .env (see .env.example).
# Verified present in the live ~/stacks/dashboard/.env on 2026-12-01.
_secret_key = os.environ.get("DASHBOARD_SECRET_KEY")
if not _secret_key:
    raise RuntimeError(
        "DASHBOARD_SECRET_KEY is not set — set it in .env "
        "(generate one with: openssl rand -hex 32). The app refuses "
        "to start without it, so sessions are never silently reset.")
app.secret_key = _secret_key
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32 MB per upload batch
# Session cookie flags. Secure is deliberately False: the dashboard is
# plain HTTP over the Tailscale tailnet only, and Secure would stop the
# browser sending the cookie at all. TLS on the tailnet is the future
# fix for sniffing; until then the tailnet is the protection.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = False
if not config.API_KEY:
    print("WARNING: DASHBOARD_API_KEY not set — API will reject every request.",
          file=sys.stderr)
if not config.PASSWORD:
    print("WARNING: DASHBOARD_PASSWORD not set — web login will reject everyone.",
          file=sys.stderr)

app.teardown_appcontext(close_db)


@app.context_processor
def _inject_copy():
    """Copy + donut colours available in every template as `copy` /
    `donut_colors`, so template text is data from copy.py, not code.
    `csrf_token` is the per-session CSRF token for web forms."""
    return {"copy": copy.TEMPLATE, "donut_colors": config.DONUT_COLORS,
            "csrf_token": csrf_token}
