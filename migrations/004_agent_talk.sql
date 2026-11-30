-- Migration 004 — agents talk + Ask FRIDAY inbox (v3 -> v4 user_version)
--
-- Applies to an EXISTING user_version-3 database in place (i.e. after
-- migration 003). Safe to run repeatedly: tables use IF NOT EXISTS and
-- columns are added only if missing (the runner guards with
-- PRAGMA table_info). No rows are deleted or rewritten.
--
-- Run with:  python migrate.py [--db PATH]
-- which applies this file's statements and stamps PRAGMA user_version = 4.
--
-- What changes:
--   * agent_messages — the crew's conversation: one row per message
--     between agents (FRIDAY -> JARVIS handoffs, queue work waiting
--     for DUM-E/U, answers to tasks). kind is one of:
--     handoff / note / question / answer / reply. Only real messages
--     are ever stored — nothing is seeded or faked.
--   * agent_tasks — the Ask FRIDAY inbox: Wenura (or JARVIS) asks
--     FRIDAY to do something from the Agents tab; FRIDAY claims it,
--     does it through her whitelisted capabilities and replies.
--     status is one of: pending / working / done / declined.
--     (claim moves pending->working; resolve moves
--     working->done/declined.) requested_by is free text ("Wenura" for
--     the web form).
--   * agent_events.reason + agent_events.detail — FRIDAY's thought
--     triple: event stays the short headline, reason says WHY she did
--     it (plain English), detail holds the evidence / what happened.
--     Both are optional TEXT; older rows simply have NULLs.
CREATE TABLE IF NOT EXISTS agent_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    from_agent TEXT    NOT NULL,
    to_agent   TEXT    NOT NULL,
    kind       TEXT    NOT NULL DEFAULT 'note',
    message    TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS agent_tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent        TEXT    NOT NULL DEFAULT 'FRIDAY',
    request      TEXT    NOT NULL,
    requested_by TEXT,
    status       TEXT    NOT NULL DEFAULT 'pending',
    reply        TEXT,
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT    NOT NULL DEFAULT (datetime('now'))
);

ALTER TABLE agent_events ADD COLUMN reason TEXT;
ALTER TABLE agent_events ADD COLUMN detail TEXT;

CREATE INDEX IF NOT EXISTS idx_agent_messages_created ON agent_messages(created_at);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status);
