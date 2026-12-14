#!/usr/bin/env python3
"""Agents UI overview: topology + live jobs aggregates.

Modular/feature-flagged (config.AGENTS_UI_ENABLED). Read-only and
sanitised: payload/result/error content is never returned, only
job metadata, counts, timestamps and quota readings. Removal:
delete this file, routes/agents_ui.py, templates/agents_ui.html,
static agents-ui.* and the two registration/link lines.
"""
import json
import sqlite3
from datetime import datetime, timezone

from .. import config
from .jobs import sweep_jobs

# Generic topology (structure, not personal data). x/y are % positions
# in the diagram; kind drives styling; job_agent links a node to the
# jobs.agent value whose activity proves it is alive.
NODES = [
    {"id": "JARVIS", "label": "JARVIS", "role": "Coordinator",
     "kind": "coordinator", "x": 50, "y": 16, "job_agent": None},
    {"id": "VPS", "label": "VPS", "role": "Control plane · queue",
     "kind": "host", "x": 22, "y": 42, "job_agent": None},
    {"id": "PC", "label": "PC", "role": "Local host",
     "kind": "host", "x": 78, "y": 42, "job_agent": None},
    {"id": "FRIDAY", "label": "FRIDAY", "role": "Server agent",
     "kind": "agent", "x": 12, "y": 72, "job_agent": "FRIDAY"},
    {"id": "FRIDAY-AG", "label": "FRIDAY-AG", "role": "Coding agent · server",
     "kind": "coder", "x": 34, "y": 72, "job_agent": "FRIDAY",
     "quota_agent": "FRIDAY"},
    {"id": "DUM-E", "label": "DUM-E", "role": "Local model",
     "kind": "model", "x": 22, "y": 92, "job_agent": "DUM-E"},
    {"id": "EDITH", "label": "EDITH", "role": "PC agent",
     "kind": "agent", "x": 66, "y": 72, "job_agent": "EDITH"},
    {"id": "EDITH-AG", "label": "EDITH-AG", "role": "Coding agent · PC",
     "kind": "coder", "x": 88, "y": 72, "job_agent": "EDITH",
     "quota_agent": "EDITH"},
    {"id": "MOBILE", "label": "Mobile", "role": "Approvals · capture",
     "kind": "device", "x": 88, "y": 16, "job_agent": None},
]
EDGES = [
    ("JARVIS", "VPS"), ("JARVIS", "PC"), ("JARVIS", "MOBILE"),
    ("VPS", "FRIDAY"), ("VPS", "FRIDAY-AG"), ("VPS", "DUM-E"),
    ("FRIDAY", "FRIDAY-AG"), ("FRIDAY", "DUM-E"),
    ("PC", "EDITH"), ("EDITH", "EDITH-AG"), ("VPS", "EDITH"),
]
# A node counts as online when its job agent claimed/reported within
# this window; running work always counts as working.
ONLINE_WINDOW_SECONDS = 15 * 60


def _parse(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None \
        else dt.astimezone(timezone.utc)


def _quota_percent(value):
    """Best-effort % remaining from a stored quota reading."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, min(100.0, float(value)))
    if isinstance(value, dict):
        for key in ("percent_remaining", "remaining_percent",
                    "percent", "remaining"):
            found = _quota_percent(value.get(key))
            if found is not None:
                return found
        for item in value.values():
            found = _quota_percent(item)
            if found is not None:
                return found
    if isinstance(value, str):
        text = value.strip().rstrip("%")
        try:
            return max(0.0, min(100.0, float(text)))
        except ValueError:
            return None
    return None


def quota_alert_level(percent):
    """Alert level for a % -remaining reading: critical <=5,
    warning <=20, notice <=50, else ok (None when unknown)."""
    if percent is None:
        return None
    for threshold, level in config.QUOTA_ALERT_THRESHOLDS:
        if percent <= threshold:
            return level
    return "ok"


def _loads(text):
    try:
        return json.loads(text) if text is not None else None
    except (ValueError, TypeError):
        return text


def overview(db, agent=None, status=None, job_type=None, limit=50):
    """Sanitised live overview. Degrades to an empty queue on a
    pre-migration-013 DB instead of breaking the page."""
    now = datetime.now(timezone.utc)
    jobs, events, counts, per_agent, quota = [], [], {}, {}, {}
    metrics, heatmap, series = {}, {}, {}
    by_agent, by_type = [], []
    try:
        sweep_jobs(db)
        for row in db.execute(
                "SELECT status, COUNT(*) c FROM jobs GROUP BY status"):
            counts[row["status"]] = row["c"]
        for row in db.execute(
                "SELECT agent, status, COUNT(*) c, MAX(claimed_at) "
                "last_claim, MAX(updated_at) last_update FROM jobs "
                "GROUP BY agent, status"):
            slot = per_agent.setdefault(row["agent"], {
                "counts": {}, "last_claim_at": None,
                "last_activity_at": None})
            slot["counts"][row["status"]] = row["c"]
            for key, col in (("last_claim_at", "last_claim"),
                             ("last_activity_at", "last_update")):
                if row[col] and (slot[key] is None
                                 or row[col] > slot[key]):
                    slot[key] = row[col]
        # Last poll proxy: latest audit event acted by the agent
        # itself (claim/report). Polls with no job leave no row, so
        # this is labelled last activity, never claimed as a poll.
        for row in db.execute(
                "SELECT actor, MAX(created_at) last_at FROM job_events "
                "WHERE actor NOT IN ('admin', 'system') GROUP BY actor"):
            slot = per_agent.setdefault(row["actor"], {
                "counts": {}, "last_claim_at": None,
                "last_activity_at": None})
            if row["last_at"] and (slot["last_activity_at"] is None
                                   or row["last_at"]
                                   > slot["last_activity_at"]):
                slot["last_activity_at"] = row["last_at"]
        for row in db.execute(
                "SELECT agent, quota_before, quota_after, "
                "quota_reset_at, updated_at FROM jobs WHERE "
                "quota_after IS NOT NULL OR quota_before IS NOT NULL "
                "OR quota_reset_at IS NOT NULL ORDER BY id DESC"):
            if row["agent"] in quota:
                continue
            reading = _loads(row["quota_after"])
            if reading is None:
                reading = _loads(row["quota_before"])
            percent = _quota_percent(reading)
            quota[row["agent"]] = {
                "percent_remaining": percent,
                "alert_level": quota_alert_level(percent),
                "reset_at": row["quota_reset_at"],
                "updated_at": row["updated_at"],
            }
        has_shots = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='job_screenshots'").fetchone() is not None
        shot_cols = (", s.status AS shot_status, "
                     "s.expires_at AS shot_expires_at"
                     if has_shots else
                     ", NULL AS shot_status, NULL AS shot_expires_at")
        shot_join = (" LEFT JOIN job_screenshots s ON s.job_id = jobs.id"
                     if has_shots else "")
        query = ("SELECT jobs.id, jobs.agent, jobs.type, jobs.status, "
                 "jobs.requires_approval, jobs.approved, jobs.priority, "
                 "jobs.attempts, jobs.claimed_by, jobs.claimed_at, "
                 "jobs.timeout_seconds, jobs.quota_reset_at, "
                 "jobs.expires_at, jobs.created_at, jobs.updated_at, "
                 "jobs.completed_at" + shot_cols +
                 " FROM jobs" + shot_join + " WHERE 1 = 1")
        params = []
        if agent:
            query += " AND jobs.agent = ?"
            params.append(str(agent).strip().upper())
        if status in config.JOB_STATUSES:
            query += " AND jobs.status = ?"
            params.append(status)
        if job_type in config.JOB_TYPES:
            query += " AND jobs.type = ?"
            params.append(job_type)
        query += " ORDER BY jobs.id DESC LIMIT ?"
        params.append(max(1, min(int(limit or 50), 200)))
        for row in db.execute(query, params):
            job = dict(row)
            job["requires_approval"] = bool(job["requires_approval"])
            job["approved"] = bool(job["approved"])
            # Screenshot expiry is visible metadata (no path/content):
            # stored files auto-delete at expires_at, row is kept.
            shot_status = job.pop("shot_status", None)
            shot_expires = job.pop("shot_expires_at", None)
            if shot_status:
                expiry = _parse(shot_expires)
                job["screenshot"] = {
                    "status": shot_status,
                    "expires_at": shot_expires,
                    "seconds_until_expiry": (
                        max(0, int((expiry - now).total_seconds()))
                        if expiry and shot_status == "stored" else None),
                }
            jobs.append(job)
        for row in db.execute(
                "SELECT e.id, e.job_id, e.event_type, e.actor, "
                "e.created_at, j.agent, j.type FROM job_events e "
                "JOIN jobs j ON j.id = e.job_id "
                "ORDER BY e.id DESC LIMIT 60"):
            events.append(dict(row))
        # Metrics / heatmap / throughput — aggregates only, no
        # payload, result or error content ever leaves here.
        row = db.execute(
            "SELECT COUNT(*) total,"
            " SUM(status='completed') done,"
            " SUM(status='failed') failed,"
            " SUM(status='completed' AND completed_at >="
            "     datetime('now','-24 hours')) done_24h,"
            " SUM(created_at >= datetime('now','-24 hours'))"
            "     created_24h FROM jobs").fetchone()
        done, failed = row["done"] or 0, row["failed"] or 0
        lat = [r[0] for r in db.execute(
            "SELECT (julianday(completed_at)-julianday(claimed_at))"
            "*86400 FROM jobs WHERE status='completed'"
            " AND claimed_at IS NOT NULL"
            " AND completed_at IS NOT NULL"
            " ORDER BY id DESC LIMIT 500") if r[0] is not None]
        lat.sort()
        def pct(q):
            return round(lat[min(len(lat)-1, int(q*len(lat)))], 1) \
                if lat else None
        metrics = {
            "total": row["total"] or 0,
            "success_rate": round(100*done/(done+failed), 1)
                if done+failed else None,
            "completed_24h": row["done_24h"] or 0,
            "created_24h": row["created_24h"] or 0,
            "throughput_per_hour": round((row["done_24h"] or 0)/24, 2),
            "latency_p50_s": pct(.5), "latency_p95_s": pct(.95),
            "latency_samples": len(lat)}
        cells = [[0]*24 for _ in range(7)]
        for r in db.execute(
                "SELECT CAST(strftime('%w', created_at) AS INT) dow,"
                " CAST(strftime('%H', created_at) AS INT) hr,"
                " COUNT(*) c FROM jobs"
                " WHERE created_at >= datetime('now','-28 days')"
                " GROUP BY dow, hr"):
            cells[r["dow"]][r["hr"]] = r["c"]
        heatmap = {"cells": cells,
                   "max": max([max(r) for r in cells] + [0]),
                   "window_days": 28, "timezone": "UTC"}
        def hourly(col, extra=""):
            vals = [0]*24
            for r in db.execute(
                    f"SELECT CAST(strftime('%H', {col}) AS INT) hr,"
                    f" COUNT(*) c FROM jobs WHERE {col} >="
                    f" datetime('now','-24 hours') {extra}"
                    " GROUP BY hr"):
                vals[r["hr"]] = r["c"]
            return vals
        series = {"created": hourly("created_at"),
                  "completed": hourly("completed_at",
                                      "AND status='completed'"),
                  "failed": hourly("updated_at",
                                   "AND status='failed'")}
        by_agent = [dict(r) for r in db.execute(
            "SELECT agent, COUNT(*) total,"
            " SUM(status='running') running,"
            " SUM(status='completed') completed,"
            " SUM(status='failed') failed FROM jobs"
            " GROUP BY agent ORDER BY total DESC")]
        by_type = [dict(r) for r in db.execute(
            "SELECT type, COUNT(*) total,"
            " SUM(status='completed') completed,"
            " SUM(status='failed') failed FROM jobs"
            " GROUP BY type ORDER BY total DESC")]
    except sqlite3.Error:
        pass

    def node_status(node):
        if node["id"] in ("JARVIS", "VPS"):
            return "online"
        if node["id"] == "MOBILE":
            return "planned"
        linked = node.get("job_agent")
        if node["id"] == "PC":
            linked = "EDITH"
        slot = per_agent.get(linked or "", {})
        if slot.get("counts", {}).get("running"):
            return "working"
        last = _parse(slot.get("last_activity_at"))
        if last and (now - last).total_seconds() <= ONLINE_WINDOW_SECONDS:
            return "online"
        return "standby" if last else "off"

    nodes = []
    for node in NODES:
        slot = per_agent.get(node.get("job_agent") or "", {})
        nodes.append({**node, "status": node_status(node),
                      "counts": slot.get("counts", {}),
                      "last_claim_at": slot.get("last_claim_at"),
                      "last_activity_at": slot.get("last_activity_at"),
                      "quota": quota.get(node.get("quota_agent") or "")})
    return {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "nodes": nodes,
        "edges": [{"from": a, "to": b} for a, b in EDGES],
        "counts": {s: counts.get(s, 0) for s in config.JOB_STATUSES},
        "agents": sorted(per_agent),
        "quota": quota,
        "quota_alerts": [
            {"agent": agent, **q} for agent, q in sorted(quota.items())
            if q.get("alert_level") in ("notice", "warning", "critical")],
        "jobs": jobs,
        "timeline": events,
        "filters": {"agent": agent, "status": status,
                    "type": job_type},
        "job_types": list(config.JOB_TYPES),
        "job_statuses": list(config.JOB_STATUSES),
        "metrics": metrics, "heatmap": heatmap, "series": series,
        "by_agent": by_agent, "by_type": by_type,
    }
