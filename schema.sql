-- Dashboard schema (SQLite) — v2
-- Tables: calorie_entries, transactions, settings, bills, grocery_items
--
-- v2 changes vs v1:
--   * calorie_entries.purchase_id — nullable FK to transactions(id): the
--     purchase the food came from (e.g. buy a burger -> eat the burger).
--   * grocery_items — items from a grocery shop, each with an expiry date
--     and a status (fresh / used / expired), optionally linked to the
--     shopping-trip transaction that bought them.
--   * Indexes on the columns the UI/API filter on.
--   * WAL mode is enabled by the app/seed/migrate connections (see
--     app.py connect_db), not here — PRAGMA journal_mode is per-connection.
--
-- Fresh installs: run this file (app.py init_db / seed.py do it).
-- Existing v1 databases: run migrations/001_link_purchases_groceries.sql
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
