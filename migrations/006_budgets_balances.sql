-- Migration 006 — budgets + balances (v5 -> v6 user_version)
--
-- Applies to an EXISTING user_version-5 database in place. Safe to run
-- repeatedly: tables/indexes use IF NOT EXISTS, the account/budget
-- seeds use INSERT OR IGNORE on name, the settings seeds use
-- INSERT OR IGNORE on key. No rows are deleted or rewritten.
--
-- Run with:  python migrate.py [--db PATH]
-- which applies this file's statements and stamps PRAGMA user_version = 6.
--
-- What changes:
--   * accounts — one row per place money lives: name (UNIQUE), type
--     (main / savings / credit / linked / wallet), balance, currency
--     (default GBP), notes. Seeded with Wenura's real balances as of
--     2026-11-30 (after that day's spending — the seeded balances are
--     already post-spend, so existing transactions are NEVER deducted
--     again). He consolidated everything into the one Savings pot on
--     the evening of 30 Nov: Revolut Savings 2195.71 (= 120.72 old
--     pots + 2074.42 Lloyds + 0.28 main + 0.29 joint) and every other
--     account 0.00 except PayPal 1.54 and Aqua Credit Card 0.00.
--     The planned top-ups (£67.50 Savings -> Personal Budget and
--     £135.00 Savings -> Combined Budget) are NOT pre-applied — he
--     records them himself via the Transfers form once this is live.
--   * budgets — one row per daily budget: name (UNIQUE), categories
--     (comma-separated transaction categories), daily_target (nullable),
--     pot_account_id (nullable FK to accounts — the savings pot the
--     money comes from), rollover_account_id (nullable FK — where
--     unspent daily budget rolls over to), period_start / period_end
--     (YYYY-MM-DD). Seeded with the first budget period
--     2026-11-30 -> 2026-12-27 (anchored to the salary date, the 28th):
--       Personal Budget — categories "Work food", £2.50/day,
--         pot Revolut Personal Budget, no rollover
--       Combined Budget — categories "Groceries,Eating out,Takeaway",
--         £5.00/day, pot Revolut Combined Budget,
--         rollover Revolut Combined Extra
--     Credit Budget and Savings are accounts only, not budgets.
--   * transfers — one row per pot-to-pot / pot-to-main move:
--     from_account_id / to_account_id (FKs to accounts), amount,
--     transfer_date (YYYY-MM-DD), note. Creating a transfer updates
--     both balances atomically (the API does the INSERT + both
--     UPDATEs in one commit). Starts empty — no transfer is invented.
--   * transactions.account_id — nullable FK to accounts. A NEW
--     transaction created with a known account_id deducts its amount
--     from that account's balance (spending reduces it; a negative
--     amount adds). Existing transactions keep account_id NULL — their
--     amounts are already reflected in the seeded balances.
--   * settings — budget_anchor_day = 28 (salary date), and the first
--     period: budget_period_start = 2026-11-30,
--     budget_period_end = 2026-12-27. Later periods run 28th -> 27th.
CREATE TABLE IF NOT EXISTS accounts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL UNIQUE,   -- e.g. "Revolut Main"
    type       TEXT    NOT NULL DEFAULT 'main',
                       -- main / savings / credit / linked / wallet
    balance    REAL    NOT NULL DEFAULT 0,
    currency   TEXT    NOT NULL DEFAULT 'GBP',
    notes      TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS budgets (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT    NOT NULL UNIQUE,  -- e.g. "Combined Budget"
    categories          TEXT,    -- comma-separated transaction categories
    daily_target        REAL,    -- £ per day, NULL = no daily target
    pot_account_id      INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    rollover_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    period_start        TEXT,    -- YYYY-MM-DD
    period_end          TEXT,    -- YYYY-MM-DD
    notes               TEXT,
    created_at          TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS transfers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    from_account_id INTEGER NOT NULL REFERENCES accounts(id),
    to_account_id   INTEGER NOT NULL REFERENCES accounts(id),
    amount          REAL    NOT NULL,
    transfer_date   TEXT    NOT NULL,  -- YYYY-MM-DD
    note            TEXT,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_transfers_date ON transfers(transfer_date);
