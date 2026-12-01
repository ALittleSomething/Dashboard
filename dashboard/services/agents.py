#!/usr/bin/env python3
"""Agents hub + upload queue: row shaping and the hub bundle."""
import json
import sqlite3
from datetime import datetime, timedelta

from .. import config
from ..db import get_setting
from ..seeds import HUB_EDGES, HUB_NODE_POSITIONS
from ..util import as_int

# agent_events retention (settings keys agent_events_retention_days /
# agent_events_retention_warn_days, set via PATCH /api/settings and
# defaulting to the numbers below when unset): how
# long event rows are kept before the prune drops them. Health-check
# / info rows go first; warn/alert rows are kept longer because they
# are the ones anyone would ever look back at.
RETENTION_DAYS_DEFAULT = 30
RETENTION_WARN_DAYS_DEFAULT = 90


def _retention_days(db, key, default):
    """A retention setting as a positive number of days, or the
    default when the setting is missing, blank or not a positive
    number — a typo in settings must never prune everything (0) or
    nothing at all."""
    value = as_int(get_setting(db, key))
    return value if value and value >= 1 else default


def prune_agent_events(db, retention_days=None, retention_warn_days=None,
                       now=None):
    """Delete agent_events rows older than the retention settings.

    Info rows (everything that is not warn/alert — the per-check
    health lines FRIDAY logs every few minutes) older than
    `retention_days` go; warn/alert rows older than
    `retention_warn_days` go. Both numbers come from settings when
    not passed in. Safe to run repeatedly: a second run in the same
    window deletes nothing. Returns a dict of what was pruned and
    the cutoffs used, so the caller (API / a scheduled job) can log
    it. The table is the only one with a foreseeable size problem
    (~180-290 rows/day), so this is what keeps it bounded.
    """
    now = now or datetime.now()
    if retention_days is None:
        retention_days = _retention_days(
            db, "agent_events_retention_days", RETENTION_DAYS_DEFAULT)
    if retention_warn_days is None:
        retention_warn_days = _retention_days(
            db, "agent_events_retention_warn_days",
            RETENTION_WARN_DAYS_DEFAULT)
    cutoff = (now - timedelta(days=retention_days)).strftime(
        "%Y-%m-%d %H:%M:%S")
    warn_cutoff = (now - timedelta(days=retention_warn_days)).strftime(
        "%Y-%m-%d %H:%M:%S")
    cur = db.execute(
        "DELETE FROM agent_events WHERE level NOT IN ('warn', 'alert') "
        "AND created_at < ?", (cutoff,))
    pruned_info = cur.rowcount
    cur = db.execute(
        "DELETE FROM agent_events WHERE level IN ('warn', 'alert') "
        "AND created_at < ?", (warn_cutoff,))
    pruned_warn = cur.rowcount
    db.commit()
    return {"pruned": pruned_info + pruned_warn,
            "pruned_info": pruned_info,
            "pruned_warn": pruned_warn,
            "retention_days": retention_days,
            "retention_warn_days": retention_warn_days,
            "cutoff": cutoff,
            "warn_cutoff": warn_cutoff}


def queue_item_dict(row):
    """A queue row as a dict, with files parsed and file URLs attached.

    Tolerates a DB that hasn't had migration 003 applied yet (no
    description / files / result_summary columns) — those keys just
    come back as None / [] instead of breaking the page.
    """
    d = dict(row)
    try:
        files = json.loads(d.get("files") or "[]")
        if not isinstance(files, list):
            files = []
    except (ValueError, TypeError):
        files = []
    d["files"] = [str(f) for f in files]
    d["file_urls"] = ["/" + f.lstrip("/") for f in d["files"]]
    d.setdefault("description", None)
    d.setdefault("result_summary", None)
    # claimed_at (migration 010) is what the stuck-queue sweeper
    # reads: always carry the key, None when the column is absent.
    d.setdefault("claimed_at", None)
    return d


def valid_upload_kind(value):
    """Return the kind if it is a known upload kind, else None."""
    kind = str(value or "auto").strip().lower()
    return kind if kind in config.UPLOAD_KINDS else None


def hub_data(db):
    """Agents hub bundle: roster, events, messages, tasks, gauges.

    On a DB without the agent tables (pre-migration 002/004) returns
    empty lists / zero stats instead of raising — the dashboard route
    degrades to an empty hub and the API endpoints still need the tables.
    """
    try:
        agents = [dict(r) for r in db.execute(
            "SELECT * FROM agents ORDER BY id").fetchall()]
        agent_events = [dict(r) for r in db.execute(
            "SELECT * FROM agent_events ORDER BY created_at DESC, id DESC "
            "LIMIT 20").fetchall()]
        agent_messages = [dict(r) for r in db.execute(
            "SELECT * FROM agent_messages ORDER BY created_at DESC, id DESC "
            "LIMIT 30").fetchall()]
        agent_tasks = [dict(r) for r in db.execute(
            "SELECT * FROM agent_tasks ORDER BY created_at DESC, id DESC "
            "LIMIT 20").fetchall()]
        agent_stats = {
            # FRIDAY's calm "Health check: ..." line is logged once per
            # healthy check round — counting those is counting check runs.
            "checks": db.execute(
                "SELECT COUNT(*) c FROM agent_events WHERE agent = 'FRIDAY' "
                "AND event LIKE 'Health check:%'").fetchone()["c"],
            "restarts": db.execute(
                "SELECT COUNT(*) c FROM agent_events WHERE agent = 'FRIDAY' "
                "AND event LIKE '%restarted%'").fetchone()["c"],
            "queue_done": db.execute(
                "SELECT COUNT(*) c FROM upload_queue WHERE status IN "
                "('done', 'needs_review', 'failed')").fetchone()["c"],
            "warnings": db.execute(
                "SELECT COUNT(*) c FROM agent_events WHERE level IN "
                "('warn', 'alert')").fetchone()["c"],
            "messages": db.execute(
                "SELECT COUNT(*) c FROM agent_messages").fetchone()["c"],
        }
    except sqlite3.Error:
        return {"agents": [], "agent_events": [], "agent_messages": [],
                "agent_tasks": [],
                "agent_stats": {"checks": 0, "restarts": 0, "queue_done": 0,
                                "warnings": 0, "messages": 0},
                "agent_positions": HUB_NODE_POSITIONS,
                "agent_edges": HUB_EDGES}
    return {"agents": agents, "agent_events": agent_events,
            "agent_messages": agent_messages, "agent_tasks": agent_tasks,
            "agent_stats": agent_stats,
            "agent_positions": HUB_NODE_POSITIONS,
            "agent_edges": HUB_EDGES}


