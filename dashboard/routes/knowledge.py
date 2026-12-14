#!/usr/bin/env python3
"""Knowledge hub v1 API (admin API key only, Tailscale-only host).

GET  /api/knowledge                 list notes (?folder=)
GET  /api/knowledge/search?q=&folder=&limit=   FTS5 keyword search
GET  /api/knowledge/note?path=system/x.md      read one note
POST /api/knowledge/propose         {title, body, folder?, proposed_by?}
                                    -> inbox proposal, never a vault
                                    write; promotion is via git review

Per-agent scoped tokens / MCP come later (plan 15.4); until then
this is admin-only like the rest of /api, and agents propose
through JARVIS. Removal: delete this file, services/knowledge.py,
knowledge/ and the import line in routes/__init__.py.
"""
from flask import jsonify, render_template, request

from .. import config
from ..auth import api_auth, api_error, login_required
from ..flask_app import app
from ..services.knowledge import (KnowledgeError, list_notes,
                                  list_proposals, propose_write,
                                  read_note, read_proposal,
                                  review_proposal, search)

# The UI never surfaces people/ (personal notes stay out of this
# page by design); the admin API behaviour is unchanged.
_UI_HIDDEN_FOLDERS = {"people"}


def _guard():
    err = api_auth()
    return api_error(*err) if err else None


@app.route("/api/knowledge")
def api_knowledge_list():
    if (err := _guard()):
        return err
    try:
        return jsonify({"notes": list_notes(
            request.args.get("folder") or None)})
    except KnowledgeError as e:
        return jsonify({"error": e.message}), e.status


@app.route("/api/knowledge/search")
def api_knowledge_search():
    if (err := _guard()):
        return err
    try:
        return jsonify({"results": search(
            request.args.get("q", ""),
            folder=request.args.get("folder") or None,
            limit=request.args.get("limit", 20))})
    except (KnowledgeError, ValueError) as e:
        status = getattr(e, "status", 400)
        return jsonify({"error": getattr(e, "message", "bad request")}), status


@app.route("/api/knowledge/note")
def api_knowledge_note():
    if (err := _guard()):
        return err
    try:
        return jsonify(read_note(request.args.get("path", "")))
    except KnowledgeError as e:
        return jsonify({"error": e.message}), e.status


@app.route("/api/knowledge/propose", methods=["POST"])
def api_knowledge_propose():
    if (err := _guard()):
        return err
    data = request.get_json(silent=True) or {}
    try:
        result = propose_write(
            data.get("title"), data.get("body"),
            folder=str(data.get("folder") or "inbox").strip().lower(),
            proposed_by=data.get("proposed_by") or "agent")
    except KnowledgeError as e:
        return jsonify({"error": e.message}), e.status
    return jsonify(result), 201


# --- Knowledge page UI (session login only) ------------------------

@app.route("/knowledge")
@login_required
def knowledge_page():
    return render_template("knowledge.html")


@app.route("/knowledge/data")
@login_required
def knowledge_data():
    notes = [n for n in list_notes()
             if n["folder"] not in _UI_HIDDEN_FOLDERS]
    folders = [{"name": f,
                "count": sum(1 for n in notes if n["folder"] == f)}
               for f in config.KNOWLEDGE_FOLDERS
               if f not in _UI_HIDDEN_FOLDERS]
    proposals = list_proposals()
    return jsonify({
        "folders": folders, "notes": notes, "proposals": proposals,
        "pending_proposals": sum(
            1 for x in proposals if x["status"] == "pending")})


@app.route("/knowledge/search")
@login_required
def knowledge_search():
    try:
        results = search(request.args.get("q", ""),
                         folder=request.args.get("folder") or None,
                         limit=request.args.get("limit", 30))
    except (KnowledgeError, ValueError) as e:
        return jsonify({"error": getattr(e, "message", "bad request")}), \
            getattr(e, "status", 400)
    return jsonify({"results": [
        r for r in results if r["folder"] not in _UI_HIDDEN_FOLDERS]})


@app.route("/knowledge/note")
@login_required
def knowledge_note():
    try:
        note = read_note(request.args.get("path", ""))
    except KnowledgeError as e:
        return jsonify({"error": e.message}), e.status
    if note["folder"] in _UI_HIDDEN_FOLDERS:
        return jsonify({"error": "note not found"}), 404
    return jsonify(note)


@app.route("/knowledge/proposal")
@login_required
def knowledge_proposal():
    try:
        return jsonify(read_proposal(
            request.args.get("name", ""),
            request.args.get("status", "pending")))
    except KnowledgeError as e:
        return jsonify({"error": e.message}), e.status


@app.route("/knowledge/proposal/review", methods=["POST"])
@login_required
def knowledge_proposal_review():
    # CSRF enforced by web before_request gate (non-/api POST).
    data = request.get_json(silent=True) or request.form
    try:
        return jsonify(review_proposal(
            data.get("name"), data.get("action")))
    except KnowledgeError as e:
        return jsonify({"error": e.message}), e.status
