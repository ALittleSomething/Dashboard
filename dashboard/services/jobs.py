#!/usr/bin/env python3
"""Jobs queue: work for an agent (EDITH on the PC) over HTTP.

An admin (X-Api-Key) creates jobs; the target agent long-polls
GET /api/jobs/next, claims one job atomically, runs it, and posts
the result back. Rules that live here and nowhere else:

- Types are the closed set in config.JOB_TYPES. Payload is a JSON
  object capped at 64 KB; result is JSON capped at 3 MB. A
  screenshot's base64 is extracted on receipt into a private file
  (config.SCREENSHOT_DIR/YYYY/MM/DD/<AGENT>/job-<id>.<ext>, never
  static), replaced in the result by metadata, and auto-deleted
  after 3 days; the job_screenshots metadata row is kept, marked
  expired. Cleanup runs on poll/list/get and via the standalone
  cleanup_screenshots() (safe to schedule).
- Approval gate: an antigravity job whose payload mode is not
  "plan", or any job whose payload (or create body) is flagged
  destructive / requires_approval / confirm-tier, is created as
  awaiting_approval and cannot be claimed until an admin approves
  it (approved=true at create, or the approve endpoint).
- Expiry: expires_at defaults to +1 h and is clamped to +7 d at
  most. An expired job is never claimed; the sweep moves queued
  jobs past expires_at to `expired`.
- Stale claims: a running job not reported by
  claimed_at + timeout_seconds + 180 s is requeued, up to
  config.JOB_MAX_ATTEMPTS attempts, then failed.
- Quota: quota_before / quota_after / quota_reset_at are accepted
  on create and on result (result values overwrite) so quota burn
  per job is visible to the admin.
- Audit: every transition appends a job_events row. Detail holds
  safe fields only (type, agent, attempt, reason) — payload and
  result content is never copied into the audit trail.

All timestamps are ISO 8601 UTC text ("...Z") written here.
"""
import base64
import binascii
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from .. import config, copy

_AGENT_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,63}$")
_QUOTA_MAX_BYTES = 4096
_ERROR_MAX_CHARS = 16384
_RESULT_STATUSES = {
    "completed": "completed", "complete": "completed",
    "success": "completed", "succeeded": "completed",
    "done": "completed", "ok": "completed",
    "failed": "failed", "failure": "failed", "error": "failed",
}


class JobError(Exception):
    """A jobs error carrying its HTTP status for the thin route."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ------------------------------------------------------------------
# Time + JSON helpers
# ------------------------------------------------------------------

def _now():
    return datetime.now(timezone.utc)


def _fmt(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(value, field):
    """Parse an ISO 8601 datetime to aware UTC, or raise JobError.
    Naive values are read as UTC; a bare date means midnight UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            raise JobError(400, copy.ERR_JOB_DATETIME.format(field=field))
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00")
                                        .replace("z", "+00:00"))
        except ValueError:
            # The DB default shape ("YYYY-MM-DD HH:MM:SS") parses via
            # fromisoformat too; anything else is not a datetime.
            raise JobError(400, copy.ERR_JOB_DATETIME.format(field=field))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _json_bytes(value):
    return len(json.dumps(value, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8"))


def _loads(text, default=None):
    if text is None:
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def _truthy(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "confirm")
    return bool(value)


def _as_number(value, field):
    if isinstance(value, bool) or value is None:
        raise JobError(400, copy.ERR_JOB_NUMBER.format(field=field))
    try:
        return float(value)
    except (TypeError, ValueError):
        raise JobError(400, copy.ERR_JOB_NUMBER.format(field=field))


def _as_int(value, field):
    number = _as_number(value, field)
    if number != int(number):
        raise JobError(400, copy.ERR_JOB_NUMBER.format(field=field))
    return int(number)


# ------------------------------------------------------------------
# Row shaping + audit
# ------------------------------------------------------------------

def job_dict(row, events=None):
    d = dict(row)
    d["payload"] = _loads(d.get("payload"), {})
    d["result"] = _loads(d.get("result"), None)
    d["requires_approval"] = bool(d.get("requires_approval"))
    d["approved"] = bool(d.get("approved"))
    # Quota readings are stored as JSON text so a number, a string
    # or a small per-model object all round-trip unchanged.
    for field in ("quota_before", "quota_after"):
        if d.get(field) is not None:
            d[field] = _loads(d[field], d[field])
    if events is not None:
        d["events"] = events
    return d


def _events(db, job_id):
    out = []
    for row in db.execute(
            "SELECT * FROM job_events WHERE job_id = ? ORDER BY id",
            (job_id,)).fetchall():
        event = dict(row)
        event["detail"] = _loads(event.get("detail"), {})
        out.append(event)
    return out


def _audit(db, job_id, event_type, actor, detail, now):
    """Append one audit row. `detail` must already be safe fields
    only — callers never pass payload/result/error content."""
    db.execute(
        "INSERT INTO job_events (job_id, event_type, actor, detail, "
        "created_at) VALUES (?,?,?,?,?)",
        (job_id, event_type, actor,
         json.dumps(detail, separators=(",", ":")), _fmt(now)))


def _begin(db):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")


def _fetch(db, job_id):
    return db.execute("SELECT * FROM jobs WHERE id = ?",
                      (job_id,)).fetchone()



# ------------------------------------------------------------------
# Screenshot retention: private files, 3-day auto-delete
# ------------------------------------------------------------------

_IMAGE_FIELDS = ("image_base64", "png_b64", "jpeg_b64", "jpg_b64",
                 "screenshot_base64", "base64")
_IMAGE_TYPES = {  # magic prefix -> (mime, ext)
    b"\xff\xd8\xff": ("image/jpeg", "jpg"),
    b"\x89PNG\r\n\x1a\n": ("image/png", "png"),
    b"RIFF": ("image/webp", "webp"),  # + WEBP at offset 8, checked below
}


def _has_screenshots_table(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='job_screenshots'").fetchone() is not None


def _screenshot_meta(row):
    if row is None:
        return None
    meta = dict(row)
    meta["stored"] = meta.get("status") == "stored"
    meta["url"] = f"/api/jobs/{meta['job_id']}/screenshot"
    meta.pop("rel_path", None)  # server path never leaves the API
    return meta


def _attach_screenshot(db, job):
    if job is not None and _has_screenshots_table(db):
        row = db.execute(
            "SELECT * FROM job_screenshots WHERE job_id = ?",
            (job["id"],)).fetchone()
        if row is not None:
            job["screenshot"] = _screenshot_meta(row)
    return job


def _detect_image(data):
    for magic, (mime, ext) in _IMAGE_TYPES.items():
        if data.startswith(magic):
            if ext == "webp" and data[8:12] != b"WEBP":
                continue
            return mime, ext
    return None, None


def _decode_screenshot(result):
    """(clean_result, info|None). Raises JobError on bad image data.
    The base64 field is removed from the clean result either way."""
    if not isinstance(result, dict):
        return result, None
    field = next((f for f in _IMAGE_FIELDS
                  if isinstance(result.get(f), str) and result[f]),
                 None)
    if field is None:
        return result, None
    try:
        data = base64.b64decode(result[field], validate=True)
    except (binascii.Error, ValueError):
        raise JobError(400, copy.ERR_JOB_SCREENSHOT_INVALID)
    mime, ext = _detect_image(data)
    if mime is None or not data \
            or len(data) > config.JOB_SCREENSHOT_MAX_BYTES:
        raise JobError(400, copy.ERR_JOB_SCREENSHOT_INVALID)
    clean = {k: v for k, v in result.items()
             if k not in _IMAGE_FIELDS and k != "base64_bytes"}
    def _int_or_none(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    info = {"data": data, "mime_type": mime, "ext": ext,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "width": _int_or_none(result.get("width")),
            "height": _int_or_none(result.get("height")),
            "monitor": _int_or_none(result.get("monitor"))}
    return clean, info


def _screenshot_rel_path(job_id, agent, created, ext):
    return os.path.join(created.strftime("%Y"), created.strftime("%m"),
                        created.strftime("%d"), agent,
                        f"job-{job_id}.{ext}")


def _write_screenshot_file(rel_path, data):
    path = os.path.join(config.SCREENSHOT_DIR, rel_path)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def _record_screenshot(db, job_id, agent, info, created, expired=False):
    """Insert/replace metadata + write file (unless already expired).
    Returns (meta_dict, written_path|None). Caller owns transaction."""
    expires = created + timedelta(
        seconds=config.JOB_SCREENSHOT_RETENTION_SECONDS)
    rel = _screenshot_rel_path(job_id, agent, created, info["ext"])
    path = None
    if not expired:
        path = _write_screenshot_file(rel, info["data"])
    db.execute(
        "INSERT OR REPLACE INTO job_screenshots (job_id, agent, "
        "rel_path, mime_type, size_bytes, width, height, monitor, "
        "sha256, status, created_at, expires_at, deleted_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (job_id, agent, rel, info["mime_type"], info["size_bytes"],
         info["width"], info["height"], info["monitor"],
         info["sha256"], "expired" if expired else "stored",
         _fmt(created), _fmt(expires),
         _fmt(expires) if expired else None))
    row = db.execute("SELECT * FROM job_screenshots WHERE job_id = ?",
                     (job_id,)).fetchone()
    return _screenshot_meta(row), path


def _prune_empty_dirs(path):
    root = os.path.abspath(config.SCREENSHOT_DIR)
    current = os.path.abspath(os.path.dirname(path))
    while current.startswith(root) and current != root:
        try:
            os.rmdir(current)
        except OSError:
            break
        current = os.path.dirname(current)


def _migrate_legacy_screenshots(db, now):
    """Move base64 screenshots still inside jobs.result (pre-v14,
    e.g. job #2) to private files; expiry counts from the job's
    completion/creation time, so an already-old one lands expired
    with metadata only. Idempotent; returns count migrated."""
    if not _has_screenshots_table(db):
        return 0
    rows = db.execute(
        "SELECT j.* FROM jobs j LEFT JOIN job_screenshots s "
        "ON s.job_id = j.id WHERE j.type = 'screenshot' "
        "AND j.result IS NOT NULL AND s.job_id IS NULL").fetchall()
    migrated = 0
    for row in rows:
        result = _loads(row["result"], None)
        try:
            clean, info = _decode_screenshot(result)
        except JobError:
            continue  # never guess at corrupt legacy data
        if info is None:
            continue
        try:
            created = _parse_dt(row["completed_at"] or row["created_at"],
                                "created_at")
        except JobError:
            created = now
        expired = created + timedelta(
            seconds=config.JOB_SCREENSHOT_RETENTION_SECONDS) <= now
        _begin(db)
        written = None
        try:
            meta, written = _record_screenshot(
                db, row["id"], row["claimed_by"] or row["agent"],
                info, created, expired=expired)
            clean["screenshot"] = meta
            db.execute("UPDATE jobs SET result = ? WHERE id = ?",
                       (json.dumps(clean, ensure_ascii=False), row["id"]))
            db.commit()
            migrated += 1
        except Exception:
            db.rollback()
            if written and os.path.exists(written):
                os.unlink(written)
            raise
    return migrated


def cleanup_screenshots(db, now=None):
    """Scheduled-safe retention sweep: migrate any legacy inline
    screenshots, then delete stored files past their 3-day expiry
    and mark metadata expired (row kept). Idempotent, returns
    {"migrated": n, "deleted": n}. Safe to run from cron/a timer
    as well as on poll/list/get."""
    now = now or _now()
    if not _has_screenshots_table(db):
        return {"migrated": 0, "deleted": 0}
    migrated = _migrate_legacy_screenshots(db, now)
    deleted = 0
    _begin(db)
    try:
        rows = db.execute(
            "SELECT * FROM job_screenshots WHERE status = 'stored' "
            "AND expires_at <= ?", (_fmt(now),)).fetchall()
        for row in rows:
            path = os.path.join(config.SCREENSHOT_DIR, row["rel_path"])
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            db.execute(
                "UPDATE job_screenshots SET status = 'expired', "
                "deleted_at = ? WHERE job_id = ?",
                (_fmt(now), row["job_id"]))
            _prune_empty_dirs(path)
            deleted += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"migrated": migrated, "deleted": deleted}


def get_screenshot(db, job_id):
    """(abs_path, mime_type, meta) for admin download, or JobError
    404 (none) / 410 (expired/deleted). Runs retention first."""
    cleanup_screenshots(db)
    if not _has_screenshots_table(db):
        raise JobError(404, copy.ERR_JOB_SCREENSHOT_NOT_FOUND)
    row = db.execute("SELECT * FROM job_screenshots WHERE job_id = ?",
                     (job_id,)).fetchone()
    if row is None:
        raise JobError(404, copy.ERR_JOB_SCREENSHOT_NOT_FOUND)
    if row["status"] != "stored":
        raise JobError(410, copy.ERR_JOB_SCREENSHOT_EXPIRED)
    root = os.path.abspath(config.SCREENSHOT_DIR)
    path = os.path.abspath(os.path.join(root, row["rel_path"]))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        db.execute("UPDATE job_screenshots SET status = 'missing' "
                   "WHERE job_id = ?", (job_id,))
        db.commit()
        raise JobError(410, copy.ERR_JOB_SCREENSHOT_EXPIRED)
    return path, row["mime_type"], _screenshot_meta(row)

# ------------------------------------------------------------------
# Sweep: expiry + stale-claim requeue. Runs inside the caller's
# transaction (the caller commits), so a claim and the sweep that
# precedes it are one atomic step.
# ------------------------------------------------------------------

def _sweep(db, now):
    # Stale running jobs first: requeue (or fail at max attempts).
    # A requeued job that is also past expires_at is then expired
    # by the pass below, with both events in the audit trail.
    for row in db.execute(
            "SELECT * FROM jobs WHERE status = 'running' "
            "AND claimed_at IS NOT NULL").fetchall():
        try:
            claimed = _parse_dt(row["claimed_at"], "claimed_at")
        except JobError:
            continue  # unparseable claim time: never guess, leave it
        deadline = claimed + timedelta(
            seconds=(row["timeout_seconds"] or 0)
            + config.JOB_STALE_GRACE_SECONDS)
        if now < deadline:
            continue
        if row["attempts"] >= (row["max_attempts"]
                                or config.JOB_MAX_ATTEMPTS):
            cur = db.execute(
                "UPDATE jobs SET status = 'failed', "
                "error = 'stale: max attempts reached', "
                "completed_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'running'",
                (_fmt(now), _fmt(now), row["id"]))
            if cur.rowcount:
                _audit(db, row["id"], "failed", "system",
                       {"attempt": row["attempts"],
                        "reason": "stale_max_attempts"}, now)
        else:
            cur = db.execute(
                "UPDATE jobs SET status = 'pending', claimed_by = NULL, "
                "claimed_at = NULL, updated_at = ? "
                "WHERE id = ? AND status = 'running'",
                (_fmt(now), row["id"]))
            if cur.rowcount:
                _audit(db, row["id"], "requeued", "system",
                       {"attempt": row["attempts"], "reason": "stale"},
                       now)
    # Queued jobs past expires_at expire; they are never claimed.
    # Running jobs are left alone here — the stale rule above is
    # what bounds a run, and a result may still land after expiry.
    for row in db.execute(
            "SELECT id, status FROM jobs WHERE status IN "
            "('awaiting_approval', 'pending') AND expires_at <= ?",
            (_fmt(now),)).fetchall():
        cur = db.execute(
            "UPDATE jobs SET status = 'expired', updated_at = ? "
            "WHERE id = ? AND status = ?",
            (_fmt(now), row["id"], row["status"]))
        if cur.rowcount:
            _audit(db, row["id"], "expired", "system",
                   {"previous_status": row["status"]}, now)


def sweep_jobs(db, now=None):
    """Expire / requeue as needed and commit (standalone entry)."""
    now = now or _now()
    _begin(db)
    try:
        _sweep(db, now)
        db.commit()
    except Exception:
        db.rollback()
        raise
    cleanup_screenshots(db, now)


# ------------------------------------------------------------------
# Create / list / get / approve (admin)
# ------------------------------------------------------------------

def _requires_approval(job_type, payload, data):
    if job_type == "antigravity" \
            and str(payload.get("mode") or "").strip().lower() != "plan":
        return True
    for source in (payload, data):
        if _truthy(source.get("destructive")) \
                or _truthy(source.get("requires_approval")) \
                or _truthy(source.get("confirm")):
            return True
        for key in ("tier", "approval_tier", "risk_tier"):
            if str(source.get(key) or "").strip().lower() == "confirm":
                return True
    return False


def _quota_value(data, payload, field):
    """A quota reading from the body, a nested quota object, or the
    payload/result object — stored as JSON text, size-capped."""
    value = data.get(field)
    if value is None and isinstance(data.get("quota"), dict):
        value = data["quota"].get(field.replace("quota_", ""))
    if value is None and isinstance(payload, dict):
        value = payload.get(field)
    if value is None:
        return None
    if _json_bytes(value) > _QUOTA_MAX_BYTES:
        raise JobError(400, copy.ERR_JOB_NUMBER.format(field=field))
    return json.dumps(value, ensure_ascii=False)


def _quota_reset(data, payload):
    value = data.get("quota_reset_at")
    if value is None and isinstance(data.get("quota"), dict):
        value = data["quota"].get("reset_at")
    if value is None and isinstance(payload, dict):
        value = payload.get("quota_reset_at")
    if value is None:
        return None
    return _fmt(_parse_dt(value, "quota_reset_at"))


def create_job(db, data):
    if not isinstance(data, dict):
        raise JobError(400, copy.ERR_JOB_PAYLOAD_OBJECT)
    job_type = str(data.get("type") or data.get("job_type")
                   or "").strip().lower()
    if job_type not in config.JOB_TYPES:
        raise JobError(400, copy.ERR_JOB_TYPE)
    agent = str(data.get("agent") or data.get("target_agent")
                or data.get("target")
                or config.JOB_DEFAULT_AGENT).strip().upper()
    if not _AGENT_RE.match(agent):
        raise JobError(400, copy.ERR_JOB_AGENT)
    payload = data.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise JobError(400, copy.ERR_JOB_PAYLOAD_OBJECT)
    if _json_bytes(payload) > config.JOB_PAYLOAD_MAX_BYTES:
        raise JobError(413, copy.ERR_JOB_PAYLOAD_TOO_LARGE)

    now = _now()
    timeout = data.get("timeout_seconds", payload.get("timeout_seconds"))
    timeout = (config.JOB_TYPE_TIMEOUT_DEFAULTS.get(
                   job_type, config.JOB_DEFAULT_TIMEOUT_SECONDS)
               if timeout is None
               else _as_int(timeout, "timeout_seconds"))
    timeout = max(1, min(timeout, config.JOB_MAX_TIMEOUT_SECONDS))
    if data.get("expires_at") is not None:
        expires = _parse_dt(data["expires_at"], "expires_at")
    elif data.get("ttl_seconds") is not None \
            or data.get("expires_in_seconds") is not None:
        ttl = _as_number(
            data.get("ttl_seconds", data.get("expires_in_seconds")),
            "ttl_seconds")
        if ttl <= 0:
            raise JobError(400, copy.ERR_JOB_EXPIRES_FUTURE)
        expires = now + timedelta(seconds=ttl)
    else:
        # Default expiry must outlive a long job's queue+run window,
        # or an awaiting-approval antigravity job expires before it
        # can be approved/claimed. Explicit expiry still wins.
        expires = now + timedelta(seconds=max(
            config.JOB_DEFAULT_TTL_SECONDS, timeout + 900))
    if expires <= now:
        raise JobError(400, copy.ERR_JOB_EXPIRES_FUTURE)
    # 7-day ceiling: a later expires_at is clamped, not honoured.
    expires = min(expires, now + timedelta(
        seconds=config.JOB_MAX_TTL_SECONDS))

    priority = data.get("priority", 0)
    priority = 0 if priority is None else _as_int(priority, "priority")
    priority = max(-100, min(priority, 100))

    requires = _requires_approval(job_type, payload, data)
    approved = data.get("approved") is True
    status = "awaiting_approval" if requires and not approved \
        else "pending"
    quota_before = _quota_value(data, payload, "quota_before")
    quota_after = _quota_value(data, payload, "quota_after")
    quota_reset = _quota_reset(data, payload)

    _begin(db)
    try:
        cur = db.execute(
            "INSERT INTO jobs (agent, type, status, payload, "
            "requires_approval, approved, approved_at, priority, "
            "timeout_seconds, max_attempts, quota_before, quota_after, "
            "quota_reset_at, expires_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (agent, job_type, status,
             json.dumps(payload, ensure_ascii=False),
             1 if requires else 0,
             1 if approved and requires else 0,
             _fmt(now) if approved and requires else None,
             priority, timeout, config.JOB_MAX_ATTEMPTS,
             quota_before, quota_after, quota_reset,
             _fmt(expires), _fmt(now), _fmt(now)))
        job_id = cur.lastrowid
        _audit(db, job_id, "created", "admin",
               {"type": job_type, "agent": agent, "status": status,
                "requires_approval": requires}, now)
        if requires and approved:
            _audit(db, job_id, "approved", "admin",
                   {"at_create": True}, now)
        row = _fetch(db, job_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return job_dict(row)


def list_jobs(db, status=None, agent=None, job_type=None, limit=100):
    if status is not None and status not in config.JOB_STATUSES:
        raise JobError(400, copy.ERR_JOB_STATUS)
    if job_type is not None and job_type not in config.JOB_TYPES:
        raise JobError(400, copy.ERR_JOB_TYPE)
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 100
    sweep_jobs(db)
    query = "SELECT * FROM jobs WHERE 1 = 1"
    params = []
    if status:
        query += " AND status = ?"
        params.append(status)
    if agent:
        query += " AND agent = ?"
        params.append(str(agent).strip().upper())
    if job_type:
        query += " AND type = ?"
        params.append(job_type)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [_attach_screenshot(db, job_dict(r))
            for r in db.execute(query, params).fetchall()]


def get_job(db, job_id):
    sweep_jobs(db)
    row = _fetch(db, job_id)
    if row is None:
        raise JobError(404, copy.ERR_JOB_NOT_FOUND)
    return _attach_screenshot(db, job_dict(row, events=_events(db, job_id)))


def approve_job(db, job_id, data):
    if not isinstance(data, dict) or data.get("approved") is not True:
        raise JobError(400, copy.ERR_JOB_APPROVED_TRUE)
    now = _now()
    _begin(db)
    try:
        _sweep(db, now)
        row = _fetch(db, job_id)
        if row is None:
            db.rollback()
            raise JobError(404, copy.ERR_JOB_NOT_FOUND)
        if row["status"] == "awaiting_approval":
            cur = db.execute(
                "UPDATE jobs SET status = 'pending', approved = 1, "
                "approved_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'awaiting_approval'",
                (_fmt(now), _fmt(now), job_id))
            if cur.rowcount:
                _audit(db, job_id, "approved", "admin", {}, now)
            row = _fetch(db, job_id)
        elif row["status"] in ("expired", "failed"):
            db.rollback()
            raise JobError(409, copy.ERR_JOB_NOT_APPROVABLE)
        # pending / running / completed: approval already satisfied,
        # so approving again is an idempotent no-op (no audit row).
        db.commit()
    except JobError:
        raise
    except Exception:
        db.rollback()
        raise
    return job_dict(row)


# ------------------------------------------------------------------
# Claim (agent long-poll) + result (claiming agent only)
# ------------------------------------------------------------------

def _claim_once(db, agent, now):
    """Sweep + claim the oldest claimable job for `agent`, in one
    transaction. Returns the claimed job dict or None. The UPDATE
    is guarded on status='pending', so a job is claimed once even
    if two polls race."""
    _begin(db)
    try:
        _sweep(db, now)
        row = db.execute(
            "SELECT * FROM jobs WHERE status = 'pending' "
            "AND agent IN (?, 'ANY') AND expires_at > ? "
            "ORDER BY priority DESC, id ASC LIMIT 1",
            (agent, _fmt(now))).fetchone()
        claimed = None
        if row is not None:
            cur = db.execute(
                "UPDATE jobs SET status = 'running', claimed_by = ?, "
                "claimed_at = ?, attempts = attempts + 1, "
                "updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (agent, _fmt(now), _fmt(now), row["id"]))
            if cur.rowcount:
                _audit(db, row["id"], "claimed", agent,
                       {"attempt": row["attempts"] + 1}, now)
                claimed = job_dict(_fetch(db, row["id"]))
        db.commit()
        return claimed
    except Exception:
        db.rollback()
        raise


def claim_next(db, agent, wait_seconds=0):
    """Long-poll for the next job for `agent`: check now, then keep
    checking until a job is claimable or the wait runs out. The
    wait is clamped to config.JOB_LONG_POLL_MAX_SECONDS. No
    transaction is held while sleeping between checks."""
    wait = max(0.0, min(float(wait_seconds or 0),
                        float(config.JOB_LONG_POLL_MAX_SECONDS)))
    deadline = time.monotonic() + wait
    cleanup_screenshots(db)  # retention also runs on agent poll
    while True:
        job = _claim_once(db, agent, _now())
        if job is not None:
            return job
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(0.25, remaining))


def submit_result(db, job_id, agent, data):
    if not isinstance(data, dict):
        raise JobError(400, copy.ERR_JOB_PAYLOAD_OBJECT)
    body_agent = data.get("agent")
    if body_agent is not None \
            and str(body_agent).strip().upper() != agent:
        raise JobError(403, copy.ERR_JOB_AGENT_MISMATCH)
    if "result" in data:
        result = data["result"]
    else:
        result = {k: v for k, v in data.items()
                  if k not in ("status", "error", "agent",
                               "quota_before", "quota_after",
                               "quota_reset_at", "quota")}
    if result is not None \
            and _json_bytes(result) > config.JOB_RESULT_MAX_BYTES:
        raise JobError(413, copy.ERR_JOB_RESULT_TOO_LARGE)
    raw_status = str(data.get("status") or "").strip().lower()
    if raw_status:
        status = _RESULT_STATUSES.get(raw_status)
        if status is None:
            raise JobError(400, copy.ERR_JOB_RESULT_STATUS)
    else:
        status = "failed" if data.get("error") else "completed"
    error = data.get("error")
    if error is None and isinstance(result, dict):
        error = result.get("error")
    error = None if error is None else str(error)[:_ERROR_MAX_CHARS]
    if status == "completed":
        error = None
    result_obj = result if isinstance(result, dict) else {}
    quota_before = _quota_value(data, result_obj, "quota_before")
    quota_after = _quota_value(data, result_obj, "quota_after")
    quota_reset = _quota_reset(data, result_obj)

    now = _now()
    _begin(db)
    try:
        _sweep(db, now)
        row = _fetch(db, job_id)
        if row is None:
            db.rollback()
            raise JobError(404, copy.ERR_JOB_NOT_FOUND)
        if row["claimed_by"] is not None \
                and row["claimed_by"] != agent:
            db.rollback()
            raise JobError(403, copy.ERR_JOB_AGENT_MISMATCH)
        if row["status"] != "running" or row["claimed_by"] != agent:
            db.rollback()
            raise JobError(409, copy.ERR_JOB_NOT_CLAIMED)
        # Screenshot bytes never stay in result JSON: extract to a
        # private file + metadata row in this same transaction.
        written_path = None
        if row["type"] == "screenshot" and status == "completed" \
                and _has_screenshots_table(db):
            clean, info = _decode_screenshot(result)
            if info is not None:
                meta, written_path = _record_screenshot(
                    db, job_id, agent, info, now)
                clean["screenshot"] = meta
                result = clean
        cur = db.execute(
            "UPDATE jobs SET status = ?, result = ?, error = ?, "
            "quota_before = COALESCE(?, quota_before), "
            "quota_after = COALESCE(?, quota_after), "
            "quota_reset_at = COALESCE(?, quota_reset_at), "
            "completed_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'running' AND claimed_by = ?",
            (status,
             None if result is None else json.dumps(
                 result, ensure_ascii=False),
             error, quota_before, quota_after, quota_reset,
             _fmt(now), _fmt(now), job_id, agent))
        if not cur.rowcount:
            db.rollback()
            if written_path and os.path.exists(written_path):
                os.unlink(written_path)
            raise JobError(409, copy.ERR_JOB_NOT_CLAIMED)
        _audit(db, job_id, status, agent,
               {"attempt": row["attempts"],
                "reason": "reported" if status == "failed" else "ok"},
               now)
        row = _fetch(db, job_id)
        db.commit()
    except Exception:
        db.rollback()
        wp = locals().get("written_path")
        if wp and os.path.exists(wp):
            os.unlink(wp)
        raise
    return _attach_screenshot(db, job_dict(row))
