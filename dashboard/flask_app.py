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
from .db import close_db

app = Flask(__name__, template_folder=os.path.join(config.ROOT, "templates"))
app.secret_key = os.environ.get("DASHBOARD_SECRET_KEY") or os.urandom(32).hex()
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32 MB per upload batch
if not os.environ.get("DASHBOARD_SECRET_KEY"):
    print("WARNING: DASHBOARD_SECRET_KEY not set — sessions reset on restart.",
          file=sys.stderr)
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
    `donut_colors`, so template text is data from copy.py, not code."""
    return {"copy": copy.TEMPLATE, "donut_colors": config.DONUT_COLORS}
