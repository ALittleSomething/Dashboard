-- Dashboard schema (SQLite) — v4
-- Tables: calorie_entries, transactions, settings, bills, grocery_items,
-- agents, agent_events, upload_queue, agent_messages, agent_tasks
--
-- v4 changes vs v3:
--   * agent_messages — the crew's conversation: one row per message
--     between agents (FRIDAY -> JARVIS handoffs, queue work for
--     DUM-E/U). Only real messages are ever stored — nothing is seeded.
--   * agent_tasks — the Ask FRIDAY inbox: requests from the Agents tab
--     (or JARVIS), claimed and resolved by FRIDAY with a reply.
--   * agent_events.reason + agent_events.detail — FRIDAY's thought
--     triple: event is the short headline, reason says WHY she did it,
--     detail holds the evidence / what happened.
--   * Indexes on the columns the UI/API filter on.
--   * WAL mode is enabled by the app/seed/migrate connections (see
--     app.py connect_db), not here — PRAGMA journal_mode is per-connection.
--
-- Fresh installs: run this file (app.py init_db / seed.py do it).
-- Existing v3 databases: run migrations/004_agent_talk.sql
-- via migrate.py instead — it alters in place and keeps all rows.

CREATE TABLE IF NOT EXISTS calorie_entries (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date          TEXT    NOT NULL,   -- YYYY-MM-DD (date eaten)
    time_eaten          TEXT,               -- HH:MM, time eaten only (no order time)
    weekday             TEXT,
    meal                TEXT,
    brand               TEXT,
    outlet              TEXT,
    address             TEXT,
    item                TEXT    NOT NULL,
    category            TEXT,
    size_portion        TEXT,
    qty                 REAL,
    ingredients         TEXT,
    milk_base           TEXT,
    addons              TEXT,
    other_customisations TEXT,
    energy_kj           REAL,
    kcal                REAL    NOT NULL DEFAULT 0,
    protein_g           REAL,
    carbs_g             REAL,
    sugars_g            REAL,
    fat_g               REAL,
    saturated_fat_g     REAL,
    fibre_g             REAL,
    sodium_mg           REAL,
    salt_g              REAL,
    allergens           TEXT,
    data_confidence     TEXT,               -- Verified / Published / Estimated ...
    nutrition_basis     TEXT,               -- source detail / method
    price_listed        REAL,
    discount            REAL,
    amount_paid         REAL,
    how_paid            TEXT,
    points_shown        REAL,
    points_earned       REAL,
    entry_source        TEXT,
    nutrition_source    TEXT,
    notes               TEXT,
    purchase_id         INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    created_at          TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS transactions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_date     TEXT    NOT NULL,           -- YYYY-MM-DD
    merchant    TEXT    NOT NULL,
    amount      REAL    NOT NULL,           -- always positive = money out
    category    TEXT,
    account     TEXT,                       -- Revolut Metal / Uber Money / ...
    note        TEXT,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS grocery_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,           -- e.g. "Chicken breasts"
    quantity    REAL,                       -- e.g. 1, 500
    unit        TEXT,                       -- e.g. "pack", "g", "kg", "bottle"
    purchase_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    store       TEXT,                       -- shop / place it was bought
    price       REAL,                       -- price of this item (£), or NULL
    expiry_date TEXT,                       -- YYYY-MM-DD, or NULL if unknown
    storage     TEXT,                       -- fridge / freezer / cupboard / ...
    status      TEXT    NOT NULL DEFAULT 'fresh',  -- fresh / used / expired
    notes       TEXT,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT
);

CREATE TABLE IF NOT EXISTS bills (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    payee       TEXT,
    due_day     INTEGER,                    -- day of month (1-31)
    amount      REAL,                       -- NULL = not set yet
    notes       TEXT,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_calories_date     ON calorie_entries(entry_date);
CREATE INDEX IF NOT EXISTS idx_calories_purchase ON calorie_entries(purchase_id);
CREATE INDEX IF NOT EXISTS idx_tx_date          ON transactions(tx_date);
CREATE INDEX IF NOT EXISTS idx_grocery_expiry   ON grocery_items(expiry_date);
CREATE INDEX IF NOT EXISTS idx_grocery_status   ON grocery_items(status);

-- Agents roster: one row per personified agent. status is one of
-- online / working / standby / warning / off. Agents heartbeat their own
-- row (status, current_task, last_seen) via POST /api/agents/heartbeat.
CREATE TABLE IF NOT EXISTS agents (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT    NOT NULL UNIQUE,   -- JARVIS / EDITH / FRIDAY / DUM-E / U
    role         TEXT    NOT NULL,
    host         TEXT,                      -- Muse / S25 Ultra / arc-server / TBD
    status       TEXT    NOT NULL DEFAULT 'off',
    current_task TEXT,
    last_action  TEXT,
    last_seen    TEXT,                      -- YYYY-MM-DD HH:MM:SS, set by heartbeat
    created_at   TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Activity feed: every agent action is one plain line.
-- level is one of: info / warn / alert.
-- reason (why, in plain English) + detail (evidence / what happened)
-- make up FRIDAY's thought triple with the event headline.
CREATE TABLE IF NOT EXISTS agent_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent      TEXT    NOT NULL,
    level      TEXT    NOT NULL DEFAULT 'info',
    event      TEXT    NOT NULL,
    reason     TEXT,
    detail     TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Crew conversation: one row per message between agents.
-- kind is one of: handoff / note / question / answer / reply.
-- Only real messages are ever stored — nothing is seeded or faked.
CREATE TABLE IF NOT EXISTS agent_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    from_agent TEXT    NOT NULL,
    to_agent   TEXT    NOT NULL,
    kind       TEXT    NOT NULL DEFAULT 'note',
    message    TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Ask FRIDAY inbox: requests from the Agents tab (requested_by is
-- free text, "Wenura" for the web form). FRIDAY claims one, does it
-- through her whitelisted capabilities and replies.
-- status is one of: pending / working / done / declined.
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

-- Upload queue: items waiting to be processed into the DB. FRIDAY claims
-- one pending item at a time, analyses its photos with the local vision
-- model, writes the resulting rows through the API and resolves it.
-- status is one of: pending / processing / done / needs_review / failed.
-- payload is JSON text (extra metadata); files is a JSON array of
-- relative paths (from the data dir) of the uploaded images, which live
-- on disk under <data-dir>/uploads/<queue-id>/ and are never committed.
CREATE TABLE IF NOT EXISTS upload_queue (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT    NOT NULL,          -- food / groceries / receipt / other / auto
    source         TEXT,                      -- site upload / chat / ...
    payload        TEXT,
    description    TEXT,                      -- uploader's own words
    files          TEXT,                      -- JSON array of relative paths
    result_summary TEXT,                      -- one line written by the resolving agent
    status         TEXT    NOT NULL DEFAULT 'pending',
    processed_by   TEXT,
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_agent_events_created ON agent_events(created_at);
CREATE INDEX IF NOT EXISTS idx_upload_queue_status  ON upload_queue(status);
CREATE INDEX IF NOT EXISTS idx_agent_messages_created ON agent_messages(created_at);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status);
