#!/usr/bin/env python3
"""Dashboard — self-hosted calories + finance + groceries + work tracker.

One page, eight tabs (Overview / Calories / Finance / Groceries /
Monthly / Work / Tickets / Agents / Uploads), SQLite, Flask +
Waitress. The data model, API table and deploy steps are documented
in README.md; the copy rule (generic, stable, short) in
docs/copy-audit.md.

Layout of this package:
- config.py — env vars, paths, structural constants (enums, limits).
- copy.py — ALL user-facing text the Python code emits, plus the
  static template strings (injected as `copy` in every template).
- seeds.py — fresh-database seed rows (notes come from copy.py).
- db.py — SQLite connections, per-request handle, first-run seeding.
- util.py — pure parsing / formatting helpers.
- services/ — one module per feature: finance, work, calories,
  groceries, agents. Balance and hours rules live here, nowhere else.
- routes/ — web.py (session UI) and api.py (JSON API), thin over
  the services. A new endpoint is one function here + a service
  function if it needs new logic.
- flask_app.py — the shared Flask app object the routes decorate.

No secrets in code: API key, web password and session secret come
from env vars only.
"""
from . import routes  # noqa: F401  (importing registers the routes on `app`)
from .db import connect_db, get_db, init_db
from .flask_app import app
from .services.finance import anchor_period, budget_period_for, budget_summary
from .services.work import work_summary

__all__ = [
    "app",
    "anchor_period",
    "budget_period_for",
    "budget_summary",
    "work_summary",
    "init_db",
    "connect_db",
    "get_db",
]
