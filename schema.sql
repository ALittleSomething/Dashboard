-- Dashboard schema (SQLite) — v11
-- Tables: calorie_entries, transactions, settings, bills,
-- agents, agent_events, upload_queue, agent_messages, agent_tasks,
-- work_days, payslips, accounts, budgets, transfers,
-- shops, categories, products, grocery_batches, grocery_events,
-- waste_reasons, foods, saved_configs, config_addons, recipes,
-- recipe_ingredients, budget_categories, shop_aliases, product_barcodes
-- (grocery_items is gone — replaced by products + grocery_batches +
-- grocery_events; see migration 011)
--
-- v11 changes vs v10 (migration 011, system redesign):
--   * NEW: shops, categories, products, grocery_batches,
--     grocery_events, waste_reasons, foods, saved_configs,
--     config_addons, recipes, recipe_ingredients, budget_categories,
--     shop_aliases, product_barcodes. NOT built: units, food_prices
--     (audit R1/R2 — derivable / a closed set that belongs in code).
--   * grocery_batches has NO qty_remaining / status columns: stock
--     is COMPUTED from grocery_events (audit O1). The
--     grocery_batch_stock VIEW below is the one place that computes
--     it: remaining = qty_bought - SUM(events, converted to the
--     batch unit via product.pack_contents_qty); status is derived
--     (expired if the date passed or nothing remains via
--     expired/wasted events; used if nothing remains via used
--     events; partially_used if some remains and some was used;
--     fresh otherwise). Events of type 'adjusted' are recorded in
--     the log but do NOT move the computed remaining — their sign
--     convention is undefined, so a correction is a manual fix, not
--     an automatic one.
--   * foods holds per-100g AND per-serving macros (audit D1, keep
--     both — packets publish per 100g, menus per serving) and NO
--     salt columns (audit R3): salt = sodium x 0.0025 on display.
--     If a source publishes salt only, store sodium = salt x 400
--     at write time.
--   * saved_configs: no salt_g / energy_kj (R3/R5), no times_used /
--     last_used (R9 — COUNT/MAX over calorie_entries instead).
--   * config_addons: names only, no numeric columns (R8).
--   * recipe_ingredients: no food_id (R10 — nutrition resolves
--     through products.food_id).
--   * products: no default_shop_id (O9 — usual shop is the most
--     frequent shop among the product's batches, computed).
--   * transactions: + shop_id, category_id, related_transfer_id,
--     kind ('spend'/'refund', audit B10). The TEXT account column
--     is gone (R7 — backfilled to account_id in 011, unmatched
--     labels moved into the note first). The TEXT category column
--     is gone (B20 — backfilled to category_id first, unmatched
--     rows NULLed with a note).
--   * calorie_entries: + food_id, config_id, recipe_id, batch_id.
--     Dropped: weekday (R6 — it is the date, spelled out),
--     discount (R4 — listed minus paid), energy_kj (R5 — unread),
--     salt_g (R3). The free-text columns (brand/outlet/address/
--     addons/milk_base/ingredients/size_portion/category) stay for
--     now — that tidy-up is deferred, not part of this migration.
--   * budgets: categories (comma-separated text) and period_start /
--     period_end are gone (replaced by budget_categories; the
--     period is computed live from the salary anchor day, 28th).
--   * work_days: weekday dropped (R6).
--   * accounts: + opening_balance (NULL = unknown, e.g. accounts
--     added later via the API) + opened_at, so the stored balance
--     is fully reconcilable: expected = opening + transfers in -
--     transfers out - transactions (audit O2). Seeded accounts get
--     their 2026-11-30 consolidation values as opening balances.
--   * settings is NOT touched by this migration (the dead period
--     keys are removed by the services worker).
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
    kcal                REAL    NOT NULL DEFAULT 0,
    protein_g           REAL,
    carbs_g             REAL,
    sugars_g            REAL,
    fat_g               REAL,
    saturated_fat_g     REAL,
    fibre_g             REAL,
    sodium_mg           REAL,
    allergens           TEXT,
    data_confidence     TEXT,               -- Verified / Published / Estimated ...
    nutrition_basis     TEXT,               -- source detail / method
    price_listed        REAL,
    amount_paid         REAL,
    how_paid            TEXT,
    points_shown        REAL,
    points_earned       REAL,
    entry_source        TEXT,
    nutrition_source    TEXT,
    notes               TEXT,
    purchase_id         INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    food_id             INTEGER REFERENCES foods(id) ON DELETE SET NULL,   -- v11
    config_id           INTEGER REFERENCES saved_configs(id) ON DELETE SET NULL,  -- v11
    recipe_id           INTEGER REFERENCES recipes(id) ON DELETE SET NULL, -- v11
    batch_id            INTEGER REFERENCES grocery_batches(id) ON DELETE SET NULL,  -- v11
    created_at          TEXT    NOT NULL DEFAULT (datetime('now'))
    -- v11 dropped: weekday (the date, spelled out), energy_kj
    -- (nothing read it), discount (listed - paid), salt_g
    -- (sodium x 0.0025 on display). The snapshot columns above stay:
    -- if the library is corrected later, history must not move.
);

CREATE TABLE IF NOT EXISTS transactions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_date     TEXT    NOT NULL,           -- YYYY-MM-DD
    merchant    TEXT    NOT NULL,
    amount      REAL    NOT NULL,           -- always positive = money out
                                            -- (a refund is a negative amount
                                            -- with kind = 'refund')
    kind        TEXT    NOT NULL DEFAULT 'spend',  -- spend / refund (v11, B10)
    shop_id     INTEGER REFERENCES shops(id) ON DELETE SET NULL,  -- v11
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,  -- v11
    account_id  INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
                                            -- the account that paid (v6)
    payment_method TEXT,                    -- card tapped, e.g. Zilch (v7)
    payment_path   TEXT,                    -- full route, e.g. Zilch → PayPal+ → Revolut Savings (v7)
    reward_rate REAL,                       -- cashback % that applied, e.g. 0.5 or 2.0 (v7)
    related_transfer_id INTEGER REFERENCES transfers(id) ON DELETE SET NULL,  -- v11
    refunds_transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,  -- v11 (B10: a refund points at the original purchase)
    note        TEXT,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
    -- v11 dropped: category TEXT (now category_id), account TEXT
    -- (now account_id only — R7/B20).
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
    start_time       TEXT    NOT NULL DEFAULT '09:00',
    end_time         TEXT    NOT NULL DEFAULT '17:30',
    break_minutes    INTEGER NOT NULL DEFAULT 60,
    work_minutes     INTEGER NOT NULL DEFAULT 450,
    transport_status TEXT    NOT NULL DEFAULT 'unknown',
    ticket_ref       TEXT,
    purchase_id      INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    notes            TEXT,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now'))
    -- v11 dropped: weekday (it is the date, spelled out).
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
    opening_balance REAL,               -- v11 (O2): balance at the
                   -- time the account was opened/seeded; NULL =
                   -- unknown (e.g. added later via the API). The
                   -- stored balance is a cache: expected = opening
                   -- + transfers in - transfers out - transactions.
    opened_at  TEXT,                    -- v11: YYYY-MM-DD the account
                   -- was opened/seeded (2026-11-30 for the seeded ones)
    currency   TEXT    NOT NULL DEFAULT 'GBP',
    notes      TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS budgets (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT    NOT NULL UNIQUE,
    daily_target        REAL,    -- £ per day, NULL = no daily target
    pot_account_id      INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    rollover_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    notes               TEXT,
    created_at          TEXT    NOT NULL DEFAULT (datetime('now'))
    -- v11 dropped: categories (now budget_categories) and
    -- period_start / period_end (the period is computed live from
    -- the salary anchor day, 28th).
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

-- ============================================================
-- v11 — system redesign tables (migration 011)
-- ============================================================

-- Shops: one list, shared by money and groceries. Transactions keep
-- their free-text merchant as well (the receipt's exact words) and
-- gain shop_id as the clean link.
CREATE TABLE IF NOT EXISTS shops (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL UNIQUE,   -- e.g. "Tesco"
    kind       TEXT,    -- supermarket / corner shop / market / online /
                        -- takeaway / restaurant / other
    notes      TEXT,
    is_active  INTEGER NOT NULL DEFAULT 1,  -- retire, never hard-delete
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Categories: one editable list for groceries, food and money.
-- kind is grocery / transaction / food; one category serves one
-- kind (enforced in the service layer — SQLite cannot do a
-- cross-table CHECK). The same name may exist under different
-- kinds (UNIQUE(name, kind)): "Drinks" is both a grocery category
-- and a food category, and they are different rows.
CREATE TABLE IF NOT EXISTS categories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    kind       TEXT    NOT NULL,          -- grocery / transaction / food
    colour     TEXT,
    is_active  INTEGER NOT NULL DEFAULT 1,  -- retire, never hard-delete
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (name, kind)
);

-- Products: what a grocery thing IS. Never expires, never gets
-- used up. No default_shop_id (O9 — the usual shop is the most
-- frequent shop among the product's batches, computed).
CREATE TABLE IF NOT EXISTS products (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT    NOT NULL,  -- e.g. "Delight Dosa batter"
    brand               TEXT,
    category_id         INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    food_id             INTEGER REFERENCES foods(id) ON DELETE SET NULL,
    barcode             TEXT,    -- one barcode; more go in product_barcodes
    default_unit        TEXT,    -- pack / item / g / kg / ml / L / bottle / carton
    pack_contents_qty   REAL,    -- how much is inside one pack, e.g. 15 (eggs)
    pack_contents_unit  TEXT,    -- the unit of what's inside, e.g. egg
    notes               TEXT,
    created_at          TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Batches: each actual purchase of a product. NO qty_remaining and
-- NO status columns (O1) — stock is computed from grocery_events;
-- see the grocery_batch_stock VIEW below. The money link
-- (purchase_id) is never deleted when the batch is used or expires.
CREATE TABLE IF NOT EXISTS grocery_batches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id     INTEGER NOT NULL REFERENCES products(id),
    shop_id        INTEGER REFERENCES shops(id) ON DELETE SET NULL,
    purchase_id    INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    qty_bought     REAL    NOT NULL,  -- in `unit`, e.g. 2 (packs)
    unit           TEXT    NOT NULL,  -- pack / carton / item / g / kg
    price_per_unit REAL,               -- £ per unit; NULL = price unknown
    pack_date      TEXT,               -- YYYY-MM-DD, or NULL
    expiry_date    TEXT,               -- YYYY-MM-DD, or NULL = no known expiry
    storage        TEXT,               -- fridge / freezer / cupboard / pantry / other
    notes          TEXT,
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Stock events: everything that happens to a batch. Waste is not a
-- table — it is the expired + wasted rows here. event_type is used /
-- expired / wasted / adjusted / returned (returned: B10).
CREATE TABLE IF NOT EXISTS grocery_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id         INTEGER NOT NULL REFERENCES grocery_batches(id),
    event_type       TEXT    NOT NULL,  -- used / expired / wasted / adjusted / returned
    qty              REAL    NOT NULL,  -- in `unit`
    unit             TEXT    NOT NULL,  -- pack / egg / g — the batch unit
                                        -- or the contents unit, nothing else
    reason_id        INTEGER REFERENCES waste_reasons(id) ON DELETE SET NULL,
    reason_note      TEXT,    -- free text when the reason is "other"
    calorie_entry_id INTEGER REFERENCES calorie_entries(id) ON DELETE SET NULL,
    event_date       TEXT    NOT NULL,  -- YYYY-MM-DD
    created_by       TEXT,    -- Wenura / FRIDAY / auto-expire
    created_at       TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Waste reasons: the user-editable "why?" list.
CREATE TABLE IF NOT EXISTS waste_reasons (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    label     TEXT    NOT NULL UNIQUE,
    is_active INTEGER NOT NULL DEFAULT 1
);

-- Foods: the nutrition library. Per-100g AND per-serving macros
-- (D1 — packets publish per 100g, menus per serving; either may be
-- empty). NO salt columns (R3): salt = sodium x 0.0025 on display;
-- if a source publishes salt only, store sodium = salt x 400 at
-- write time. NULL means "unknown", 0 means "zero" — never store 0
-- for unknown (B2/B12).
CREATE TABLE IF NOT EXISTS foods (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    name                    TEXT    NOT NULL,
    brand                   TEXT,
    category_id             INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    barcode                 TEXT    UNIQUE,
    serving_qty             REAL,
    serving_unit            TEXT,    -- oz / piece / g / ml
    kcal_per_100g           REAL,
    protein_per_100g        REAL,
    carbs_per_100g          REAL,
    sugars_per_100g         REAL,
    fat_per_100g            REAL,
    saturated_fat_per_100g  REAL,
    fibre_per_100g          REAL,
    sodium_per_100g         REAL,    -- mg
    kcal_per_serving        REAL,
    protein_per_serving     REAL,
    carbs_per_serving       REAL,
    sugars_per_serving      REAL,
    fat_per_serving         REAL,
    saturated_fat_per_serving REAL,
    fibre_per_serving       REAL,
    sodium_per_serving      REAL,    -- mg
    allergens               TEXT,
    confidence              TEXT,    -- verified / published / estimated
    nutrition_source        TEXT,
    notes                   TEXT,
    is_active               INTEGER NOT NULL DEFAULT 1,  -- retire, never
                        -- hard-delete (audit B15: configs/entries keep
                        -- working off their own snapshots)
    created_at              TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Saved configs: a named, saved version of a food (base food + size
-- + add-ons) with the total nutrition already worked out. No salt_g
-- / energy_kj (R3/R5), no times_used / last_used (R9 — COUNT/MAX
-- over calorie_entries instead).
CREATE TABLE IF NOT EXISTS saved_configs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT    NOT NULL,  -- e.g. "Coffee Shake 16oz + Vanilla Milk + Extra Collagen & Whey"
    food_id          INTEGER NOT NULL REFERENCES foods(id),
    brand            TEXT,
    outlet           TEXT,    -- e.g. "Joe & The Juice, 60 Bold Street"
    size_portion     TEXT,    -- e.g. "16 oz"
    kcal             REAL    NOT NULL,
    protein_g        REAL,
    carbs_g          REAL,
    sugars_g         REAL,
    fat_g            REAL,
    saturated_fat_g  REAL,
    fibre_g          REAL,
    sodium_mg        REAL,
    allergens        TEXT,
    price_listed     REAL,
    confidence       TEXT,    -- verified / published / estimated
    nutrition_source TEXT,
    is_active        INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Add-ons inside a config: names only, no numeric columns (R8 —
-- brands publish the config total, never the per-add-on deltas).
CREATE TABLE IF NOT EXISTS config_addons (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    config_id  INTEGER NOT NULL REFERENCES saved_configs(id),
    addon_name TEXT    NOT NULL,  -- e.g. "Vanilla Milk"
    notes      TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Recipes: home-cooked food with estimated macros, honestly
-- labelled. confidence is almost always 'estimated'.
CREATE TABLE IF NOT EXISTS recipes (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    name               TEXT    NOT NULL,  -- e.g. "Egg fried rice"
    servings           REAL    NOT NULL DEFAULT 1,
    kcal_per_serving   REAL,
    protein_per_serving REAL,
    carbs_per_serving  REAL,
    fat_per_serving    REAL,
    confidence         TEXT    NOT NULL DEFAULT 'estimated',
    estimation_note    TEXT,    -- how the estimate was reached
    notes              TEXT,
    created_at         TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Ingredient lines in a recipe (the working-out). Nutrition
-- resolves through products.food_id — there is no food_id column
-- here (R10).
CREATE TABLE IF NOT EXISTS recipe_ingredients (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_id  INTEGER NOT NULL REFERENCES recipes(id),
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    qty        REAL    NOT NULL,
    unit       TEXT    NOT NULL,  -- egg / g / ml / pack / tsp
    kcal       REAL,               -- this ingredient's kcal in the whole recipe
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Which categories a budget covers. (budget_id, category_id) is the
-- primary key, so the same category cannot be added twice.
CREATE TABLE IF NOT EXISTS budget_categories (
    budget_id   INTEGER NOT NULL REFERENCES budgets(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES categories(id),
    PRIMARY KEY (budget_id, category_id)
);

-- Shop aliases (C2): merchant spellings that mean a shop, so a
-- receipt saying "TESCO STORES 1234" resolves to Tesco and a rename
-- propagates to matching as well as to display.
CREATE TABLE IF NOT EXISTS shop_aliases (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    shop_id    INTEGER NOT NULL REFERENCES shops(id),
    alias      TEXT    NOT NULL UNIQUE,  -- e.g. "TESCO STORES 1234"
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- One product, many barcodes (B1): the same branded product can
-- carry a different barcode per retailer. Lookup checks all of
-- them; the product stays one row and the price history stays whole.
CREATE TABLE IF NOT EXISTS product_barcodes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    barcode    TEXT    NOT NULL,
    shop_id    INTEGER REFERENCES shops(id) ON DELETE SET NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (product_id, barcode)
);

-- Computed stock (O1): the ONE place that turns events into
-- "how much is left". remaining = qty_bought - SUM(events in the
-- batch unit, or in the contents unit converted via
-- product.pack_contents_qty); events in any other unit are rejected
-- at write time and count as 0 here. 'returned' events reduce the
-- remaining like 'used' does (audit B10 — a returned pack leaves
-- stock); 'adjusted' events are log-only and never move it. status
-- is derived:
--   expired        — expiry_date is past, or nothing remains and
--                    an expired/wasted event exists
--   returned       — nothing remains and the reducing events were
--                    all returns
--   used           — nothing remains, all reducing events were used
--   partially_used — something remains, less than bought
--   fresh          — nothing used and the date has not passed
-- A batch with no expiry date can never be 'expired' by date, only
-- by a manual wasted event (B4). NULL expiry sorts last in the UI:
-- ORDER BY expiry_date IS NULL, expiry_date.
-- DROP + CREATE (not IF NOT EXISTS): init_db runs this file on
-- every app start, so a view definition fixed here heals DBs that
-- were already migrated to v11 with the old definition.
DROP VIEW IF EXISTS grocery_batch_stock;
CREATE VIEW grocery_batch_stock AS
SELECT
    b.id AS batch_id,
    b.product_id,
    b.qty_bought,
    b.unit,
    b.expiry_date,
    b.qty_bought - COALESCE(SUM(
        CASE
            WHEN e.unit = b.unit THEN e.qty
            WHEN p.pack_contents_qty IS NOT NULL
                 AND p.pack_contents_qty > 0
                 AND e.unit = p.pack_contents_unit
            THEN e.qty / p.pack_contents_qty
            ELSE 0
        END), 0) AS qty_remaining,
    CASE
        WHEN b.expiry_date IS NOT NULL
             AND b.expiry_date < date('now') THEN 'expired'
        WHEN b.qty_bought - COALESCE(SUM(
            CASE
                WHEN e.unit = b.unit THEN e.qty
                WHEN p.pack_contents_qty IS NOT NULL
                     AND p.pack_contents_qty > 0
                     AND e.unit = p.pack_contents_unit
                THEN e.qty / p.pack_contents_qty
                ELSE 0
            END), 0) <= 0
             AND EXISTS (SELECT 1 FROM grocery_events e2
                         WHERE e2.batch_id = b.id
                           AND e2.event_type IN ('expired', 'wasted'))
        THEN 'expired'
        WHEN b.qty_bought - COALESCE(SUM(
            CASE
                WHEN e.unit = b.unit THEN e.qty
                WHEN p.pack_contents_qty IS NOT NULL
                     AND p.pack_contents_qty > 0
                     AND e.unit = p.pack_contents_unit
                THEN e.qty / p.pack_contents_qty
                ELSE 0
            END), 0) <= 0
             AND EXISTS (SELECT 1 FROM grocery_events e2
                         WHERE e2.batch_id = b.id
                           AND e2.event_type = 'returned')
             AND NOT EXISTS (SELECT 1 FROM grocery_events e2
                             WHERE e2.batch_id = b.id
                               AND e2.event_type IN
                                   ('used', 'expired', 'wasted'))
        THEN 'returned'
        WHEN b.qty_bought - COALESCE(SUM(
            CASE
                WHEN e.unit = b.unit THEN e.qty
                WHEN p.pack_contents_qty IS NOT NULL
                     AND p.pack_contents_qty > 0
                     AND e.unit = p.pack_contents_unit
                THEN e.qty / p.pack_contents_qty
                ELSE 0
            END), 0) <= 0 THEN 'used'
        WHEN COALESCE(SUM(
            CASE
                WHEN e.unit = b.unit THEN e.qty
                WHEN p.pack_contents_qty IS NOT NULL
                     AND p.pack_contents_qty > 0
                     AND e.unit = p.pack_contents_unit
                THEN e.qty / p.pack_contents_qty
                ELSE 0
            END), 0) > 0 THEN 'partially_used'
        ELSE 'fresh'
    END AS status
FROM grocery_batches b
LEFT JOIN products p ON p.id = b.product_id
LEFT JOIN grocery_events e ON e.batch_id = b.id
    AND e.event_type IN ('used', 'expired', 'wasted', 'returned')
GROUP BY b.id;

-- v11 indexes (design §15, as amended by the audit — no food_prices
-- or units indexes; grocery_batches(expiry_date) without status,
-- which no longer exists).
CREATE INDEX IF NOT EXISTS idx_batches_product   ON grocery_batches(product_id);
CREATE INDEX IF NOT EXISTS idx_batches_expiry    ON grocery_batches(expiry_date);
CREATE INDEX IF NOT EXISTS idx_batches_purchase  ON grocery_batches(purchase_id);
CREATE INDEX IF NOT EXISTS idx_events_batch      ON grocery_events(batch_id);
CREATE INDEX IF NOT EXISTS idx_events_type_date  ON grocery_events(event_type, event_date);
CREATE INDEX IF NOT EXISTS idx_foods_barcode     ON foods(barcode);
CREATE INDEX IF NOT EXISTS idx_products_barcode  ON products(barcode);
CREATE INDEX IF NOT EXISTS idx_products_category ON products(category_id);
CREATE INDEX IF NOT EXISTS idx_configs_food      ON saved_configs(food_id);
CREATE INDEX IF NOT EXISTS idx_addons_config     ON config_addons(config_id);
CREATE INDEX IF NOT EXISTS idx_recipe_ing_recipe ON recipe_ingredients(recipe_id);
CREATE INDEX IF NOT EXISTS idx_tx_shop_date      ON transactions(shop_id, tx_date);
CREATE INDEX IF NOT EXISTS idx_tx_category_date  ON transactions(category_id, tx_date);
CREATE INDEX IF NOT EXISTS idx_aliases_shop      ON shop_aliases(shop_id);
CREATE INDEX IF NOT EXISTS idx_barcodes_product  ON product_barcodes(product_id);
CREATE INDEX IF NOT EXISTS idx_barcodes_barcode  ON product_barcodes(barcode);

-- v12 — Tickets tab: routes, route stations, station-pair fares.
-- (Seeded by migration 012; a fresh DB gets the empty tables here.)
CREATE TABLE IF NOT EXISTS ticket_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS ticket_route_stations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id INTEGER NOT NULL REFERENCES ticket_routes(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    station TEXT NOT NULL,
    UNIQUE(route_id, position),
    UNIQUE(route_id, station)
);
CREATE TABLE IF NOT EXISTS ticket_fares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_station TEXT NOT NULL,
    to_station TEXT NOT NULL,
    single_price REAL NOT NULL,
    return_price REAL NOT NULL,
    single_railcard_price REAL,
    return_railcard_price REAL,
    railcard_verified INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    checked_date TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(from_station, to_station)
);
CREATE INDEX IF NOT EXISTS idx_ticket_fares_pair
    ON ticket_fares(from_station, to_station);
CREATE INDEX IF NOT EXISTS idx_ticket_route_stations_route
    ON ticket_route_stations(route_id, position);

-- v13 — Jobs queue: agent work over HTTP long-poll + audit trail.
-- (Migration 013; a fresh DB gets the empty tables here. Payload /
-- result JSON caps and the approval/expiry/stale rules live in
-- dashboard/services/jobs.py; audit detail never holds payload or
-- result content.)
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

-- v14 — Screenshot retention metadata (Migration 014). Bytes live
-- in private files under the data dir, never in result JSON/static.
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
