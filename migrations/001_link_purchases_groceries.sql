-- Migration 001 — link purchases to food, add groceries (v1 -> v2)
--
-- Applies to an EXISTING v1 database in place. Safe to run repeatedly:
--   * the purchase_id column is added only if it does not exist yet
--     (guarded by migrate.py — SQLite has no ADD COLUMN IF NOT EXISTS),
--   * grocery_items and all indexes use IF NOT EXISTS.
-- No rows are deleted or rewritten; existing calorie entries, bills and
-- settings are preserved exactly. New columns are NULL for old rows.
--
-- Run with:  python migrate.py [--db PATH]
-- which applies this file and stamps PRAGMA user_version = 1.

-- 1. Link food to the purchase it came from
ALTER TABLE calorie_entries ADD COLUMN purchase_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL;

-- 2. Groceries: items from a shop, each with an expiry date + status
CREATE TABLE IF NOT EXISTS grocery_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    quantity    REAL,
    unit        TEXT,
    purchase_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    store       TEXT,
    price       REAL,
    expiry_date TEXT,
    storage     TEXT,
    status      TEXT    NOT NULL DEFAULT 'fresh',
    notes       TEXT,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- 3. Indexes for the columns the UI/API filter on
CREATE INDEX IF NOT EXISTS idx_calories_purchase ON calorie_entries(purchase_id);
CREATE INDEX IF NOT EXISTS idx_grocery_expiry   ON grocery_items(expiry_date);
CREATE INDEX IF NOT EXISTS idx_grocery_status   ON grocery_items(status);
