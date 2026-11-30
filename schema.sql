-- Dashboard schema (SQLite)
-- Tables: calorie_entries, transactions, settings, bills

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

CREATE INDEX IF NOT EXISTS idx_calories_date ON calorie_entries(entry_date);
CREATE INDEX IF NOT EXISTS idx_tx_date      ON transactions(tx_date);
