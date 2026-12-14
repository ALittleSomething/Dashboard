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
from flask import jsonify, request

from ..auth import api_auth, api_error
from ..flask_app import app
from ..services.knowledge import (KnowledgeError, list_notes,
                                  propose_write, read_note, search)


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
