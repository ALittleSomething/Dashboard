#!/usr/bin/env python3
"""Apply pending migrations to a dashboard SQLite DB (idempotent).

Usage:
    python migrate.py [--db PATH]

- Applies migrations/001_link_purchases_groceries.sql (user_version 1)
  then migrations/002_agents_queue.sql (user_version 2) then
  migrations/003_upload_queue_files.sql (user_version 3) then
  migrations/004_agent_talk.sql (user_version 4) then
  migrations/005_work_tracking.sql (user_version 5) then
  migrations/006_budgets_balances.sql (user_version 6) then
  migrations/007_payment_method.sql (user_version 7) then
  migrations/008_bills_payment_method.sql (user_version 8) then
  migration 009 (user_version 9: grocery pack_date + backfill,
  transfers.rollover_day + unique guard, the two missing indexes)
  then migration 010
  (user_version 10: upload_queue.claimed_at), then migration 011
  (user_version 11: system redesign — shops / categories /
  products / batches / events / foods / configs / recipes, the
  transactions + calorie_entries + budgets + work_days + accounts
  changes, grocery_items dropped; see migrate_011_data below),
  then migration 012 (user_version 12: Tickets tab — ticket_routes /
  ticket_route_stations / ticket_fares, seeded with the verified
  James Street to Ellesmere Port route and its 37 checked fares),
  then migration 013 (user_version 13: jobs queue — jobs /
  job_events for agent work over HTTP long-poll), then migration
  014 (user_version 14: job_screenshots retention metadata).
- Safe to re-run: checks PRAGMA user_version first, and each step is
  guarded (columns added only if missing, columns dropped only if
  present, tables/indexes use IF NOT EXISTS, seeds use
  INSERT OR IGNORE, data backfills check-then-insert). Existing rows
  are never deleted or rewritten, except where migration 011 says
  so in its own report (the grocery_items rows it migrates, and
  the text columns it drops after backfilling them).
- Safe to re-run: checks PRAGMA user_version first, and each step is
  guarded (columns added only if missing, tables/indexes use
  IF NOT EXISTS, agent seed uses INSERT OR IGNORE, work-day seed uses
  INSERT OR IGNORE on work_date, account/budget seeds use INSERT OR
  IGNORE on name). Existing rows are never deleted or rewritten.
- Prints a before/after summary (row counts, new objects) for verification.

BACK UP the live DB before migrating, e.g. on the VPS:
    cp /data/dashboard.db /data/dashboard.db.bak-YYYYMMDD   (inside container)
    # or: docker cp dashboard:/data/dashboard.db ./dashboard.db.bak
"""
import argparse
import os
import sqlite3
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET_VERSION = 14


def _load_seeds():
    """Load dashboard/seeds.py WITHOUT importing the dashboard package.

    dashboard/__init__.py builds the Flask app (and raises without
    DASHBOARD_SECRET_KEY), so a plain `from dashboard.seeds import
    ...` would break standalone migrate runs. Loading the file with a
    stub `dashboard` package in sys.modules executes only seeds.py +
    copy.py, which have no app dependencies. If the real package was
    already imported (e.g. a test imported `app` first), use it.
    seeds.py is the single home for seed data — migrate.py carries no
    literal copy of ACCOUNT_SEED any more (audit O2).
    """
    import importlib.util

    if "dashboard.seeds" in sys.modules:
        return sys.modules["dashboard.seeds"]
    root = os.path.dirname(HERE)  # repo root
    if "dashboard" not in sys.modules:
        pkg = types.ModuleType("dashboard")
        pkg.__path__ = [os.path.join(root, "dashboard")]
        sys.modules["dashboard"] = pkg
    spec = importlib.util.spec_from_file_location(
        "dashboard.seeds", os.path.join(root, "dashboard", "seeds.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dashboard.seeds"] = mod
    spec.loader.exec_module(mod)
    return mod

STATEMENTS_001 = [
    ("calorie_entries.purchase_id column",
     "ALTER TABLE calorie_entries ADD COLUMN purchase_id "
     "INTEGER REFERENCES transactions(id) ON DELETE SET NULL",
     lambda c: "purchase_id" in {
         r[1] for r in c.execute("PRAGMA table_info(calorie_entries)")}),
    ("grocery_items table",
     "CREATE TABLE IF NOT EXISTS grocery_items ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " name TEXT NOT NULL, quantity REAL, unit TEXT,"
     " purchase_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,"
     " store TEXT, price REAL, expiry_date TEXT, storage TEXT,"
     " status TEXT NOT NULL DEFAULT 'fresh', notes TEXT,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
     lambda c: c.execute(
         "SELECT 1 FROM sqlite_master WHERE type='table' AND name='grocery_items'"
     ).fetchone() is not None),
    ("idx_calories_purchase index",
     "CREATE INDEX IF NOT EXISTS idx_calories_purchase "
     "ON calorie_entries(purchase_id)",
     lambda c: c.execute(
         "SELECT 1 FROM sqlite_master WHERE type='index' "
         "AND name='idx_calories_purchase'").fetchone() is not None),
    ("idx_grocery_expiry index",
     "CREATE INDEX IF NOT EXISTS idx_grocery_expiry ON grocery_items(expiry_date)",
     lambda c: c.execute(
         "SELECT 1 FROM sqlite_master WHERE type='index' "
         "AND name='idx_grocery_expiry'").fetchone() is not None),
    ("idx_grocery_status index",
     "CREATE INDEX IF NOT EXISTS idx_grocery_status ON grocery_items(status)",
     lambda c: c.execute(
         "SELECT 1 FROM sqlite_master WHERE type='index' "
         "AND name='idx_grocery_status'").fetchone() is not None),
]

AGENT_SEED = [
    ("JARVIS", "Orchestrator — the one you talk to in Muse chat",
     "Muse", "online", "Available — message me in chat"),
    ("EDITH", "Phone agent — notifications, calls, location on the S25 Ultra",
     "S25 Ultra", "off", "Not built yet"),
    ("FRIDAY", "VPS operations — maintenance, debugging, optimisation, "
     "keeping services up, queue watcher",
     "arc-server", "off", "Not running"),
    ("DUM-E", "Hands / worker — processes upload-queue items into the DB",
     "arc-server", "off", "Not built yet"),
    ("U", "Role TBD — candidate: dedicated queue manager",
     "TBD", "off", "Not built yet"),
]


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


STATEMENTS_002 = [
    ("agents table",
     "CREATE TABLE IF NOT EXISTS agents ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " name TEXT NOT NULL UNIQUE, role TEXT NOT NULL, host TEXT,"
     " status TEXT NOT NULL DEFAULT 'off', current_task TEXT,"
     " last_action TEXT, last_seen TEXT,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
     lambda c: _table_exists(c, "agents")),
    ("agent_events table",
     "CREATE TABLE IF NOT EXISTS agent_events ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " agent TEXT NOT NULL, level TEXT NOT NULL DEFAULT 'info',"
     " event TEXT NOT NULL,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
     lambda c: _table_exists(c, "agent_events")),
    ("upload_queue table",
     "CREATE TABLE IF NOT EXISTS upload_queue ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " kind TEXT NOT NULL, source TEXT, payload TEXT,"
     " status TEXT NOT NULL DEFAULT 'pending', processed_by TEXT,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
     lambda c: _table_exists(c, "upload_queue")),
    ("idx_agent_events_created index",
     "CREATE INDEX IF NOT EXISTS idx_agent_events_created "
     "ON agent_events(created_at)",
     lambda c: c.execute(
         "SELECT 1 FROM sqlite_master WHERE type='index' "
         "AND name='idx_agent_events_created'").fetchone() is not None),
    ("idx_upload_queue_status index",
     "CREATE INDEX IF NOT EXISTS idx_upload_queue_status "
     "ON upload_queue(status)",
     lambda c: c.execute(
         "SELECT 1 FROM sqlite_master WHERE type='index' "
         "AND name='idx_upload_queue_status'").fetchone() is not None),
]

def _column_exists(conn, table, column):
    return column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


STATEMENTS_004 = [
    ("agent_messages table",
     "CREATE TABLE IF NOT EXISTS agent_messages ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,"
     " kind TEXT NOT NULL DEFAULT 'note', message TEXT NOT NULL,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
     lambda c: _table_exists(c, "agent_messages")),
    ("agent_tasks table",
     "CREATE TABLE IF NOT EXISTS agent_tasks ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " agent TEXT NOT NULL DEFAULT 'FRIDAY', request TEXT NOT NULL,"
     " requested_by TEXT, status TEXT NOT NULL DEFAULT 'pending',"
     " reply TEXT,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')),"
     " updated_at TEXT NOT NULL DEFAULT (datetime('now')) )",
     lambda c: _table_exists(c, "agent_tasks")),
    ("agent_events.reason column",
     "ALTER TABLE agent_events ADD COLUMN reason TEXT",
     lambda c: _column_exists(c, "agent_events", "reason")),
    ("agent_events.detail column",
     "ALTER TABLE agent_events ADD COLUMN detail TEXT",
     lambda c: _column_exists(c, "agent_events", "detail")),
    ("idx_agent_messages_created index",
     "CREATE INDEX IF NOT EXISTS idx_agent_messages_created "
     "ON agent_messages(created_at)",
     lambda c: c.execute(
         "SELECT 1 FROM sqlite_master WHERE type='index' "
         "AND name='idx_agent_messages_created'").fetchone() is not None),
    ("idx_agent_tasks_status index",
     "CREATE INDEX IF NOT EXISTS idx_agent_tasks_status "
     "ON agent_tasks(status)",
     lambda c: c.execute(
         "SELECT 1 FROM sqlite_master WHERE type='index' "
         "AND name='idx_agent_tasks_status'").fetchone() is not None),
]


# ------------------------------------------------------------------
# Migration 011 — system redesign (user_version 11)
# ------------------------------------------------------------------
# DDL half: the new tables, the new columns, the computed-stock VIEW
# and the §15 indexes. The data half is migrate_011_data() below and
# runs in the same transaction (see main()). This SQL is the same
# shape as schema.sql — keep the two in sync; the verification
# script (tests run against both) catches drift.
#
# The VIEW is the one place that turns grocery_events into stock
# (audit O1). It must match schema.sql exactly.

VIEW_GROCERY_BATCH_STOCK = """
CREATE VIEW IF NOT EXISTS grocery_batch_stock AS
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
GROUP BY b.id
"""


def _index_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
        (name,)).fetchone() is not None


def _view_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name=?",
        (name,)).fetchone() is not None


def _add_column(table, column, ddl):
    return (f"{table}.{column} column",
            f"ALTER TABLE {table} ADD COLUMN {ddl}",
            lambda c, t=table, col=column: _column_exists(c, t, col))


def _create_table(name, ddl):
    return (f"{name} table",
            f"CREATE TABLE IF NOT EXISTS {name} ({ddl})",
            lambda c, n=name: _table_exists(c, n))


STATEMENTS_011 = [
    _create_table("shops",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " name TEXT NOT NULL UNIQUE, kind TEXT, notes TEXT,"
                  " is_active INTEGER NOT NULL DEFAULT 1,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("categories",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " name TEXT NOT NULL, kind TEXT NOT NULL,"
                  " colour TEXT, is_active INTEGER NOT NULL DEFAULT 1,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now')),"
                  " UNIQUE (name, kind)"),
    _create_table("products",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " name TEXT NOT NULL, brand TEXT,"
                  " category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,"
                  " food_id INTEGER REFERENCES foods(id) ON DELETE SET NULL,"
                  " barcode TEXT, default_unit TEXT,"
                  " pack_contents_qty REAL, pack_contents_unit TEXT,"
                  " notes TEXT,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("grocery_batches",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " product_id INTEGER NOT NULL REFERENCES products(id),"
                  " shop_id INTEGER REFERENCES shops(id) ON DELETE SET NULL,"
                  " purchase_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,"
                  " qty_bought REAL NOT NULL, unit TEXT NOT NULL,"
                  " price_per_unit REAL, pack_date TEXT, expiry_date TEXT,"
                  " storage TEXT, notes TEXT,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("grocery_events",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " batch_id INTEGER NOT NULL REFERENCES grocery_batches(id),"
                  " event_type TEXT NOT NULL, qty REAL NOT NULL,"
                  " unit TEXT NOT NULL,"
                  " reason_id INTEGER REFERENCES waste_reasons(id) ON DELETE SET NULL,"
                  " reason_note TEXT,"
                  " calorie_entry_id INTEGER REFERENCES calorie_entries(id) ON DELETE SET NULL,"
                  " event_date TEXT NOT NULL, created_by TEXT,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("waste_reasons",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " label TEXT NOT NULL UNIQUE,"
                  " is_active INTEGER NOT NULL DEFAULT 1"),
    _create_table("foods",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " name TEXT NOT NULL, brand TEXT,"
                  " category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,"
                  " barcode TEXT UNIQUE, serving_qty REAL, serving_unit TEXT,"
                  " kcal_per_100g REAL, protein_per_100g REAL,"
                  " carbs_per_100g REAL, sugars_per_100g REAL,"
                  " fat_per_100g REAL, saturated_fat_per_100g REAL,"
                  " fibre_per_100g REAL, sodium_per_100g REAL,"
                  " kcal_per_serving REAL, protein_per_serving REAL,"
                  " carbs_per_serving REAL, sugars_per_serving REAL,"
                  " fat_per_serving REAL, saturated_fat_per_serving REAL,"
                  " fibre_per_serving REAL, sodium_per_serving REAL,"
                  " allergens TEXT, confidence TEXT, nutrition_source TEXT,"
                  " notes TEXT, is_active INTEGER NOT NULL DEFAULT 1,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("saved_configs",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " name TEXT NOT NULL,"
                  " food_id INTEGER NOT NULL REFERENCES foods(id),"
                  " brand TEXT, outlet TEXT, size_portion TEXT,"
                  " kcal REAL NOT NULL, protein_g REAL, carbs_g REAL,"
                  " sugars_g REAL, fat_g REAL, saturated_fat_g REAL,"
                  " fibre_g REAL, sodium_mg REAL, allergens TEXT,"
                  " price_listed REAL, confidence TEXT,"
                  " nutrition_source TEXT, is_active INTEGER NOT NULL DEFAULT 1,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("config_addons",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " config_id INTEGER NOT NULL REFERENCES saved_configs(id),"
                  " addon_name TEXT NOT NULL, notes TEXT,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("recipes",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " name TEXT NOT NULL, servings REAL NOT NULL DEFAULT 1,"
                  " kcal_per_serving REAL, protein_per_serving REAL,"
                  " carbs_per_serving REAL, fat_per_serving REAL,"
                  " confidence TEXT NOT NULL DEFAULT 'estimated',"
                  " estimation_note TEXT, notes TEXT,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("recipe_ingredients",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " recipe_id INTEGER NOT NULL REFERENCES recipes(id),"
                  " product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,"
                  " qty REAL NOT NULL, unit TEXT NOT NULL, kcal REAL,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("budget_categories",
                  "budget_id INTEGER NOT NULL REFERENCES budgets(id) ON DELETE CASCADE,"
                  " category_id INTEGER NOT NULL REFERENCES categories(id),"
                  " PRIMARY KEY (budget_id, category_id)"),
    _create_table("shop_aliases",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " shop_id INTEGER NOT NULL REFERENCES shops(id),"
                  " alias TEXT NOT NULL UNIQUE,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now'))"),
    _create_table("product_barcodes",
                  "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                  " product_id INTEGER NOT NULL REFERENCES products(id),"
                  " barcode TEXT NOT NULL,"
                  " shop_id INTEGER REFERENCES shops(id) ON DELETE SET NULL,"
                  " created_at TEXT NOT NULL DEFAULT (datetime('now')),"
                  " UNIQUE (product_id, barcode)"),
    _add_column("transactions", "shop_id",
                "shop_id INTEGER REFERENCES shops(id) ON DELETE SET NULL"),
    _add_column("transactions", "category_id",
                "category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL"),
    _add_column("transactions", "related_transfer_id",
                "related_transfer_id INTEGER REFERENCES transfers(id) ON DELETE SET NULL"),
    _add_column("transactions", "refunds_transaction_id",
                "refunds_transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL"),
    _add_column("transactions", "kind",
                "kind TEXT NOT NULL DEFAULT 'spend'"),
    _add_column("calorie_entries", "food_id",
                "food_id INTEGER REFERENCES foods(id) ON DELETE SET NULL"),
    _add_column("calorie_entries", "config_id",
                "config_id INTEGER REFERENCES saved_configs(id) ON DELETE SET NULL"),
    _add_column("calorie_entries", "recipe_id",
                "recipe_id INTEGER REFERENCES recipes(id) ON DELETE SET NULL"),
    _add_column("calorie_entries", "batch_id",
                "batch_id INTEGER REFERENCES grocery_batches(id) ON DELETE SET NULL"),
    _add_column("accounts", "opening_balance",
                "opening_balance REAL"),
    _add_column("accounts", "opened_at",
                "opened_at TEXT"),
    ("grocery_batch_stock view", VIEW_GROCERY_BATCH_STOCK,
     lambda c: _view_exists(c, "grocery_batch_stock")),
] + [
    (f"{name} index",
     f"CREATE INDEX IF NOT EXISTS {name} ON {table}({cols})",
     lambda c, n=name: _index_exists(c, n))
    for name, table, cols in (
        ("idx_batches_product", "grocery_batches", "product_id"),
        ("idx_batches_expiry", "grocery_batches", "expiry_date"),
        ("idx_batches_purchase", "grocery_batches", "purchase_id"),
        ("idx_events_batch", "grocery_events", "batch_id"),
        ("idx_events_type_date", "grocery_events", "event_type, event_date"),
        ("idx_foods_barcode", "foods", "barcode"),
        ("idx_products_barcode", "products", "barcode"),
        ("idx_products_category", "products", "category_id"),
        ("idx_configs_food", "saved_configs", "food_id"),
        ("idx_addons_config", "config_addons", "config_id"),
        ("idx_recipe_ing_recipe", "recipe_ingredients", "recipe_id"),
        ("idx_tx_shop_date", "transactions", "shop_id, tx_date"),
        ("idx_tx_category_date", "transactions", "category_id, tx_date"),
        ("idx_aliases_shop", "shop_aliases", "shop_id"),
        ("idx_barcodes_product", "product_barcodes", "product_id"),
        ("idx_barcodes_barcode", "product_barcodes", "barcode"),
    )
]


STATEMENTS_012 = [
    ("ticket_routes table",
     "CREATE TABLE IF NOT EXISTS ticket_routes ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " name TEXT NOT NULL UNIQUE,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
     lambda c: _table_exists(c, "ticket_routes")),
    ("ticket_route_stations table",
     "CREATE TABLE IF NOT EXISTS ticket_route_stations ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " route_id INTEGER NOT NULL REFERENCES ticket_routes(id)"
     " ON DELETE CASCADE,"
     " position INTEGER NOT NULL,"
     " station TEXT NOT NULL,"
     " UNIQUE(route_id, position),"
     " UNIQUE(route_id, station) )",
     lambda c: _table_exists(c, "ticket_route_stations")),
    ("ticket_fares table",
     "CREATE TABLE IF NOT EXISTS ticket_fares ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " from_station TEXT NOT NULL,"
     " to_station TEXT NOT NULL,"
     " single_price REAL NOT NULL,"
     " return_price REAL NOT NULL,"
     " single_railcard_price REAL,"
     " return_railcard_price REAL,"
     " railcard_verified INTEGER NOT NULL DEFAULT 0,"
     " source TEXT,"
     " checked_date TEXT,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')),"
     " updated_at TEXT NOT NULL DEFAULT (datetime('now')),"
     " UNIQUE(from_station, to_station) )",
     lambda c: _table_exists(c, "ticket_fares")),
    ("idx_ticket_fares_pair index",
     "CREATE INDEX IF NOT EXISTS idx_ticket_fares_pair "
     "ON ticket_fares(from_station, to_station)",
     lambda c: _index_exists(c, "idx_ticket_fares_pair")),
    ("idx_ticket_route_stations_route index",
     "CREATE INDEX IF NOT EXISTS idx_ticket_route_stations_route "
     "ON ticket_route_stations(route_id, position)",
     lambda c: _index_exists(c, "idx_ticket_route_stations_route")),
]


STATEMENTS_013 = [
    ("jobs table",
     "CREATE TABLE IF NOT EXISTS jobs ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " agent TEXT NOT NULL DEFAULT 'EDITH',"
     " type TEXT NOT NULL CHECK (type IN ("
     "  'health', 'screenshot', 'antigravity', 'powershell',"
     "  'uia', 'mouse', 'keyboard')),"
     " status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ("
     "  'awaiting_approval', 'pending', 'running',"
     "  'completed', 'failed', 'expired')),"
     " payload TEXT NOT NULL DEFAULT '{}',"
     " result TEXT,"
     " error TEXT,"
     " requires_approval INTEGER NOT NULL DEFAULT 0,"
     " approved INTEGER NOT NULL DEFAULT 0,"
     " approved_at TEXT,"
     " priority INTEGER NOT NULL DEFAULT 0,"
     " timeout_seconds INTEGER NOT NULL DEFAULT 300,"
     " attempts INTEGER NOT NULL DEFAULT 0,"
     " max_attempts INTEGER NOT NULL DEFAULT 3,"
     " claimed_by TEXT,"
     " claimed_at TEXT,"
     " quota_before TEXT,"
     " quota_after TEXT,"
     " quota_reset_at TEXT,"
     " expires_at TEXT NOT NULL,"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')),"
     " updated_at TEXT NOT NULL DEFAULT (datetime('now')),"
     " completed_at TEXT )",
     lambda c: _table_exists(c, "jobs")),
    ("job_events table",
     "CREATE TABLE IF NOT EXISTS job_events ("
     " id INTEGER PRIMARY KEY AUTOINCREMENT,"
     " job_id INTEGER NOT NULL REFERENCES jobs(id)"
     " ON DELETE CASCADE,"
     " event_type TEXT NOT NULL CHECK (event_type IN ("
     "  'created', 'approved', 'claimed', 'completed',"
     "  'failed', 'expired', 'requeued')),"
     " actor TEXT,"
     " detail TEXT NOT NULL DEFAULT '{}',"
     " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
     lambda c: _table_exists(c, "job_events")),
    ("idx_jobs_claim index",
     "CREATE INDEX IF NOT EXISTS idx_jobs_claim "
     "ON jobs(agent, status, priority DESC, id)",
     lambda c: _index_exists(c, "idx_jobs_claim")),
    ("idx_jobs_status_expires index",
     "CREATE INDEX IF NOT EXISTS idx_jobs_status_expires "
     "ON jobs(status, expires_at)",
     lambda c: _index_exists(c, "idx_jobs_status_expires")),
    ("idx_jobs_claimed index",
     "CREATE INDEX IF NOT EXISTS idx_jobs_claimed "
     "ON jobs(status, claimed_at)",
     lambda c: _index_exists(c, "idx_jobs_claimed")),
    ("idx_job_events_job index",
     "CREATE INDEX IF NOT EXISTS idx_job_events_job "
     "ON job_events(job_id, id)",
     lambda c: _index_exists(c, "idx_job_events_job")),
]



STATEMENTS_014 = [
    ("job_screenshots table",
     "CREATE TABLE IF NOT EXISTS job_screenshots ("
     " job_id INTEGER PRIMARY KEY REFERENCES jobs(id)"
     " ON DELETE CASCADE,"
     " agent TEXT NOT NULL, rel_path TEXT NOT NULL,"
     " mime_type TEXT NOT NULL, size_bytes INTEGER NOT NULL,"
     " width INTEGER, height INTEGER, monitor INTEGER,"
     " sha256 TEXT NOT NULL,"
     " status TEXT NOT NULL DEFAULT 'stored'"
     " CHECK (status IN ('stored', 'expired', 'missing')),"
     " created_at TEXT NOT NULL, expires_at TEXT NOT NULL,"
     " deleted_at TEXT )",
     lambda c: _table_exists(c, "job_screenshots")),
    ("idx_job_screenshots_expiry index",
     "CREATE INDEX IF NOT EXISTS idx_job_screenshots_expiry "
     "ON job_screenshots(status, expires_at)",
     lambda c: _index_exists(c, "idx_job_screenshots_expiry")),
]

# (target version, sql file, steps) — applied in order, skipping any
# migration whose version is already reached.
MIGRATIONS = [
    (1, "001_link_purchases_groceries.sql", STATEMENTS_001),
    (2, "002_agents_queue.sql", STATEMENTS_002),
    (3, "003_upload_queue_files.sql", [
        ("upload_queue.description column",
         "ALTER TABLE upload_queue ADD COLUMN description TEXT",
         lambda c: _column_exists(c, "upload_queue", "description")),
        ("upload_queue.files column",
         "ALTER TABLE upload_queue ADD COLUMN files TEXT",
         lambda c: _column_exists(c, "upload_queue", "files")),
        ("upload_queue.result_summary column",
         "ALTER TABLE upload_queue ADD COLUMN result_summary TEXT",
         lambda c: _column_exists(c, "upload_queue", "result_summary")),
    ]),
    (4, "004_agent_talk.sql", STATEMENTS_004),
    (5, "005_work_tracking.sql", [
        ("work_days table",
         "CREATE TABLE IF NOT EXISTS work_days ("
         " id INTEGER PRIMARY KEY AUTOINCREMENT,"
         " work_date TEXT NOT NULL UNIQUE,"
         " start_time TEXT NOT NULL DEFAULT '09:00',"
         " end_time TEXT NOT NULL DEFAULT '17:30',"
         " break_minutes INTEGER NOT NULL DEFAULT 60,"
         " work_minutes INTEGER NOT NULL DEFAULT 450,"
         " transport_status TEXT NOT NULL DEFAULT 'unknown',"
         " ticket_ref TEXT,"
         " purchase_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,"
         " notes TEXT,"
         " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
         lambda c: _table_exists(c, "work_days")),
        ("payslips table",
         "CREATE TABLE IF NOT EXISTS payslips ("
         " id INTEGER PRIMARY KEY AUTOINCREMENT,"
         " pay_month TEXT NOT NULL UNIQUE, pay_date TEXT,"
         " gross_pay REAL, tax REAL, national_insurance REAL,"
         " pension REAL, other_deductions REAL, net_pay REAL,"
         " hours_paid REAL, notes TEXT,"
         " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
         lambda c: _table_exists(c, "payslips")),
        ("idx_work_days_date index",
         "CREATE INDEX IF NOT EXISTS idx_work_days_date ON work_days(work_date)",
         lambda c: c.execute(
             "SELECT 1 FROM sqlite_master WHERE type='index' "
             "AND name='idx_work_days_date'").fetchone() is not None),
        ("idx_payslips_month index",
         "CREATE INDEX IF NOT EXISTS idx_payslips_month ON payslips(pay_month)",
         lambda c: c.execute(
             "SELECT 1 FROM sqlite_master WHERE type='index' "
             "AND name='idx_payslips_month'").fetchone() is not None),
    ]),
    (6, "006_budgets_balances.sql", [
        ("accounts table",
         "CREATE TABLE IF NOT EXISTS accounts ("
         " id INTEGER PRIMARY KEY AUTOINCREMENT,"
         " name TEXT NOT NULL UNIQUE,"
         " type TEXT NOT NULL DEFAULT 'main',"
         " balance REAL NOT NULL DEFAULT 0,"
         " opening_balance REAL, opened_at TEXT,"
         " currency TEXT NOT NULL DEFAULT 'GBP', notes TEXT,"
         " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
         lambda c: _table_exists(c, "accounts")),
        ("budgets table",
         "CREATE TABLE IF NOT EXISTS budgets ("
         " id INTEGER PRIMARY KEY AUTOINCREMENT,"
         " name TEXT NOT NULL UNIQUE, daily_target REAL,"
         " pot_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,"
         " rollover_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,"
         " notes TEXT,"
         " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
         lambda c: _table_exists(c, "budgets")),
        ("transfers table",
         "CREATE TABLE IF NOT EXISTS transfers ("
         " id INTEGER PRIMARY KEY AUTOINCREMENT,"
         " from_account_id INTEGER NOT NULL REFERENCES accounts(id),"
         " to_account_id INTEGER NOT NULL REFERENCES accounts(id),"
         " amount REAL NOT NULL, transfer_date TEXT NOT NULL, note TEXT,"
         " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
         lambda c: _table_exists(c, "transfers")),
        ("transactions.account_id column",
         "ALTER TABLE transactions ADD COLUMN account_id "
         "INTEGER REFERENCES accounts(id) ON DELETE SET NULL",
         lambda c: _column_exists(c, "transactions", "account_id")),
        ("idx_transfers_date index",
         "CREATE INDEX IF NOT EXISTS idx_transfers_date "
         "ON transfers(transfer_date)",
         lambda c: c.execute(
             "SELECT 1 FROM sqlite_master WHERE type='index' "
             "AND name='idx_transfers_date'").fetchone() is not None),
    ]),
    (7, "007_payment_method.sql", [
        ("transactions.payment_method column",
         "ALTER TABLE transactions ADD COLUMN payment_method TEXT",
         lambda c: _column_exists(c, "transactions", "payment_method")),
        ("transactions.payment_path column",
         "ALTER TABLE transactions ADD COLUMN payment_path TEXT",
         lambda c: _column_exists(c, "transactions", "payment_path")),
        ("transactions.reward_rate column",
         "ALTER TABLE transactions ADD COLUMN reward_rate REAL",
         lambda c: _column_exists(c, "transactions", "reward_rate")),
    ]),
    (8, "008_bills_payment_method.sql", [
        ("bills.payment_method column",
         "ALTER TABLE bills ADD COLUMN payment_method TEXT",
         lambda c: _column_exists(c, "bills", "payment_method")),
        ("bills.payment_method backfill from notes",
         "UPDATE bills SET payment_method = "
         "substr(notes, instr(notes, 'charged on ') + 11) "
         "WHERE payment_method IS NULL AND notes LIKE '%charged on %'",
         lambda c: c.execute(
             "SELECT COUNT(*) FROM bills WHERE payment_method IS NULL "
             "AND notes LIKE '%charged on %'").fetchone()[0] == 0),
    ]),
    (9, "009_pack_date_rollover_guard.sql", [
        # Guarded on the table existing as well as the column: a DB
        # built from the v11 schema.sql has no grocery_items table
        # at all (migration 011 drops it), and a v7-shaped test DB
        # built the same way must not crash here either — there is
        # simply no pack date to backfill.
        ("grocery_items.pack_date column",
         "ALTER TABLE grocery_items ADD COLUMN pack_date TEXT",
         lambda c: (not _table_exists(c, "grocery_items")
                    or _column_exists(c, "grocery_items", "pack_date"))),
        # The Delight Dosa batter's pack date (25 Nov 2026) lived
        # only in the item's notes; the item is identified by name +
        # expiry (20 Dec 2026) — the only row that combination can
        # match. Runs once, at the 8 -> 9 upgrade; a later re-run
        # skips the whole migration, so a later dosa purchase with
        # the same expiry is never backfilled by mistake.
        ("grocery_items.pack_date backfill (dosa, 25 Nov 2026)",
         "UPDATE grocery_items SET pack_date = '2026-11-25' "
         "WHERE pack_date IS NULL AND name LIKE '%Dosa batter%' "
         "AND expiry_date = '2026-12-20'",
         lambda c: (not _table_exists(c, "grocery_items")
                    or c.execute(
                        "SELECT COUNT(*) FROM grocery_items WHERE pack_date IS NULL "
                        "AND name LIKE '%Dosa batter%' "
                        "AND expiry_date = '2026-12-20'").fetchone()[0] == 0)),
        ("transfers.rollover_day column",
         "ALTER TABLE transfers ADD COLUMN rollover_day TEXT",
         lambda c: _column_exists(c, "transfers", "rollover_day")),
        # One rollover per (rollover account, day): a duplicate
        # rollover INSERT fails on this index instead of moving the
        # money twice. Partial — plain transfers have rollover_day
        # NULL and are unaffected. Existing rollover rows keep
        # rollover_day NULL (their note still says "Rollover: ...",
        # which _rollover_due matches), so the index builds empty.
        ("idx_transfers_rollover_unique index",
         "CREATE UNIQUE INDEX IF NOT EXISTS "
         "idx_transfers_rollover_unique "
         "ON transfers(to_account_id, rollover_day) "
         "WHERE rollover_day IS NOT NULL",
         lambda c: c.execute(
             "SELECT 1 FROM sqlite_master WHERE type='index' "
             "AND name='idx_transfers_rollover_unique'").fetchone()
             is not None),
        # Missing since v6/v1: schema.sql has them, migrate.py never
        # created them — a migrated DB was only saved by init_db
        # running the whole schema file on container start.
        ("idx_tx_account index",
         "CREATE INDEX IF NOT EXISTS idx_tx_account "
         "ON transactions(account_id)",
         lambda c: c.execute(
             "SELECT 1 FROM sqlite_master WHERE type='index' "
             "AND name='idx_tx_account'").fetchone() is not None),
        ("idx_calories_date index",
         "CREATE INDEX IF NOT EXISTS idx_calories_date "
         "ON calorie_entries(entry_date)",
         lambda c: c.execute(
             "SELECT 1 FROM sqlite_master WHERE type='index' "
             "AND name='idx_calories_date'").fetchone() is not None),
    ]),
    (10, "010_upload_queue_claimed_at.sql", [
        # When a worker claimed the item. The stuck-queue sweeper
        # re-queues `processing` items whose claimed_at is older
        # than ~30 min; a NULL claimed_at is never treated as stuck.
        ("upload_queue.claimed_at column",
         "ALTER TABLE upload_queue ADD COLUMN claimed_at TEXT",
         lambda c: _column_exists(c, "upload_queue", "claimed_at")),
    ]),
    (11, "011_system_redesign.sql", STATEMENTS_011),
    (12, "012_tickets.sql", STATEMENTS_012),
    (13, "013_jobs.sql", STATEMENTS_013),
    (14, "014_job_screenshots.sql", STATEMENTS_014),
]


def _note_append(conn, table, row_id, text):
    """Append a migration note to a row's `note` column (keeps the
    original text — nothing the old column held is silently lost)."""
    row = conn.execute(
        f"SELECT note FROM {table} WHERE id = ?", (row_id,)).fetchone()
    note = row[0] if row else None
    new = (note + " " if note else "") + text
    conn.execute(f"UPDATE {table} SET note = ? WHERE id = ?",
                 (new, row_id))


def _match_shop(conn, store):
    """Resolve a free-text shop name to a shops.id: exact match
    (case-insensitive) first, else the longest shop name the text
    starts with ('SpiceMarket L1' -> SpiceMarket). None if no match.
    Used for the grocery_items.store backfill only; transaction
    merchant matching is exact-only (see migrate_011_data)."""
    if not store:
        return None
    row = conn.execute(
        "SELECT id FROM shops WHERE name = ? COLLATE NOCASE",
        (store.strip(),)).fetchone()
    if row:
        return row[0]
    best = None
    for shop_id, name in conn.execute("SELECT id, name FROM shops"):
        if store.strip().lower().startswith(name.lower()) and (
                best is None or len(name) > len(best[1])):
            best = (shop_id, name)
    return best[0] if best else None


def _get_or_create(conn, table, explicit_id, where_sql, where_params,
                   cols, vals):
    """Get-or-create a row, preferring the design's explicit id so a
    fresh migration lands the documented numbering (food 1, config
    3, recipe 2 ...). Returns (id, created?). If the explicit id is
    already taken by a different row, falls back to a plain insert.
    Safe to re-run: the WHERE lookup finds the row the second time.
    """
    row = conn.execute(
        f"SELECT id FROM {table} WHERE {where_sql}", where_params).fetchone()
    if row:
        return row[0], False
    placeholders = ", ".join(["?"] * (len(vals) + 1))
    if explicit_id is not None:
        cur = conn.execute(
            f"INSERT OR IGNORE INTO {table} (id, {cols}) "
            f"VALUES ({placeholders})", (explicit_id, *vals))
        if cur.rowcount:
            return explicit_id, True
    cur = conn.execute(
        f"INSERT INTO {table} ({cols}) "
        f"VALUES ({', '.join(['?'] * len(vals))})", vals)
    return cur.lastrowid, True


def migrate_011_data(conn):
    """Migration 011, data half. Runs after the 011 DDL statements,
    in the same transaction (main() BEGINs before the statements and
    commits after this returns — a failure anywhere rolls all of 011
    back). Every step is check-then-act, so a crash-and-retry does
    not duplicate rows. Prints the B20 before/after row-count and
    category-coverage report. Returns a dict of counts for main().
    """
    seeds = _load_seeds()
    report = {"created": {}, "linked": {}, "unmatched": {}}
    lines = []
    log = lines.append

    def table_count(name):
        try:
            return conn.execute(
                f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        except sqlite3.Error:
            return "n/a"

    before = {t: table_count(t) for t in (
        "calorie_entries", "transactions", "grocery_items", "accounts",
        "budgets", "work_days", "transfers", "bills")}
    n_tx_cat_text = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE category IS NOT NULL"
        ).fetchone()[0] if _column_exists(
            conn, "transactions", "category") else 0
    log(f"011 before: {before}; transactions with a text category: "
        f"{n_tx_cat_text}, with category_id: "
        f"{conn.execute('SELECT COUNT(*) FROM transactions WHERE category_id IS NOT NULL').fetchone()[0]}")

    # -- 1. seed shops / categories / waste reasons ------------------
    shops = {}
    for name, kind, notes in seeds.SHOP_SEED:
        conn.execute(
            "INSERT OR IGNORE INTO shops (name, kind, notes) "
            "VALUES (?,?,?)", (name, kind, notes))
    for row in conn.execute("SELECT id, name FROM shops"):
        shops[row[1]] = row[0]
    log(f"011 shops seeded: {sorted(shops)}")

    cats = {}   # (kind, name) -> id; name -> id for the first kind seen
    n_cat_skipped = 0
    for name, kind, colour in seeds.CATEGORY_SEED:
        cur = conn.execute(
            "INSERT OR IGNORE INTO categories (name, kind, colour) "
            "VALUES (?,?,?)", (name, kind, colour))
        if not cur.rowcount:
            n_cat_skipped += 1
    for row in conn.execute("SELECT id, name, kind FROM categories"):
        cats[(row[2], row[1])] = row[0]
        cats.setdefault(row[1], row[0])
    n_categories = conn.execute(
        "SELECT COUNT(*) FROM categories").fetchone()[0]
    # UNIQUE(name, kind): all 18 seed rows land, including the
    # food-kind "Drinks"/"Snacks" rows that share a name with the
    # grocery rows. A skipped row here would mean a real seed
    # problem, so report it.
    log(f"011 categories seeded: {n_categories} rows "
        f"({n_cat_skipped} seed rows skipped as duplicates)")

    reasons = {}
    for (label,) in seeds.WASTE_REASON_SEED:
        conn.execute(
            "INSERT OR IGNORE INTO waste_reasons (label) VALUES (?)",
            (label,))
    for row in conn.execute("SELECT id, label FROM waste_reasons"):
        reasons[row[1]] = row[0]
    log(f"011 waste reasons seeded: {sorted(reasons)}")

    # -- 2. transactions: category_id + shop_id backfills ------------
    n_cat = 0
    if _column_exists(conn, "transactions", "category"):
        cur = conn.execute(
            "UPDATE transactions SET category_id = ("
            "  SELECT id FROM categories WHERE kind = 'transaction'"
            "  AND name = transactions.category)"
            " WHERE category IS NOT NULL AND category_id IS NULL"
            " AND EXISTS (SELECT 1 FROM categories"
            "             WHERE kind = 'transaction'"
            "             AND name = transactions.category)")
        n_cat = cur.rowcount
        # Unmatched text categories: NULL the link explicitly and
        # keep the original text in the note, so the drop below
        # loses nothing (B20).
        unmatched = conn.execute(
            "SELECT id, note, category FROM transactions"
            " WHERE category IS NOT NULL AND category_id IS NULL"
            ).fetchall()
        for tx_id, _note, label in unmatched:
            _note_append(
                conn, "transactions", tx_id,
                f"[011: category '{label}' had no matching category "
                f"— left uncategorised]")
        report["unmatched"]["transaction_category"] = len(unmatched)
        log(f"011 transactions.category_id backfilled: {n_cat} matched, "
            f"{len(unmatched)} unmatched (NULL + note)")
    n_shop = conn.execute(
        "UPDATE transactions SET shop_id = ("
        "  SELECT id FROM shops WHERE name = transactions.merchant"
        "  COLLATE NOCASE)"
        " WHERE shop_id IS NULL"
        " AND EXISTS (SELECT 1 FROM shops"
        "             WHERE name = transactions.merchant COLLATE NOCASE)"
        ).rowcount
    log(f"011 transactions.shop_id backfilled: {n_shop} matched "
        f"(case-insensitive exact merchant match only)")

    # -- 3. transactions: account_id backfill from the TEXT label ----
    n_acct = 0
    if _column_exists(conn, "transactions", "account"):
        cur = conn.execute(
            "UPDATE transactions SET account_id = ("
            "  SELECT id FROM accounts WHERE name = transactions.account)"
            " WHERE account_id IS NULL AND account IS NOT NULL"
            " AND EXISTS (SELECT 1 FROM accounts"
            "             WHERE name = transactions.account)")
        n_acct = cur.rowcount
        unmatched = conn.execute(
            "SELECT id, note, account FROM transactions"
            " WHERE account IS NOT NULL AND account_id IS NULL"
            ).fetchall()
        for tx_id, _note, label in unmatched:
            _note_append(
                conn, "transactions", tx_id,
                f"[011: account '{label}' had no matching account "
                f"— left unlinked]")
        report["unmatched"]["transaction_account"] = len(unmatched)
        log(f"011 transactions.account_id backfilled: {n_acct} matched, "
            f"{len(unmatched)} unmatched (NULL + note)")

    # -- 4. grocery_items -> products + batches + events, then drop --
    dosa_batch_id = None
    dosa_product_id = None
    if _table_exists(conn, "grocery_items"):
        gcols = [r[1] for r in conn.execute(
            "PRAGMA table_info(grocery_items)")]
        rows = [dict(zip(gcols, r)) for r in conn.execute(
            "SELECT * FROM grocery_items ORDER BY id").fetchall()]
        for row in rows:
            prod = conn.execute(
                "SELECT id FROM products WHERE name = ?",
                (row["name"],)).fetchone()
            if prod:
                product_id = prod[0]
            else:
                # The one live row is the Delight Dosa batter: its
                # brand / category / shop are known from the design
                # (a grocery row carries no brand column). Any other
                # row gets the generic treatment (no brand, no
                # category, shop from the store text).
                is_dosa = "Dosa batter" in (row["name"] or "")
                brand = "Delight" if is_dosa else None
                cat_id = cats.get(("grocery", "Batter & flour")) \
                    if is_dosa else None
                cur = conn.execute(
                    "INSERT INTO products (name, brand, category_id,"
                    " default_unit, notes) VALUES (?,?,?,?,?)",
                    (row["name"], brand, cat_id, row["unit"],
                     row["notes"]))
                product_id = cur.lastrowid
            shop_id = _match_shop(conn, row["store"])
            # price is per-unit as stored (£2.50/pack for the dosa
            # row, quantity 2, transaction £5.00 total) — NOT divided
            # by quantity.
            existing = conn.execute(
                "SELECT id FROM grocery_batches WHERE product_id = ?"
                " AND purchase_id IS ? AND qty_bought IS ?"
                " AND expiry_date IS ?",
                (product_id, row["purchase_id"], row["quantity"],
                 row["expiry_date"])).fetchone()
            if existing:
                batch_id = existing[0]
            else:
                cur = conn.execute(
                    "INSERT INTO grocery_batches (product_id, shop_id,"
                    " purchase_id, qty_bought, unit, price_per_unit,"
                    " pack_date, expiry_date, storage, notes)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (product_id, shop_id, row["purchase_id"],
                     row["quantity"], row["unit"], row["price"],
                     row["pack_date"], row["expiry_date"], row["storage"],
                     row["notes"]))
                batch_id = cur.lastrowid
            if (row["name"] or "") == "Delight Dosa batter":
                dosa_product_id = product_id
                dosa_batch_id = batch_id
            # The live dosa event: 1 pack used in the dosa dinner
            # (calorie entry 9, 2026-12-02, Wenura). Only for the
            # exact live fingerprint — a test DB's dosa row (no
            # expiry, purchase 7, no entry 9) gets no event.
            if (row["name"] == "Delight Dosa batter"
                    and row["expiry_date"] == "2026-12-20"
                    and row["purchase_id"] == 12):
                entry9 = conn.execute(
                    "SELECT id FROM calorie_entries WHERE id = 9"
                    " AND item LIKE '%Dosa%'").fetchone()
                if entry9:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO grocery_events"
                        " (batch_id, event_type, qty, unit,"
                        "  calorie_entry_id, event_date, created_by)"
                        " SELECT ?, 'used', 1, 'pack', 9, '2026-12-02',"
                        " 'Wenura' WHERE NOT EXISTS (SELECT 1 FROM"
                        " grocery_events WHERE batch_id = ?"
                        " AND event_type = 'used'"
                        " AND calorie_entry_id = 9)",
                        (batch_id, batch_id))
                    if cur.rowcount:
                        log("011 dosa used event created: batch "
                            f"{batch_id}, 1 pack -> entry 9")
        report["created"]["grocery_rows_migrated"] = len(rows)
        log(f"011 grocery_items migrated: {len(rows)} row(s) -> "
            f"products + batches; dosa product {dosa_product_id}, "
            f"batch {dosa_batch_id}")
        conn.execute("DROP TABLE grocery_items")
        log("011 grocery_items dropped")
    else:
        log("011 no grocery_items table — nothing to migrate")

    # -- 5. foods + configs + recipes, linked to the live entries ----
    # Exact matches only: an entry links when its item text matches
    # the food/recipe pattern. Macros come from the first matching
    # entry (the live entry that verified them); a value the entry
    # never had stays NULL — never invented, never 0 for unknown.
    def entry_macros(entry_id):
        row = conn.execute(
            "SELECT protein_g, carbs_g, sugars_g, fat_g,"
            " saturated_fat_g, fibre_g, sodium_mg, allergens,"
            " price_listed FROM calorie_entries WHERE id = ?",
            (entry_id,)).fetchone()
        return tuple(row) if row else (None,) * 9

    def matching_entries(pattern):
        return [r[0] for r in conn.execute(
            "SELECT id FROM calorie_entries WHERE item LIKE ?"
            " ORDER BY id", (pattern,))]

    def make_food(explicit_id, name, brand, serving_qty, serving_unit,
                  confidence, source, pattern, per_100g=None,
                  notes=None, category=None):
        ids = matching_entries(pattern) if pattern else []
        macros = entry_macros(ids[0]) if ids else (None,) * 9
        (protein, carbs, sugars, fat, sat, fibre, sodium,
         allergens, _price) = macros
        category_id = None
        if category:
            cat_row = conn.execute(
                "SELECT id FROM categories WHERE kind = ? AND name = ?",
                category).fetchone()
            category_id = cat_row[0] if cat_row else None
        food_id, created = _get_or_create(
            conn, "foods", explicit_id, "name = ?", (name,),
            "name, brand, category_id, serving_qty, serving_unit,"
            " kcal_per_serving, protein_per_serving, carbs_per_serving,"
            " sugars_per_serving, fat_per_serving,"
            " saturated_fat_per_serving, fibre_per_serving,"
            " sodium_per_serving, allergens, confidence,"
            " nutrition_source, notes",
            (name, brand, category_id, serving_qty, serving_unit,
             None, protein, carbs, sugars, fat, sat, fibre, sodium,
             allergens, confidence, source, notes))
        if category_id is not None:
            # Crash-retry: the row may already exist without the
            # link — fill it when missing, never overwrite a link.
            conn.execute(
                "UPDATE foods SET category_id = ? WHERE id = ?"
                " AND category_id IS NULL", (category_id, food_id))
        if per_100g:
            # Fill when missing, even on a crash-retry where the row
            # already exists but the fill never landed.
            conn.execute(
                "UPDATE foods SET kcal_per_100g = ?,"
                " protein_per_100g = ?, carbs_per_100g = ?,"
                " sugars_per_100g = ?, fat_per_100g = ?,"
                " saturated_fat_per_100g = ?, fibre_per_100g = ?,"
                " sodium_per_100g = ? WHERE id = ?"
                " AND kcal_per_100g IS NULL",
                (*per_100g, food_id))
        # The first matching entry's kcal is the verified per-serving
        # figure (595 / 268 / 323 / 736 / 204 / 260); fill it now
        # that the row exists.
        if ids:
            kcal = conn.execute(
                "SELECT kcal FROM calorie_entries WHERE id = ?",
                (ids[0],)).fetchone()[0]
            conn.execute(
                "UPDATE foods SET kcal_per_serving = ? WHERE id = ?"
                " AND kcal_per_serving IS NULL", (kcal, food_id))
        return food_id, ids

    def make_config(explicit_id, name, food_id, brand, outlet,
                    size_portion, source_entry_id, confidence, source):
        # No source entry (fresh DB) -> no config: a config is a
        # saved version of something actually eaten, with verified
        # totals. kcal is NOT NULL, so there is nothing to insert.
        if not source_entry_id:
            return None, False
        (protein, carbs, sugars, fat, sat, fibre, sodium,
         allergens, price) = entry_macros(source_entry_id)
        kcal = conn.execute(
            "SELECT kcal FROM calorie_entries WHERE id = ?",
            (source_entry_id,)).fetchone()[0]
        config_id, created = _get_or_create(
            conn, "saved_configs", explicit_id, "name = ?", (name,),
            "name, food_id, brand, outlet, size_portion, kcal,"
            " protein_g, carbs_g, sugars_g, fat_g, saturated_fat_g,"
            " fibre_g, sodium_mg, allergens, price_listed, confidence,"
            " nutrition_source",
            (name, food_id, brand, outlet, size_portion, kcal,
             protein, carbs, sugars, fat, sat, fibre, sodium,
             allergens, price, confidence, source))
        return config_id, created

    def make_recipe(explicit_id, name, servings, kcal_per_serving,
                    protein, carbs, fat, confidence, estimation_note):
        recipe_id, created = _get_or_create(
            conn, "recipes", explicit_id, "name = ?", (name,),
            "name, servings, kcal_per_serving, protein_per_serving,"
            " carbs_per_serving, fat_per_serving, confidence,"
            " estimation_note",
            (name, servings, kcal_per_serving, protein, carbs, fat,
             confidence, estimation_note))
        return recipe_id, created

    def link_entries(ids, **links):
        n = 0
        for entry_id in ids:
            sets = ", ".join(f"{k} = ?" for k in links)
            cur = conn.execute(
                f"UPDATE calorie_entries SET {sets} WHERE id = ?",
                (*links.values(), entry_id))
            n += cur.rowcount
        return n

    # Every library row below is created FOR the entries that match
    # it — a fresh DB (no entries) gets no foods, configs or recipes
    # from this migration. Food 7 is the one exception: it belongs
    # to the dosa product, so it is created when the product exists.
    # Food 1 Coffee Shake (16oz, 595 kcal verified) + config 1.
    coffee_ids = matching_entries("%Coffee Shake%")
    if coffee_ids:
        food1, _ = make_food(
            1, "Coffee Shake", "Joe & The Juice", 16, "oz", "verified",
            "Joe & The Juice app nutrition screen", "%Coffee Shake%",
            category=("food", "Drinks"))
        config1, _ = make_config(
            1, "Coffee Shake 16oz + Vanilla Milk + Extra Collagen & Whey",
            food1, "Joe & The Juice", "Joe & The Juice, 60 Bold Street",
            "16 oz", coffee_ids[0],
            "verified", "Joe & The Juice app nutrition screen")
        if config1:
            for addon in ("Vanilla Milk",
                          "Extra Collagen & Whey Protein"):
                conn.execute(
                    "INSERT OR IGNORE INTO config_addons"
                    " (config_id, addon_name)"
                    " SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM"
                    " config_addons WHERE config_id = ?"
                    " AND addon_name = ?)",
                    (config1, addon, config1, addon))
        n = link_entries(coffee_ids, food_id=food1, config_id=config1)
        report["linked"]["coffee_shake"] = n
        log(f"011 food 1 Coffee Shake + config 1: {n} entries linked "
            f"({coffee_ids})")
    else:
        log("011 no Coffee Shake entries — food 1 / config 1 skipped")

    # Food 2 Chicken Cruncher (268 kcal) + config 3.
    cruncher_ids = matching_entries("%Chicken Cruncher%")
    if cruncher_ids:
        food2, _ = make_food(
            2, "Chicken Cruncher", "Popeyes", 1, "piece", "published",
            "Popeyes UK nutrition (current recipe)",
            "%Chicken Cruncher%")
        config3, _ = make_config(
            3, "Chicken Cruncher", food2, "Popeyes", "Popeyes",
            "1 piece", cruncher_ids[0],
            "published", "Popeyes UK nutrition (current recipe)")
        n = link_entries(cruncher_ids, food_id=food2, config_id=config3)
        report["linked"]["chicken_cruncher"] = n
        log(f"011 food 2 Chicken Cruncher + config 3: {n} entries "
            f"linked ({cruncher_ids})")
    else:
        log("011 no Chicken Cruncher entries — food 2 / config 3 skipped")

    # Food 3 Egg fried rice (home-cooked, 260 kcal estimated) +
    # recipe 1 (1 egg 70 + 115g cooked rice 150 + 1 tsp oil 40).
    rice_ids = matching_entries("%Egg fried rice%")
    if rice_ids:
        food3, _ = make_food(
            3, "Egg fried rice", None, 1, "serving", "estimated",
            "Estimated from ingredients", "%Egg fried rice%")
        recipe1, _ = make_recipe(
            1, "Egg fried rice", 1, 260, 6, 40.5, 7.5, "estimated",
            "1 egg + 115 g cooked rice + 1 tsp oil, from foods library")
        for qty, unit, kcal in ((1, "egg", 70), (115, "g", 150),
                                (1, "tsp", 40)):
            conn.execute(
                "INSERT OR IGNORE INTO recipe_ingredients"
                " (recipe_id, product_id, qty, unit, kcal)"
                " SELECT ?, NULL, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM"
                " recipe_ingredients WHERE recipe_id = ? AND qty = ?"
                " AND unit = ? AND kcal = ?)",
                (recipe1, qty, unit, kcal, recipe1, qty, unit, kcal))
        # Entry 7's batch link stays NULL on purpose: stock is manual
        # only, and no batch deduction is invented here.
        n = link_entries(rice_ids, food_id=food3, recipe_id=recipe1)
        report["linked"]["egg_fried_rice"] = n
        log(f"011 food 3 Egg fried rice + recipe 1: {n} entries linked "
            f"({rice_ids}); batch link left NULL (manual-only stock)")
    else:
        log("011 no Egg fried rice entries — food 3 / recipe 1 skipped")

    # Recipe 2 Dosa (8 servings, 140 kcal each) -> entry 9 + batch 1.
    # Per-serving macros are entry 9's totals / 8 (32/8, 208/8,
    # 28/8) — arithmetic on the real entry, not a new estimate.
    dosa_ids = matching_entries("%Dosa%")
    if dosa_ids:
        recipe2, _ = make_recipe(
            2, "Dosa (from Delight batter)", 8, 140, 4, 26, 3.5,
            "estimated",
            "1 pack batter makes about 8 dosas; 140 kcal each from foods library")
        n = 0
        for entry_id in dosa_ids:
            cur = conn.execute(
                "UPDATE calorie_entries SET recipe_id = ?, batch_id = ?"
                " WHERE id = ?", (recipe2, dosa_batch_id, entry_id))
            n += cur.rowcount
        report["linked"]["dosa"] = n
        log(f"011 recipe 2 Dosa: {n} entries linked ({dosa_ids}), "
            f"batch {dosa_batch_id}")
    else:
        log("011 no Dosa entries — recipe 2 skipped")

    # Recipe 3 Roasted channa chutney (1 serving, 180 kcal).
    chutney_ids = matching_entries("%chutney%")
    if chutney_ids:
        recipe3, _ = make_recipe(
            3, "Roasted channa chutney", 1, 180, 7, 14, 10, "estimated",
            "Small bowl (~120g), estimated from Slurrp's chana dal "
            "chutney (154 kcal/serving)")
        n = link_entries(chutney_ids, recipe_id=recipe3)
        report["linked"]["chutney"] = n
        log(f"011 recipe 3 Roasted channa chutney: {n} entries linked "
            f"({chutney_ids})")
    else:
        log("011 no chutney entries — recipe 3 skipped")

    # Food 4 Greggs Cream Éclair (323 kcal, 81g).
    eclair_ids = matching_entries("%clair%")
    if eclair_ids:
        food4, _ = make_food(
            4, "Greggs Cream Éclair", "Greggs", 81, "g", "verified",
            "Greggs app", "%clair%")
        n = link_entries(eclair_ids, food_id=food4)
        report["linked"]["eclair"] = n
        log(f"011 food 4 Greggs Cream Éclair: {n} entries linked "
            f"({eclair_ids})")
    else:
        log("011 no éclair entries — food 4 skipped")

    # Food 5 ODEON Large Mixed Popcorn (736 kcal for the 60% share,
    # ~179g of the 298g tub).
    popcorn_ids = matching_entries("%Popcorn%")
    if popcorn_ids:
        food5, _ = make_food(
            5, "ODEON Large Mixed Popcorn", "ODEON", 179, "g", "published",
            "ODEON nutrition guide (Sept 2026)", "%Popcorn%")
        n = link_entries(popcorn_ids, food_id=food5)
        report["linked"]["popcorn"] = n
        log(f"011 food 5 ODEON Large Mixed Popcorn: {n} entries linked "
            f"({popcorn_ids})")
    else:
        log("011 no Popcorn entries — food 5 skipped")

    # Food 6 Chocolate Puff biscuits (204 kcal for 3 biscuits, 42g).
    # Per-100g is from the pack's own label (486 kcal, protein 6.6,
    # carbs 70, sugars 33, fat 20, sat 10, salt 0.72g -> sodium
    # 288mg by the R3 rule); per-serving is from entry 8. Brand is
    # blank — the pack has no brand name.
    puff_ids = matching_entries("%Chocolate Puff%")
    if puff_ids:
        food6, _ = make_food(
            6, "Chocolate Puff biscuits", None, 3, "biscuits", "verified",
            "Pack nutrition label", "%Chocolate Puff%",
            per_100g=(486, 6.6, 70, 33, 20, 10, None, 288),
            notes="3 biscuits = 42g; 2 biscuits = 28g = 138 kcal")
        n = link_entries(puff_ids, food_id=food6)
        report["linked"]["chocolate_puff"] = n
        log(f"011 food 6 Chocolate Puff biscuits: {n} entries linked "
            f"({puff_ids})")
    else:
        log("011 no Chocolate Puff entries — food 6 skipped")

    # Food 7 Delight Dosa batter (per-100g estimate 150 kcal) —
    # no entry links; it is the dosa product's nutrition.
    if dosa_product_id:
        food7, _ = make_food(
            7, "Delight Dosa batter", "Delight", None, None, "estimated",
            "Packet / estimate — check packet", None,
            per_100g=(150, 4, 28, None, None, None, None, None))
        conn.execute(
            "UPDATE products SET food_id = ? WHERE id = ?",
            (food7, dosa_product_id))
        log(f"011 food 7 Delight Dosa batter linked to product "
            f"{dosa_product_id}")
    else:
        log("011 no dosa product — food 7 skipped")
    report["created"]["foods"] = conn.execute(
        "SELECT COUNT(*) FROM foods").fetchone()[0]
    report["created"]["configs"] = conn.execute(
        "SELECT COUNT(*) FROM saved_configs").fetchone()[0]
    report["created"]["recipes"] = conn.execute(
        "SELECT COUNT(*) FROM recipes").fetchone()[0]

    # -- 6. budget_categories backfill, then drop the dead columns ---
    n_bc = 0
    if _column_exists(conn, "budgets", "categories"):
        for budget_id, _name, categories in conn.execute(
                "SELECT id, name, categories FROM budgets"):
            for cat_name in (categories or "").split(","):
                cat_name = cat_name.strip()
                if not cat_name:
                    continue
                cat_id = cats.get(("transaction", cat_name))
                if cat_id:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO budget_categories"
                        " (budget_id, category_id) VALUES (?, ?)",
                        (budget_id, cat_id))
                    n_bc += cur.rowcount
                else:
                    log(f"011 budget {_name}: category '{cat_name}' "
                        f"has no transaction category — skipped")
    # Fallback for budgets with no links yet (fresh DBs: migration
    # 006 seeds budgets without a categories column, so there is no
    # text to read — the seed data is the source instead).
    for name, categories, _daily, _pot, _roll, _s, _e, _n in BUDGET_SEED:
        row = conn.execute(
            "SELECT id FROM budgets WHERE name = ?", (name,)).fetchone()
        if not row:
            continue
        have = conn.execute(
            "SELECT COUNT(*) FROM budget_categories WHERE budget_id = ?",
            (row[0],)).fetchone()[0]
        if have:
            continue
        for cat_name in categories.split(","):
            cat_id = cats.get(("transaction", cat_name.strip()))
            if cat_id:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO budget_categories"
                    " (budget_id, category_id) VALUES (?, ?)",
                    (row[0], cat_id))
                n_bc += cur.rowcount
    report["created"]["budget_categories"] = conn.execute(
        "SELECT COUNT(*) FROM budget_categories").fetchone()[0]
    log(f"011 budget_categories rows: {report['created']['budget_categories']}")
    for col in ("categories", "period_start", "period_end"):
        if _column_exists(conn, "budgets", col):
            conn.execute(f"ALTER TABLE budgets DROP COLUMN {col}")
            log(f"011 budgets.{col} dropped")

    # -- 7. accounts: opening balances (audit O2) --------------------
    n_open = 0
    for name, _type, balance, _notes in seeds.ACCOUNT_SEED:
        cur = conn.execute(
            "UPDATE accounts SET opening_balance = ?,"
            " opened_at = '2026-11-30' WHERE name = ?"
            " AND opening_balance IS NULL", (balance, name))
        n_open += cur.rowcount
    log(f"011 accounts opening balances set: {n_open} seeded account(s); "
        f"accounts added later via the API keep opening_balance NULL")

    # -- 8. drop the replaced text / redundant columns ---------------
    # (Only now — every backfill above has already read them.)
    for table, col in (
            ("transactions", "category"), ("transactions", "account"),
            ("calorie_entries", "weekday"), ("calorie_entries", "energy_kj"),
            ("calorie_entries", "discount"), ("calorie_entries", "salt_g"),
            ("work_days", "weekday")):
        if _column_exists(conn, table, col):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
            log(f"011 {table}.{col} dropped")
    log("011 kept (deferred tidy-up, not this migration): "
        "calorie_entries brand/outlet/address/addons/milk_base/"
        "ingredients/size_portion/category, nutrition_basis, "
        "entry_source")

    # -- 9. after report ----------------------------------------------
    after = {t: table_count(t) for t in before}
    n_cat_linked = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE category_id IS NOT NULL"
        ).fetchone()[0]
    n_cat_null = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE category_id IS NULL"
        ).fetchone()[0]
    n_cat_null_noted = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE category_id IS NULL"
        " AND note LIKE '%[011:%'").fetchone()[0]
    log(f"011 after: {after}")
    log(f"011 category coverage: {n_cat_linked} transactions have a "
        f"category_id, {n_cat_null} are NULL "
        f"({n_cat_null_noted} of them carry an [011: ...] note — the "
        f"rest never had a text category)")
    stock = None
    if dosa_batch_id:
        stock = conn.execute(
            "SELECT qty_remaining, status FROM grocery_batch_stock"
            " WHERE batch_id = ?", (dosa_batch_id,)).fetchone()
        log(f"011 dosa batch {dosa_batch_id} computed stock: "
            f"{tuple(stock) if stock else None} "
            f"(expect (1.0, 'partially_used'))")
    for line in lines:
        print("  " + line)
    report["after"] = after
    report["category_coverage"] = (n_cat_linked, n_cat_null)
    report["dosa_stock"] = tuple(stock) if stock else None
    return report


def seed_agents(conn):
    """Insert the five roster rows if missing; never overwrite live rows."""
    n = 0
    for name, role, host, status, task in AGENT_SEED:
        cur = conn.execute(
            "INSERT OR IGNORE INTO agents (name, role, host, status, current_task) "
            "VALUES (?,?,?,?,?)", (name, role, host, status, task))
        n += cur.rowcount
    return n


# Wenura's balances as of 2026-11-30, after that day's spending.
# He consolidated everything into the one Savings pot that evening:
# 2195.71 = 120.72 (old pots) + 2074.42 (Lloyds) + 0.28 (main) +
# 0.29 (joint). (name, type, balance, notes) — the seeded balances
# are already post-spend, so existing transactions are NEVER
# deducted again. The planned top-ups (£67.50 Savings -> Personal
# Budget, £135.00 Savings -> Combined Budget) are NOT pre-applied.
# The rows live in dashboard/seeds.py (the single home for seed
# data — audit O2); migrate.py imports them, it does not copy them.
# The seeded balance IS the opening balance: seed_accounts stores
# it in accounts.opening_balance as well, so the stored balance is
# fully reconcilable (expected = opening + movements).

# (name, categories, daily_target, pot account name, rollover account
# name or None, period_start, period_end, notes). First budget period
# 2026-11-30 -> 2026-12-27, anchored to the salary date (the 28th).
BUDGET_SEED = [
    ("Personal Budget", "Work food", 2.50, "Revolut Personal Budget", None,
     "2026-11-30", "2026-12-27", "Own food at work"),
    ("Combined Budget", "Groceries,Eating out,Takeaway", 5.00,
     "Revolut Combined Budget", "Revolut Combined Extra",
     "2026-11-30", "2026-12-27",
     "Groceries, restaurants and online food orders"),
]

# The budget period is derived from the anchor day (28th) at runtime
# (see dashboard/services/finance.py); no period is stored. The old
# budget_period_start / budget_period_end settings were seeded but
# nothing read them, and they went stale after 28 Dec — they are
# deliberately NOT seeded here, and seed_budgets deletes them from
# any DB that still has them (see DROPPED_SETTINGS below).
BUDGET_SETTINGS = [
    ("budget_anchor_day", "28"),
]

# Settings keys that used to be seeded and are now dropped:
# seed_budgets deletes these so no stale value survives anywhere.
DROPPED_SETTINGS = ("budget_period_start", "budget_period_end")


def seed_accounts(conn):
    """Insert the ten account rows if missing; never overwrite live rows.

    opening_balance is the seeded balance (the 2026-11-30
    consolidation values from seeds.py) and opened_at is the day
    they were seeded — so a fresh DB is reconcilable from day one.
    Accounts added later via the API keep opening_balance NULL
    (unknown); migration 011 backfills the seeded ones on live DBs.
    """
    seeds = _load_seeds()
    n = 0
    for name, type_, balance, notes in seeds.ACCOUNT_SEED:
        cur = conn.execute(
            "INSERT OR IGNORE INTO accounts "
            "(name, type, balance, opening_balance, opened_at, notes) "
            "VALUES (?,?,?,?,?,?)",
            (name, type_, balance, balance, "2026-11-30", notes))
        n += cur.rowcount
    return n


def seed_budgets(conn):
    """Insert the two daily budgets if missing (pot/rollover resolved
    by account name); never overwrite live rows.

    v11 shape: no categories / period_start / period_end columns —
    the category links are written by migration 011 (from the
    budgets.categories text where it exists, else from BUDGET_SEED
    by budget name), and the period is computed live from the
    salary anchor day. BUDGET_SEED still carries the category
    strings and the first period dates, because 011's fallback
    needs them.
    """
    n = 0
    for name, categories, daily, pot, rollover, start, end, notes in BUDGET_SEED:
        pot_id = None
        if pot:
            row = conn.execute(
                "SELECT id FROM accounts WHERE name = ?", (pot,)).fetchone()
            pot_id = row[0] if row else None
        roll_id = None
        if rollover:
            row = conn.execute(
                "SELECT id FROM accounts WHERE name = ?", (rollover,)).fetchone()
            roll_id = row[0] if row else None
        cur = conn.execute(
            "INSERT OR IGNORE INTO budgets "
            "(name, daily_target, pot_account_id, "
            " rollover_account_id, notes, created_at) "
            "VALUES (?,?,?,?,?,?)",
            # created_at is the true creation date (30 Nov — the
            # first period's start), not the seed run date: the
            # rollover floor in _rollover_due must not shift when
            # the seed runs on a later day.
            (name, daily, pot_id, roll_id, notes, start))
        n += cur.rowcount
    for key, value in BUDGET_SETTINGS:
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (key, value))
    # Drop settings that used to be seeded but nothing reads
    # (budget_period_start/end): a stale period must not survive
    # anywhere after 28 Dec.
    for key in DROPPED_SETTINGS:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
    return n


# Wenura's Boots shifts so far — all 09:00-17:30, 60 min break,
# 450 work minutes. (work_date, weekday, transport_status, ticket_ref, notes)
# 25 Nov is 'unknown': first day, no ticket record exists for it — never
# invented as covered. November rows have ticket refs but no finance rows,
# so they stay unlinked; December rows link to their transactions by ref.
WORK_SEED = [
    ("2026-11-25", "Wednesday", "unknown", None,
     "First day — no ticket record found"),
    ("2026-11-26", "Thursday", "covered", "N524G8BF", None),
    ("2026-11-27", "Friday", "covered", "43N8TFJ6", None),
    ("2026-11-28", "Saturday", "covered", "93F36KHR", None),
    ("2026-12-01", "Tuesday", "covered", "CX5496LN", None),
    ("2026-12-02", "Wednesday", "covered", "736L8W78", None),
    ("2026-12-03", "Thursday", "covered", "JC8R538C", None),
    ("2026-12-04", "Friday", "covered", "52KBWH2X", None),
    ("2026-12-05", "Saturday", "covered", "TJBR7L2C", None),
    ("2026-12-07", "Monday", "covered", "WFHBFGR3", None),
]


def seed_work_days(conn):
    """Insert the seeded work days if missing; link December rows to
    their finance transactions by booking ref in transactions.note.
    Never overwrites live rows; linking only fills NULL purchase_ids.
    v11: no weekday column (it is the date, spelled out)."""
    n = 0
    for work_date, weekday, status, ref, notes in WORK_SEED:
        cur = conn.execute(
            "INSERT OR IGNORE INTO work_days "
            "(work_date, start_time, end_time, break_minutes, "
            " work_minutes, transport_status, ticket_ref, notes) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (work_date, "09:00", "17:30", 60, 450, status, ref, notes))
        n += cur.rowcount
    # Link covered days to the finance row whose note holds the ref.
    # November refs match nothing (no finance rows) — they stay NULL.
    linked = conn.execute(
        "UPDATE work_days SET purchase_id = ("
        "  SELECT id FROM transactions WHERE note LIKE '%' || ticket_ref || '%' LIMIT 1)"
        " WHERE transport_status = 'covered' AND ticket_ref IS NOT NULL"
        " AND purchase_id IS NULL"
        " AND EXISTS (SELECT 1 FROM transactions"
        "             WHERE note LIKE '%' || ticket_ref || '%')").rowcount
    conn.execute(
        "INSERT OR IGNORE INTO settings (key, value) "
        "VALUES ('contract_hours_per_week', '37.5')")
    return n, linked

# Tickets tab seed (migration 012): the James Street to Ellesmere
# Port route and the 37 station-pair fares checked 7 Dec 2026.
# Railcard prices are stored ONLY for the direct pair (verified
# £4.95 single / £5.05 return); every other railcard fare is
# computed by the finder as 1/3 off rounded down to 5p and
# flagged "estimated". Blank pairs stay absent — never guessed.
TICKET_ROUTE_SEED = "James Street to Ellesmere Port"
TICKET_STATIONS_SEED = [
    'Liverpool James Street',
    'Hamilton Square',
    'Birkenhead Central',
    'Green Lane',
    'Rock Ferry',
    'Bebington',
    'Port Sunlight',
    'Spital',
    'Bromborough Rake',
    'Bromborough',
    'Eastham Rake',
    'Hooton',
    'Little Sutton',
    'Overpool',
    'Ellesmere Port',
]
TICKET_FARE_SEED = [
    ('Liverpool James Street', 'Hamilton Square', 3.95, 4.15, 'traintickets.com; Trainline £3.95 single'),
    ('Liverpool James Street', 'Birkenhead Central', 4, 4.2, 'traintickets.com'),
    ('Liverpool James Street', 'Green Lane', 4.2, 4.4, 'traintickets.com (reverse fare confirmed)'),
    ('Liverpool James Street', 'Rock Ferry', 4.6, 4.8, 'traintickets.com; Trainline £4.60 single'),
    ('Liverpool James Street', 'Bebington', 4.6, 4.8, 'traintickets.com; Trainline £4.60 single'),
    ('Liverpool James Street', 'Port Sunlight', 4.85, 5.05, 'traintickets.com'),
    ('Liverpool James Street', 'Spital', 4.85, 5.05, 'traintickets.com'),
    ('Liverpool James Street', 'Bromborough Rake', 5.3, 5.5, 'traintickets.com; TrainPal £5.30 single'),
    ('Liverpool James Street', 'Bromborough', 5.3, 5.5, 'traintickets.com'),
    ('Liverpool James Street', 'Eastham Rake', 5.6, 5.8, 'traintickets.com; Trainline £5.60 single'),
    ('Liverpool James Street', 'Hooton', 5.6, 5.8, 'traintickets.com; Trainline £5.60 single'),
    ('Liverpool James Street', 'Little Sutton', 7.45, 7.65, 'traintickets.com; Trainline £7.45 single'),
    ('Liverpool James Street', 'Overpool', 7.45, 7.65, "ESTIMATED - TrainPal 'from £7.54' sits between single and return; not directly confirmed"),
    ('Liverpool James Street', 'Ellesmere Port', 7.45, 7.65, 'National Rail (verified 7 Dec). Railcard fares verified: single £4.95, return £5.05 (formula would give £5.10 for the return)'),
    ('Hamilton Square', 'Port Sunlight', 4.2, 4.4, 'traintickets.com'),
    ('Hamilton Square', 'Ellesmere Port', 5.75, 5.95, 'traintickets.com'),
    ('Birkenhead Central', 'Hooton', 5, 5.2, 'traintickets.com; Trainline £5.00 single'),
    ('Birkenhead Central', 'Ellesmere Port', 5.75, 5.95, 'traintickets.com; Southeastern £5.75 single'),
    ('Green Lane', 'Overpool', 5.75, 5.95, 'traintickets.com'),
    ('Green Lane', 'Ellesmere Port', 5.75, 5.95, 'traintickets.com; Southeastern £5.75 single'),
    ('Rock Ferry', 'Port Sunlight', 3.1, 3.3, 'traintickets.com'),
    ('Rock Ferry', 'Hooton', 4.5, 4.7, 'traintickets.com; TrainPal £4.65 est.'),
    ('Rock Ferry', 'Ellesmere Port', 5, 5.2, 'traintickets.com'),
    ('Bebington', 'Bromborough Rake', 3.25, 3.45, 'traintickets.com; Trainline £3.25 single'),
    ('Bebington', 'Eastham Rake', 4.35, 4.55, 'traintickets.com; Trainline £4.35 single'),
    ('Bebington', 'Hooton', 4.35, 4.55, 'traintickets.com; TrainPal £4.38 est.'),
    ('Bebington', 'Overpool', 5, 5.2, 'traintickets.com; TrainPal £5.00 single'),
    ('Bebington', 'Ellesmere Port', 5, 5.2, 'traintickets.com; TrainPal £5.08 est.'),
    ('Port Sunlight', 'Ellesmere Port', 5, 5.2, 'traintickets.com'),
    ('Spital', 'Overpool', 5, 5.2, 'traintickets.com'),
    ('Spital', 'Ellesmere Port', 5, 5.2, 'traintickets.com'),
    ('Bromborough Rake', 'Ellesmere Port', 4.55, 4.75, 'traintickets.com; TrainPal £4.61 est.'),
    ('Bromborough', 'Ellesmere Port', 4.55, 4.75, 'traintickets.com'),
    ('Eastham Rake', 'Ellesmere Port', 3.75, 3.95, 'traintickets.com; Trainline £3.75 single'),
    ('Hooton', 'Ellesmere Port', 3.5, 3.95, 'traintickets.com; TrainPal £3.61 est.'),
    ('Little Sutton', 'Ellesmere Port', 3.5, 3.95, 'traintickets.com; Southeastern £3.50 single; Trainline £3.50 single'),
    ('Overpool', 'Ellesmere Port', 2.6, 2.8, 'traintickets.com; Southeastern £2.60 single'),
]


def seed_tickets(conn):
    """Insert the seeded route + stations + fares if missing.

    Never overwrites live rows: INSERT OR IGNORE on the route
    name and the fare pair. The direct pair carries the
    verified railcard prices; all other railcard prices stay
    NULL so the finder computes them as estimates.
    Returns (routes, stations, fares) new-row counts.
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO ticket_routes (name) VALUES (?)",
        (TICKET_ROUTE_SEED,))
    n_routes = cur.rowcount
    row = conn.execute(
        "SELECT id FROM ticket_routes WHERE name = ?",
        (TICKET_ROUTE_SEED,)).fetchone()
    route_id = row[0]
    n_stations = 0
    for pos, station in enumerate(TICKET_STATIONS_SEED):
        cur = conn.execute(
            "INSERT OR IGNORE INTO ticket_route_stations "
            "(route_id, position, station) VALUES (?,?,?)",
            (route_id, pos, station))
        n_stations += cur.rowcount
    n_fares = 0
    for frm, to, single, ret, source in TICKET_FARE_SEED:
        verified = 1 if (frm, to) == (
            "Liverpool James Street", "Ellesmere Port") else 0
        rc_single = 4.95 if verified else None
        rc_return = 5.05 if verified else None
        cur = conn.execute(
            "INSERT OR IGNORE INTO ticket_fares "
            "(from_station, to_station, single_price, return_price, "
            " single_railcard_price, return_railcard_price, "
            " railcard_verified, source, checked_date) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (frm, to, single, ret, rc_single, rc_return,
             verified, source, "2026-12-07"))
        n_fares += cur.rowcount
    return n_routes, n_stations, n_fares

def counts(conn):
    out = {}
    for table in ("calorie_entries", "transactions", "grocery_items",
                  "settings", "bills", "agents", "agent_events",
                  "upload_queue", "agent_messages", "agent_tasks",
                  "work_days", "payslips", "accounts", "budgets",
                  "transfers", "shops", "categories", "products",
                  "grocery_batches", "grocery_events", "waste_reasons",
                  "foods", "saved_configs", "config_addons", "recipes",
                  "recipe_ingredients", "budget_categories",
                  "shop_aliases", "product_barcodes",
                  "ticket_routes", "ticket_route_stations", "ticket_fares",
                  "jobs", "job_events", "job_screenshots"):
        try:
            out[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except sqlite3.Error:
            out[table] = "n/a (missing)"
    return out


def main():
    ap = argparse.ArgumentParser(
        description=f"Migrate dashboard DB to user_version {TARGET_VERSION}")
    ap.add_argument("--db", default=os.environ.get(
        "DASHBOARD_DB", os.path.join(HERE, "..", "data", "dashboard.db")),
        help="SQLite DB path")
    args = ap.parse_args()
    if not os.path.exists(args.db):
        print(f"ERROR: DB not found: {args.db}", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(args.db)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        # The app sets busy_timeout=30000 in connect_db; the migrator
        # is a standalone runner and used to have none, so a migration
        # run right after a restart could fail on a locked DB while
        # the app was doing its first writes.
        conn.execute("PRAGMA busy_timeout=30000")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        print(f"DB: {args.db}  (schema version {version})")
        before = counts(conn)
        print(f"Before: {before}")
        if version >= TARGET_VERSION:
            print(f"Already at user_version {TARGET_VERSION} — nothing to do.")
            return
        for target, sql_file, statements in MIGRATIONS:
            if version >= target:
                print(f"  skip migration {sql_file} (already at v{target})")
                continue
            print(f"Applying {sql_file} (v{target})...")
            # Migration 011 is one transaction (B20: the column drops
            # and the query switch land together, and a failure
            # anywhere rolls the whole redesign back). BEGIN here so
            # the DDL statements AND the data half below commit (or
            # roll back) together; the loop's commit at the end of
            # this iteration is the single commit. An exception
            # anywhere in this iteration closes the connection
            # without committing, which rolls it all back.
            if target == 11 and not conn.in_transaction:
                conn.execute("BEGIN")
            for label, sql, already in statements:
                if already(conn):
                    print(f"  skip (already present): {label}")
                else:
                    conn.execute(sql)
                    print(f"  applied: {label}")
            if target == 2:
                seeded = seed_agents(conn)
                print(f"  seeded agents: {seeded} new row(s)")
            if target == 5:
                seeded, linked = seed_work_days(conn)
                print(f"  seeded work days: {seeded} new row(s), "
                      f"{linked} linked to finance transactions")
            if target == 6:
                seeded_accts = seed_accounts(conn)
                seeded_budgets = seed_budgets(conn)
                print(f"  seeded accounts: {seeded_accts} new row(s), "
                      f"budgets: {seeded_budgets} new row(s)")
            if target == 11:
                migrate_011_data(conn)
            if target == 12:
                seeded = seed_tickets(conn)
                print(f"  seeded tickets: {seeded[0]} route(s), "
                      f"{seeded[1]} station(s), {seeded[2]} fare(s)")
            conn.execute(f"PRAGMA user_version={target}")
            conn.commit()
            version = target
        after = counts(conn)
        print(f"After:  {after}")
        assert before["calorie_entries"] == after["calorie_entries"], \
            "calorie_entries row count changed!"
        assert before["transactions"] == after["transactions"], \
            "transactions row count changed!"
        assert before["bills"] == after["bills"], "bills row count changed!"
        # settings grows by exactly one row when migration 005 seeds
        # contract_hours_per_week, and by one more row when migration
        # 006 seeds the budget anchor day; the old period start/end
        # settings are no longer seeded (and are deleted if present).
        # The agent_events retention keys are NOT seeded (the prune
        # falls back to 30/90 days when they are missing), so the
        # count must not grow past +2. Anything else is a real change.
        _sb = before["settings"] if isinstance(before["settings"], int) else 0
        assert after["settings"] in (_sb, _sb + 1, _sb + 2), \
            f"settings row count changed unexpectedly: {_sb} -> {after['settings']}"
        assert after["agents"] == 5, \
            f"expected 5 agents after seeding, got {after['agents']}"
        # Work days are seeded (10) by migration 005 on a fresh DB and
        # never created by a later migration, so on an existing DB the
        # count must be preserved exactly — the live DB grows (an 11th
        # day was added 1 Dec 2026), and a hardcoded == 10 fails the
        # whole deploy on live data that is perfectly fine (B20 lesson:
        # never assert an absolute row count for a table users add to).
        _bw = before["work_days"] if isinstance(before["work_days"], int) else 0
        assert after["work_days"] == (_bw if _bw > 0 else 10), \
            f"work_days row count changed: {_bw} -> {after['work_days']}"
        # Payslips are never created by a migration either (first one
        # lands 28 Dec 2026) — preserve, don't hardcode 0.
        _bp = before["payslips"] if isinstance(before["payslips"], int) else 0
        assert after["payslips"] == _bp, \
            f"payslips row count changed: {_bp} -> {after['payslips']}"
        assert after["accounts"] >= 10, \
            f"expected at least the 10 seeded accounts, got {after['accounts']}"
        # (>= 10, not == 10: accounts can be added later via the API —
        # HSBC Advance and Monzo were added on 30 Nov 2026, so the
        # live DB has 12.)
        # Budgets are seeded (2) by migration 006 on a fresh DB and
        # never created by a later migration — preserve on an existing
        # DB (same hardcoded-count trap as work_days above).
        _bb = before["budgets"] if isinstance(before["budgets"], int) else 0
        assert after["budgets"] == (_bb if _bb > 0 else 2), \
            f"budgets row count changed: {_bb} -> {after['budgets']}"
        # Transfers are never created by a migration; the count must be
        # preserved (a missing table in a pre-v6 DB counts as 0).
        _bt = before["transfers"] if isinstance(before["transfers"], int) else 0
        assert after["transfers"] == _bt, \
            f"transfers row count changed: {_bt} -> {after['transfers']}"
        print(f"Migrations applied — user_version {TARGET_VERSION}. "
              "Row counts preserved, "
              f"5 agents seeded, {after['work_days']} work days, "
              f"{after['accounts']} accounts + {after['budgets']} budgets, "
              f"{after['ticket_routes']} ticket route(s) + "
              f"{after['ticket_fares']} fare(s).")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
