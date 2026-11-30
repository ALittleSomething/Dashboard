#!/usr/bin/env python3
"""Agents hub + upload queue: row shaping and the hub bundle."""
import json
import sqlite3

from .. import config
from ..seeds import HUB_EDGES, HUB_NODE_POSITIONS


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


