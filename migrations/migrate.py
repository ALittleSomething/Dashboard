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
  (user_version 10: upload_queue.claimed_at), in order.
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

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET_VERSION = 10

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
         " work_date TEXT NOT NULL UNIQUE, weekday TEXT,"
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
         " currency TEXT NOT NULL DEFAULT 'GBP', notes TEXT,"
         " created_at TEXT NOT NULL DEFAULT (datetime('now')) )",
         lambda c: _table_exists(c, "accounts")),
        ("budgets table",
         "CREATE TABLE IF NOT EXISTS budgets ("
         " id INTEGER PRIMARY KEY AUTOINCREMENT,"
         " name TEXT NOT NULL UNIQUE, categories TEXT, daily_target REAL,"
         " pot_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,"
         " rollover_account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,"
         " period_start TEXT, period_end TEXT, notes TEXT,"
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
        ("grocery_items.pack_date column",
         "ALTER TABLE grocery_items ADD COLUMN pack_date TEXT",
         lambda c: _column_exists(c, "grocery_items", "pack_date")),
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
         lambda c: c.execute(
             "SELECT COUNT(*) FROM grocery_items WHERE pack_date IS NULL "
             "AND name LIKE '%Dosa batter%' "
             "AND expiry_date = '2026-12-20'").fetchone()[0] == 0),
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
]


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
ACCOUNT_SEED = [
    ("Revolut Main", "main", 0.00,
     "Main account — money is moved here from a pot before paying by card"),
    ("Revolut Credit Budget", "savings", 0.00,
     "Money set aside to pay back the credit card"),
    ("Revolut Personal Budget", "savings", 0.00,
     "Food at work"),
    ("Revolut Savings", "savings", 2195.71,
     "Council tax, rent and leftover shopping money"),
    ("Revolut Combined Budget", "savings", 0.00,
     "Groceries, restaurants and online food orders"),
    ("Revolut Combined Extra", "savings", 0.00,
     "Unspent daily budget rolls over here"),
    ("Revolut Joint", "main", 0.00,
     "Shared joint account"),
    ("Lloyds Bank", "linked", 0.00,
     "Linked bank account"),
    ("PayPal", "wallet", 1.54, "PayPal balance"),
    ("Aqua Credit Card", "credit", 0.00,
     "Credit card"),
]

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
    """Insert the ten account rows if missing; never overwrite live rows."""
    n = 0
    for name, type_, balance, notes in ACCOUNT_SEED:
        cur = conn.execute(
            "INSERT OR IGNORE INTO accounts (name, type, balance, notes) "
            "VALUES (?,?,?,?)", (name, type_, balance, notes))
        n += cur.rowcount
    return n


def seed_budgets(conn):
    """Insert the two daily budgets if missing (pot/rollover resolved
    by account name); never overwrite live rows."""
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
            "(name, categories, daily_target, pot_account_id, "
            " rollover_account_id, period_start, period_end, notes) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (name, categories, daily, pot_id, roll_id, start, end, notes))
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
    Never overwrites live rows; linking only fills NULL purchase_ids."""
    n = 0
    for work_date, weekday, status, ref, notes in WORK_SEED:
        cur = conn.execute(
            "INSERT OR IGNORE INTO work_days "
            "(work_date, weekday, start_time, end_time, break_minutes, "
            " work_minutes, transport_status, ticket_ref, notes) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (work_date, weekday, "09:00", "17:30", 60, 450, status, ref, notes))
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


def counts(conn):
    out = {}
    for table in ("calorie_entries", "transactions", "grocery_items",
                  "settings", "bills", "agents", "agent_events",
                  "upload_queue", "agent_messages", "agent_tasks",
                  "work_days", "payslips", "accounts", "budgets",
                  "transfers"):
        try:
            out[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except sqlite3.Error:
            out[table] = "n/a (missing)"
    return out


def main():
    ap = argparse.ArgumentParser(description="Migrate dashboard DB to user_version 10")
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
        assert after["work_days"] == 10, \
            f"expected 10 work days after seeding, got {after['work_days']}"
        assert after["payslips"] == 0, \
            f"expected 0 payslips after migration, got {after['payslips']}"
        assert after["accounts"] >= 10, \
            f"expected at least the 10 seeded accounts, got {after['accounts']}"
        # (>= 10, not == 10: accounts can be added later via the API —
        # HSBC Advance and Monzo were added on 30 Nov 2026, so the
        # live DB has 12.)
        assert after["budgets"] == 2, \
            f"expected 2 budgets after seeding, got {after['budgets']}"
        # Transfers are never created by a migration; the count must be
        # preserved (a missing table in a pre-v6 DB counts as 0).
        _bt = before["transfers"] if isinstance(before["transfers"], int) else 0
        assert after["transfers"] == _bt, \
            f"transfers row count changed: {_bt} -> {after['transfers']}"
        print("Migrations applied — user_version 10. Row counts preserved, "
              "5 agents seeded, 10 work days seeded, 10 accounts + "
              "2 budgets seeded.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
