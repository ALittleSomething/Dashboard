#!/usr/bin/env python3
"""Compatibility shim — the app now lives in the dashboard/ package.

`python app.py` still starts the server, and `import app` still exposes
`app` plus the helpers the tests use (anchor_period, budget_period_for,
budget_summary, work_summary). All routes and services live under
dashboard/ — see README.md for the layout.
"""
from dashboard import app
from dashboard import config
from dashboard.db import connect_db, get_db, init_db
from dashboard.services.finance import (
    allocation_total,
    anchor_period,
    budget_period_for,
    budget_summary,
)
from dashboard.services.work import work_summary

__all__ = [
    "app",
    "allocation_total",
    "anchor_period",
    "budget_period_for",
    "budget_summary",
    "work_summary",
    "init_db",
    "connect_db",
    "get_db",
]

if __name__ == "__main__":
    init_db()
    print(f"Dashboard starting — DB: {config.DB_PATH}  port: {config.PORT}")
    try:
        from waitress import serve
        # 8 threads: one user in the browser + FRIDAY (60 s heartbeat,
        # 5-min checks, queue work) + the 30-min Gmail sync. SQLite
        # serialises writers on one lock, so more threads would only
        # queue on the DB — 8 covers concurrent reads and slow clients
        # without pointless contention. Host/port unchanged: the
        # container binds 0.0.0.0 inside Docker, and compose publishes
        # it only on the Tailscale IP (100.86.98.93:8080).
        serve(app, host="0.0.0.0", port=config.PORT, threads=8)
    except ImportError:
        print("waitress not installed, falling back to Flask dev server",
              file=sys.stderr)
        app.run(host="0.0.0.0", port=config.PORT)
