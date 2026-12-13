-- Migration 013 — Jobs queue: work for an agent (EDITH on the PC)
-- handed over HTTP long-poll, with an audit trail.
--
-- jobs: one row per job. `agent` is the target agent (or ANY);
-- `payload` / `result` are JSON text (capped in the service layer:
-- 64 KB / 3 MB). Approval-gated jobs sit in awaiting_approval until
-- an admin approves them; claimable jobs are `pending`; a claimed
-- job is `running` with claimed_by/claimed_at set and attempts
-- counted at claim time. expires_at bounds the queue wait (an
-- expired job is never claimed); quota_* carry the agent's quota
-- readings before/after the run. Timestamps are ISO 8601 UTC text
-- written by the service layer.
--
-- job_events: append-only audit (created / approved / claimed /
-- completed / failed / expired / requeued). `detail` is small JSON
-- with safe fields only — payload/result content (and anything
-- secret inside it) is never copied into the audit trail.
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL DEFAULT 'EDITH',
    type TEXT NOT NULL CHECK (type IN (
        'health', 'screenshot', 'antigravity', 'powershell',
        'uia', 'mouse', 'keyboard')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'awaiting_approval', 'pending', 'running',
        'completed', 'failed', 'expired')),
    payload TEXT NOT NULL DEFAULT '{}',
    result TEXT,
    error TEXT,
    requires_approval INTEGER NOT NULL DEFAULT 0,
    approved INTEGER NOT NULL DEFAULT 0,
    approved_at TEXT,
    priority INTEGER NOT NULL DEFAULT 0,
    timeout_seconds INTEGER NOT NULL DEFAULT 300,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    claimed_by TEXT,
    claimed_at TEXT,
    quota_before TEXT,
    quota_after TEXT,
    quota_reset_at TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'created', 'approved', 'claimed', 'completed',
        'failed', 'expired', 'requeued')),
    actor TEXT,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim
    ON jobs(agent, status, priority DESC, id);
CREATE INDEX IF NOT EXISTS idx_jobs_status_expires
    ON jobs(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_jobs_claimed
    ON jobs(status, claimed_at);
CREATE INDEX IF NOT EXISTS idx_job_events_job
    ON job_events(job_id, id);
