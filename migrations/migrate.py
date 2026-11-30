#!/usr/bin/env python3
"""Apply pending migrations to a dashboard SQLite DB (idempotent).

Usage:
    python migrate.py [--db PATH]

- Applies migrations/001_link_purchases_groceries.sql (user_version 1)
  then migrations/002_agents_queue.sql (user_version 2) then
  migrations/003_upload_queue_files.sql (user_version 3) then
  migrations/004_agent_talk.sql (user_version 4), in order.
- Safe to re-run: checks PRAGMA user_version first, and each step is
  guarded (columns added only if missing, tables/indexes use
  IF NOT EXISTS, agent seed uses INSERT OR IGNORE). Existing rows are
  never deleted or rewritten.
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
TARGET_VERSION = 4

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
     "arc-server", "off", "Not running yet — deploy the FRIDAY service"),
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


def counts(conn):
    out = {}
    for table in ("calorie_entries", "transactions", "grocery_items",
                  "settings", "bills", "agents", "agent_events",
                  "upload_queue", "agent_messages", "agent_tasks"):
        try:
            out[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except sqlite3.Error:
            out[table] = "n/a (missing)"
    return out


def main():
    ap = argparse.ArgumentParser(description="Migrate dashboard DB to user_version 4")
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
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        print(f"DB: {args.db}  (schema version {version})")
        before = counts(conn)
        print(f"Before: {before}")
        if version >= TARGET_VERSION:
            print("Already at user_version 4 — nothing to do.")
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
        assert before["settings"] == after["settings"], \
            "settings row count changed!"
        assert after["agents"] == 5, \
            f"expected 5 agents after seeding, got {after['agents']}"
        print("Migrations applied — user_version 4. Row counts preserved, 5 agents seeded.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
