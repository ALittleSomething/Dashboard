-- Dashboard schema (SQLite) — v10
-- Tables: calorie_entries, transactions, settings, bills, grocery_items,
-- agents, agent_events, upload_queue, agent_messages, agent_tasks,
-- work_days, payslips, accounts, budgets, transfers
--
-- v10 changes vs v9:
--   * upload_queue.claimed_at — when a worker claimed the item
--     (UTC "YYYY-MM-DD HH:MM:SS", stamped by the claim endpoint).
--     The stuck-queue sweeper re-queues `processing` items whose
--     claimed_at is older than ~30 min; NULL is never treated as
--     stuck. Stamped + cleared by POST /api/queue/<id>/claim and
--     POST /api/queue/<id>/requeue.
--
-- v9 changes vs v8:
--   * grocery_items.pack_date — YYYY-MM-DD, the date the item was
--     packed (the Delight Dosa batter's pack date, 25 Nov 2026, used
--     to live only in its notes; migration 009 backfills it).
--   * transfers.rollover_day — YYYY-MM-DD, the day a rollover
--     transfer rolls (only the rollover job sets it), with a UNIQUE
--     (to_account_id, rollover_day) partial index so the same
--     (rollover account, day) can never be rolled twice.
--   * idx_tx_account + idx_calories_date — schema.sql already had
--     them; migration 009 adds them for migrated DBs too.
--   * The prune reads settings agent_events_retention_days (default
--     30) and agent_events_retention_warn_days (default 90); the
--     keys are set via PATCH /api/settings, not seeded, so a fresh
--     DB keeps its 5 settings rows.
--
-- v8 changes vs v7:
--   * bills.payment_method — how a bill is paid, e.g. "Zilch card".
--
--   * transactions.payment_method — the card that was tapped
--     (e.g. "Zilch", "Aqua", "Curve", "Revolut Metal"). Cards are NOT
--     accounts: the accounts stay as the money pots. This is just the
--     card name, recorded so a later effective-price-after-rewards
--     calculation is possible.
--   * transactions.payment_path — the full route the money took, e.g.
--     "Zilch → PayPal+ → Revolut Savings". Free text; the funding
--     account (transactions.account_id) is separate and unchanged.
--   * transactions.reward_rate — the cashback/rewards percentage that
--     applied to this purchase, e.g. 0.5 or 2.0 (Zilch pays 0.5%
--     normally, 2% when enabled in the app and eligible). NULL means
--     no rate was recorded. Earned amount = amount * rate / 100.
--   * No other tables change.
--
-- v6 changes vs v5:
--   * accounts — one row per place money lives: name (unique), type
--     (main / savings / credit / linked / wallet), balance, currency
--     (default GBP), notes. Seeded with Wenura's real balances as of
--     2026-11-30 (already post-spend — existing transactions are never
--     deducted again). He consolidated everything into the one
--     Savings pot that evening: Revolut Savings 2195.71 (= 120.72 old
--     pots + 2074.42 Lloyds + 0.28 main + 0.29 joint) and every other
--     account 0.00 except PayPal 1.54 and Aqua Credit Card 0.00.
--     The planned top-ups (£67.50 Savings -> Personal Budget and
--     £135.00 Savings -> Combined Budget) are NOT pre-applied — he
--     records them himself via the Transfers form once this is live.
--   * budgets — one row per daily budget: name (unique), categories
--     (comma-separated transaction categories), daily_target,
--     pot_account_id / rollover_account_id (nullable FKs to accounts),
--     period_start / period_end. Seeded with the first budget period
--     2026-11-30 -> 2026-12-27 (salary date is the 28th): Personal
--     Budget £2.50/day on "Work food" (pot Revolut Personal Budget),
--     Combined Budget £5.00/day on "Groceries,Eating out,Takeaway"
--     (pot Revolut Combined Budget, rollover Revolut Combined Extra).
--   * transfers — pot-to-pot / pot-to-main moves: from_account_id,
--     to_account_id, amount, transfer_date, note. Starts empty.
--   * transactions.account_id — nullable FK to accounts. A NEW
--     transaction created with a known account_id deducts its amount
--     from that account's balance.
--   * settings — budget_anchor_day = 28, budget_period_start =
--     2026-11-30, budget_period_end = 2026-12-27.
--   * Indexes on the columns the UI/API filter on.
--   * WAL mode is enabled by the app/seed/migrate connections (see
--     app.py connect_db), not here — PRAGMA journal_mode is per-connection.
--
-- Fresh installs: run this file (app.py init_db / seed.py do it).
-- Existing v6 databases: run migrations/007_payment_method.sql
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
    account_id  INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
                                            -- the account that paid (v6)
    payment_method TEXT,                    -- card tapped, e.g. Zilch (v7)
    payment_path   TEXT,                    -- full route, e.g. Zilch → PayPal+ → Revolut Savings (v7)
    reward_rate REAL,                       -- cashback % that applied, e.g. 0.5 or 2.0 (v7)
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
    pack_date   TEXT,                       -- YYYY-MM-DD, date packed (v9)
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
    payment_method TEXT,                    -- how it is paid, e.g. "Zilch card"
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
    claimed_at     TEXT,                       -- when a worker claimed it (v10); the sweeper re-queues `processing` items with a stale claimed_at
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_agent_events_created ON agent_events(created_at);
CREATE INDEX IF NOT EXISTS idx_upload_queue_status  ON upload_queue(status);
CREATE INDEX IF NOT EXISTS idx_agent_messages_created ON agent_messages(created_at);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status);

-- Work tracking (v5): one row per day worked. work_minutes is computed
-- server-side (end minus start minus break) and stored, so the UI/API
-- never re-derive it from the times. transport_status is one of
-- covered / not_covered / unknown. 25 Nov 2026 is 'unknown': first
-- day, no ticket record exists for it — never invented as covered.
CREATE TABLE IF NOT EXISTS work_days (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    work_date        TEXT    NOT NULL UNIQUE,
    weekday          TEXT,
    start_time       TEXT    NOT NULL DEFAULT '09:00',
    end_time         TEXT    NOT NULL DEFAULT '17:30',
    break_minutes    INTEGER NOT NULL DEFAULT 60,
    work_minutes     INTEGER NOT NULL DEFAULT 450,
    transport_status TEXT    NOT NULL DEFAULT 'unknown',
    ticket_ref       TEXT,
    purchase_id      INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    notes            TEXT,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Payslips (v5): one row per monthly payslip. All money fields are
-- nullable — the structure exists now, figures arrive with the payslip
-- on the 28th of each month (first one due 28 Dec 2026). Starts empty;
-- no payslip figure is ever invented.
CREATE TABLE IF NOT EXISTS payslips (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    pay_month          TEXT    NOT NULL UNIQUE,
    pay_date           TEXT,
    gross_pay          REAL,
    tax                REAL,
    national_insurance REAL,
    pension            REAL,
    other_deductions   REAL,
    net_pay            REAL,
    hours_paid         REAL,
    notes              TEXT,
    created_at         TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_work_days_date ON work_days(work_date);
CREATE INDEX IF NOT EXISTS idx_payslips_month ON payslips(pay_month);

-- Budgets + balances (v6): accounts hold the money, budgets hold the
-- daily targets against transaction categories, transfers move money
-- between accounts. Seeded by migrations/006_budgets_balances.sql
-- (and by app.py init_db on fresh installs) — never invented.
-- First budget period 2026-11-30 -> 2026-12-27, anchored to the
-- salary date (the 28th); later periods run 28th -> 27th.
CREATE TABLE IF NOT EXISTS accounts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL UNIQUE,
    type       TEXT    NOT NULL DEFAULT 'main',
                   -- main / savings / credit / linked / wallet
    balance    REAL    NOT NULL DEFAULT 0,
    currency   TEXT    NOT NULL DEFAULT 'GBP',
    notes      TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS budgets (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT    NOT NULL UNIQUE,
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
    rollover_day    TEXT,              -- YYYY-MM-DD day this transfer rolls; only the rollover job sets it (v9)
    created_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_transfers_date ON transfers(transfer_date);
-- One rollover per (rollover account, day): a duplicate rollover
-- INSERT fails on this index instead of moving the money twice.
-- Partial — plain transfers have rollover_day NULL and are unaffected.
CREATE UNIQUE INDEX IF NOT EXISTS idx_transfers_rollover_unique
    ON transfers(to_account_id, rollover_day)
    WHERE rollover_day IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions(account_id);
