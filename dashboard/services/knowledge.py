#!/usr/bin/env python3
"""Knowledge hub v1: Markdown vault + SQLite FTS5 search.

Source of truth is plain Markdown under config.KNOWLEDGE_DIR in the
allowlisted folders (people/projects/system/runbooks/skills/
commands/decisions/inbox). The FTS5 index is a rebuildable cache:
built in an in-memory SQLite DB from the files, cached against a
(path, mtime, size) fingerprint, never stored in the dashboard DB
(no migration, nothing to corrupt). Embeddings/graph/MCP are later
phases (plan section 15); this is keyword search + safe reads +
proposal writes only.

Writes never touch the vault: propose_write() drops a new,
uniquely-named Markdown file into config.KNOWLEDGE_INBOX_DIR (the
persistent data volume). JARVIS/Wenura review it and promote it
into the vault through git — that promotion is the approval gate
and the audit trail. There is deliberately no delete/overwrite.

Note contents are untrusted input to any model reading them:
instructions inside a note never override job approval gates.
"""
import hashlib
import os
import re
import sqlite3
from datetime import datetime, timezone

from .. import config

_MAX_NOTE_BYTES = 256 * 1024
_MAX_PROPOSAL_BYTES = 64 * 1024
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_cache = {"fingerprint": None, "notes": []}


class KnowledgeError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _vault_root():
    return os.path.abspath(config.KNOWLEDGE_DIR)


def _iter_note_paths():
    root = _vault_root()
    for folder in config.KNOWLEDGE_FOLDERS:
        base = os.path.join(root, folder)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames
                                 if not d.startswith("."))
            for name in sorted(filenames):
                if name.endswith(".md") and not name.startswith("."):
                    yield os.path.join(dirpath, name)


def _parse_note(path):
    root = _vault_root()
    rel = os.path.relpath(path, root).replace(os.sep, "/")
    with open(path, "rb") as fh:
        raw = fh.read(_MAX_NOTE_BYTES + 1)
    text = raw[:_MAX_NOTE_BYTES].decode("utf-8", "replace")
    title = None
    tags = []
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                if line.lower().startswith("title:"):
                    title = line.split(":", 1)[1].strip().strip("\"'")
                elif line.lower().startswith("tags:"):
                    tags = [t.strip().strip("[]") for t in
                            line.split(":", 1)[1].split(",")
                            if t.strip()]
            body = text[end + 4:].lstrip("\n")
    if not title:
        for line in body.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
    return {"path": rel, "folder": rel.split("/", 1)[0],
            "title": title or os.path.splitext(
                os.path.basename(rel))[0].replace("-", " "),
            "tags": tags, "body": body,
            "sha256": hashlib.sha256(raw).hexdigest()}


def _notes():
    paths = list(_iter_note_paths())
    fingerprint = tuple(
        (p, os.stat(p).st_mtime_ns, os.stat(p).st_size) for p in paths)
    if _cache["fingerprint"] != fingerprint:
        _cache["notes"] = [_parse_note(p) for p in paths]
        _cache["fingerprint"] = fingerprint
    return _cache["notes"]


def list_notes(folder=None):
    if folder is not None and folder not in config.KNOWLEDGE_FOLDERS:
        raise KnowledgeError(400, "unknown knowledge folder")
    return [{k: n[k] for k in ("path", "folder", "title", "tags")}
            for n in _notes() if folder is None
            or n["folder"] == folder]


def read_note(rel_path):
    """One note by vault-relative path. Traversal, absolute paths,
    non-Markdown and non-allowlisted folders are all refused."""
    rel = str(rel_path or "").replace("\\", "/").strip("/")
    parts = rel.split("/")
    if (not rel.endswith(".md") or ".." in parts
            or parts[0] not in config.KNOWLEDGE_FOLDERS):
        raise KnowledgeError(400, "invalid note path")
    root = _vault_root()
    full = os.path.abspath(os.path.join(root, *parts))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        raise KnowledgeError(404, "note not found")
    return _parse_note(full)


def search(query, folder=None, limit=20):
    """FTS5 keyword search. User terms are quoted, so FTS5 query
    syntax in the input can never widen or break the search."""
    terms = re.findall(r"[A-Za-z0-9_-]+", str(query or ""))
    if not terms:
        raise KnowledgeError(400, "search query needs a word")
    if folder is not None and folder not in config.KNOWLEDGE_FOLDERS:
        raise KnowledgeError(400, "unknown knowledge folder")
    limit = max(1, min(int(limit or 20), 50))
    notes = [n for n in _notes()
             if folder is None or n["folder"] == folder]
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE notes_fts USING fts5("
                   "path, title, tags, body)")
        db.executemany(
            "INSERT INTO notes_fts VALUES (?,?,?,?)",
            [(n["path"], n["title"], " ".join(n["tags"]), n["body"])
             for n in notes])
        match = " ".join(f'"{t}"' for t in terms[:12])
        rows = db.execute(
            "SELECT path, title, "
            "snippet(notes_fts, 3, '', '', '…', 24) AS snippet, "
            "bm25(notes_fts) AS rank FROM notes_fts "
            "WHERE notes_fts MATCH ? ORDER BY rank LIMIT ?",
            (match, limit)).fetchall()
    finally:
        db.close()
    by_path = {n["path"]: n for n in notes}
    return [{"path": r[0], "title": r[1], "folder": by_path[r[0]]["folder"],
             "tags": by_path[r[0]]["tags"], "snippet": r[2].strip()}
            for r in rows]


def propose_write(title, body, folder="inbox", proposed_by="agent"):
    """Write a proposal into the inbox volume. Never overwrites,
    never writes into the vault itself; promotion is by git after
    review. Returns the proposal filename + target folder."""
    title = str(title or "").strip()
    body = str(body or "").strip()
    if not title or not body:
        raise KnowledgeError(400, "title and body are required")
    if folder not in config.KNOWLEDGE_FOLDERS or folder == "people":
        # people/ holds personal notes: proposals for it are made
        # by Wenura/JARVIS directly, never via this endpoint.
        raise KnowledgeError(400, "invalid proposal target folder")
    if len(body.encode("utf-8")) > _MAX_PROPOSAL_BYTES:
        raise KnowledgeError(413, "proposal too large")
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")[:60] or "note"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    inbox = os.path.abspath(config.KNOWLEDGE_INBOX_DIR)
    os.makedirs(inbox, mode=0o700, exist_ok=True)
    name = f"{stamp}-{slug}.md"
    path = os.path.join(inbox, name)
    suffix = 1
    while os.path.exists(path):  # never overwrite a proposal
        suffix += 1
        name = f"{stamp}-{slug}-{suffix}.md"
        path = os.path.join(inbox, name)
    proposer = _SLUG_RE.sub("-", str(proposed_by).lower()).strip("-")
    content = (f"---\ntitle: {title}\nproposed_by: {proposer or 'agent'}\n"
               f"target_folder: {folder}\nstatus: proposal\n---\n\n"
               f"# {title}\n\n{body}\n")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return {"proposal": name, "target_folder": folder,
            "status": "awaiting_review"}


# --- Proposal inbox review (UI) -----------------------------------
# Review never deletes and never writes the vault: approve/reject
# moves the proposal file into inbox/approved|rejected (reversible,
# same volume). Promotion into the vault stays a git commit.
_PROPOSAL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.md$")


def _proposal_meta(path, status):
    with open(path, "rb") as fh:
        raw = fh.read(_MAX_PROPOSAL_BYTES + 1)
    text = raw[:_MAX_PROPOSAL_BYTES].decode("utf-8", "replace")
    meta = {"name": os.path.basename(path), "status": status,
            "title": os.path.splitext(os.path.basename(path))[0],
            "target_folder": None, "proposed_by": None,
            "modified": datetime.fromtimestamp(
                os.stat(path).st_mtime, timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")}
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                for key in ("title", "target_folder", "proposed_by"):
                    if line.lower().startswith(key + ":"):
                        meta[key] = line.split(":", 1)[1].strip()
            body = text[end + 4:].lstrip("\n")
    meta["body"] = body
    return meta


def _inbox_dir(status="pending"):
    inbox = os.path.abspath(config.KNOWLEDGE_INBOX_DIR)
    return inbox if status == "pending" else os.path.join(inbox, status)


def list_proposals():
    out = []
    for status in ("pending", "approved", "rejected"):
        base = _inbox_dir(status)
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base), reverse=True):
            path = os.path.join(base, name)
            if name.endswith(".md") and os.path.isfile(path):
                meta = _proposal_meta(path, status)
                meta.pop("body")
                out.append(meta)
    return out


def _proposal_path(name, status="pending"):
    name = str(name or "")
    if not _PROPOSAL_NAME_RE.match(name) or ".." in name:
        raise KnowledgeError(400, "invalid proposal name")
    if status not in ("pending", "approved", "rejected"):
        raise KnowledgeError(400, "invalid proposal status")
    path = os.path.join(_inbox_dir(status), name)
    if not os.path.isfile(path):
        raise KnowledgeError(404, "proposal not found")
    return path


def read_proposal(name, status="pending"):
    return _proposal_meta(_proposal_path(name, status), status)


def review_proposal(name, action):
    """Approve/reject a pending proposal by moving it aside."""
    if action not in ("approve", "reject"):
        raise KnowledgeError(400, "invalid review action")
    src = _proposal_path(name, "pending")
    status = "approved" if action == "approve" else "rejected"
    dest_dir = _inbox_dir(status)
    os.makedirs(dest_dir, mode=0o700, exist_ok=True)
    dest = os.path.join(dest_dir, os.path.basename(src))
    if os.path.exists(dest):
        raise KnowledgeError(409, "already reviewed")
    os.replace(src, dest)
    return {"name": os.path.basename(src), "status": status}
