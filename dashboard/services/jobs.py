#!/usr/bin/env python3
"""Jobs queue: work for an agent (EDITH on the PC) over HTTP.

An admin (X-Api-Key) creates jobs; the target agent long-polls
GET /api/jobs/next, claims one job atomically, runs it, and posts
the result back. Rules that live here and nowhere else:

- Types are the closed set in config.JOB_TYPES. Payload is a JSON
  object capped at 64 KB; result is JSON capped at 3 MB (a
  screenshot rides in the result as base64).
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
import json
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
        expires = now + timedelta(
            seconds=config.JOB_DEFAULT_TTL_SECONDS)
    if expires <= now:
        raise JobError(400, copy.ERR_JOB_EXPIRES_FUTURE)
    # 7-day ceiling: a later expires_at is clamped, not honoured.
    expires = min(expires, now + timedelta(
        seconds=config.JOB_MAX_TTL_SECONDS))

    timeout = data.get("timeout_seconds", payload.get("timeout_seconds"))
    timeout = (config.JOB_DEFAULT_TIMEOUT_SECONDS if timeout is None
               else _as_int(timeout, "timeout_seconds"))
    timeout = max(1, min(timeout, config.JOB_MAX_TIMEOUT_SECONDS))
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
    return [job_dict(r) for r in db.execute(query, params).fetchall()]


def get_job(db, job_id):
    sweep_jobs(db)
    row = _fetch(db, job_id)
    if row is None:
        raise JobError(404, copy.ERR_JOB_NOT_FOUND)
    return job_dict(row, events=_events(db, job_id))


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
            raise JobError(409, copy.ERR_JOB_NOT_CLAIMED)
        _audit(db, job_id, status, agent,
               {"attempt": row["attempts"],
                "reason": "reported" if status == "failed" else "ok"},
               now)
        row = _fetch(db, job_id)
        db.commit()
    except JobError:
        raise
    except Exception:
        db.rollback()
        raise
    return job_dict(row)
