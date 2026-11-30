-- Migration 002 — agents + activity feed + upload queue (v2 -> v3)
--
-- Applies to an EXISTING v2 database in place. Safe to run repeatedly:
--   * all tables use IF NOT EXISTS,
--   * the agent seed uses INSERT OR IGNORE (name is UNIQUE),
--   * indexes use IF NOT EXISTS.
-- No rows are deleted or rewritten; existing calorie entries, transactions,
-- grocery items, bills and settings are preserved exactly.
--
-- Run with:  python migrate.py [--db PATH]
-- which applies this file and stamps PRAGMA user_version = 2.

-- 1. Agent roster — one row per personified agent. status is one of:
--    online / working / standby / warning / off. Agents heartbeat their
--    own row (status, current_task, last_seen) via POST /api/agents/heartbeat.
CREATE TABLE IF NOT EXISTS agents (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT    NOT NULL UNIQUE,   -- JARVIS / EDITH / FRIDAY / DUM-E / U
    role         TEXT    NOT NULL,
    host         TEXT,                      -- Muse / S25 Ultra / arc-server / TBD
    status       TEXT    NOT NULL DEFAULT 'off',  -- online / working / standby / warning / off
    current_task TEXT,                      -- what the agent is doing right now
    last_action  TEXT,                      -- what it last did (plain line)
    last_seen    TEXT,                      -- YYYY-MM-DD HH:MM:SS (UTC), set by heartbeat
    created_at   TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 2. Activity feed — every agent action is one plain line here.
--    level is one of: info / warn / alert.
CREATE TABLE IF NOT EXISTS agent_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent      TEXT    NOT NULL,            -- agent name (must exist in agents)
    level      TEXT    NOT NULL DEFAULT 'info',
    event      TEXT    NOT NULL,            -- one plain line
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 3. Upload queue — items waiting to be processed into the DB.
--    FRIDAY only watches this table; it never processes items itself.
--    status is one of: pending / done / failed. payload is JSON text.
CREATE TABLE IF NOT EXISTS upload_queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT    NOT NULL,          -- e.g. food-photo / receipt / grocery-photo / text
    source       TEXT,                      -- where it came from (site upload, chat, ...)
    payload      TEXT,                      -- JSON: paths / text / metadata
    status       TEXT    NOT NULL DEFAULT 'pending',
    processed_by TEXT,                      -- agent name that processed it
    created_at   TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 4. Indexes for the columns the UI/API filter on
CREATE INDEX IF NOT EXISTS idx_agent_events_created ON agent_events(created_at);
CREATE INDEX IF NOT EXISTS idx_upload_queue_status  ON upload_queue(status);

-- 5. Seed the roster. JARVIS is online (he lives in Muse chat); FRIDAY is
--    off until its service heartbeats for the first time; EDITH, DUM-E and
--    U are off — not built yet. INSERT OR IGNORE keeps this re-runnable
--    and never overwrites a live agent row (a heartbeat may have changed
--    FRIDAY's status to online already).
INSERT OR IGNORE INTO agents (name, role, host, status, current_task) VALUES
('JARVIS', 'Orchestrator — the one you talk to in Muse chat',
 'Muse', 'online', 'Available — message me in chat'),
('EDITH', 'Phone agent — notifications, calls, location on the S25 Ultra',
 'S25 Ultra', 'off', 'Not built yet'),
('FRIDAY', 'VPS operations — maintenance, debugging, optimisation, keeping services up, queue watcher',
 'arc-server', 'off', 'Not running yet — deploy the FRIDAY service'),
('DUM-E', 'Hands / worker — processes upload-queue items into the DB',
 'arc-server', 'off', 'Not built yet'),
('U', 'Role TBD — candidate: dedicated queue manager',
 'TBD', 'off', 'Not built yet');
