-- Migration 014 — screenshot retention: image bytes move out of
-- jobs.result JSON into private files under the data dir
-- (screenshots/YYYY/MM/DD/<AGENT>/job-<id>.<ext>, never static).
-- This table keeps metadata after the file auto-deletes (3 days):
-- status stored -> expired, deleted_at stamped, row retained.
CREATE TABLE IF NOT EXISTS job_screenshots (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    agent TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    width INTEGER,
    height INTEGER,
    monitor INTEGER,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'stored'
        CHECK (status IN ('stored', 'expired', 'missing')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_job_screenshots_expiry
    ON job_screenshots(status, expires_at);
