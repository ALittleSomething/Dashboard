#!/usr/bin/env python3
"""Agents UI routes (feature-flagged, session-authenticated).

GET /agents           page shell (data loads from /agents/data)
GET /agents/data      sanitised overview JSON, ETag/304 aware
POST /agents/jobs/<id>/approve   admin approve (session + CSRF)

Disable with DASHBOARD_AGENTS_UI=0. Removal: delete this file,
services/agents_ui.py, templates/agents_ui.html, static
agents-ui.* and the import/link lines that reference them.
"""
import hashlib
import json

from flask import abort, jsonify, render_template, request

from .. import config
from ..auth import login_required
from ..db import get_db
from ..flask_app import app
from ..services.agents_ui import overview
from ..services.jobs import JobError, approve_job


def _enabled():
    if not config.AGENTS_UI_ENABLED:
        abort(404)


@app.route("/agents")
@login_required
def agents_page():
    _enabled()
    return render_template("agents_ui.html")


@app.route("/agents/data")
@login_required
def agents_data():
    _enabled()
    data = overview(
        get_db(),
        agent=request.args.get("agent") or None,
        status=request.args.get("status") or None,
        job_type=request.args.get("type") or None,
        limit=request.args.get("limit", 50),
    )
    # ETag over content minus the volatile timestamp: unchanged
    # queue state polls back 304 with no body.
    stable = {k: v for k, v in data.items() if k != "generated_at"}
    etag = hashlib.sha256(json.dumps(
        stable, sort_keys=True, separators=(",", ":"),
        default=str).encode()).hexdigest()
    if request.headers.get("If-None-Match", "").strip('"') == etag:
        return "", 304, {"ETag": f'"{etag}"',
                         "Cache-Control": "private, no-cache"}
    response = jsonify(data)
    response.headers["ETag"] = f'"{etag}"'
    response.headers["Cache-Control"] = "private, no-cache"
    return response


@app.route("/agents/jobs/<int:job_id>/approve", methods=["POST"])
@login_required
def agents_approve(job_id):
    _enabled()
    # CSRF is enforced by the web blueprint's before_request gate
    # (all non-/api POSTs). Session login = admin for this UI.
    try:
        job = approve_job(get_db(), job_id, {"approved": True})
    except JobError as e:
        return jsonify({"error": e.message}), e.status
    return jsonify({"id": job["id"], "status": job["status"]})
