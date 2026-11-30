#!/usr/bin/env python3
"""Apply pending migrations to a dashboard SQLite DB (idempotent).

Usage:
    python migrate.py [--db PATH]

- Applies migrations/001_link_purchases_groceries.sql (v1 -> v2).
- Safe to re-run: checks PRAGMA user_version first (1 = already applied),
  and each step is guarded (column added only if missing, tables/indexes
  use IF NOT EXISTS). Existing rows are never deleted or rewritten.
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
MIGRATION = os.path.join(HERE, "001_link_purchases_groceries.sql")
TARGET_VERSION = 1

STATEMENTS = [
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


def counts(conn):
    out = {}
    for table in ("calorie_entries", "transactions", "grocery_items",
                  "settings", "bills"):
        try:
            out[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except sqlite3.Error:
            out[table] = "n/a (missing)"
    return out


def main():
    ap = argparse.ArgumentParser(description="Migrate dashboard DB to v2")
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
            print("Already at v2 — nothing to do.")
            return
        for label, sql, already in STATEMENTS:
            if already(conn):
                print(f"  skip (already present): {label}")
            else:
                conn.execute(sql)
                print(f"  applied: {label}")
        conn.execute(f"PRAGMA user_version={TARGET_VERSION}")
        conn.commit()
        after = counts(conn)
        print(f"After:  {after}")
        assert before["calorie_entries"] == after["calorie_entries"], \
            "calorie_entries row count changed!"
        assert before["transactions"] == after["transactions"], \
            "transactions row count changed!"
        assert before["bills"] == after["bills"], "bills row count changed!"
        assert before["settings"] == after["settings"], \
            "settings row count changed!"
        print("Migration 001 applied — v2. Row counts preserved.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
