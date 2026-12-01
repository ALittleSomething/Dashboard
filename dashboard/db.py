#!/usr/bin/env python3
"""SQLite access: connections, per-request handle, first-run seeding.

`init_db` creates the schema and seeds the defaults (bills, settings,
work days, agents, accounts, budgets) with INSERT OR IGNORE — it never
overwrites live rows. The seed data itself lives in dashboard/seeds.py.
"""
import os
import sqlite3

from flask import g

from . import config, copy
from .seeds import (
    ACCOUNT_SEED,
    AGENT_SEED,
    BUDGET_SEED,
    BUDGET_SETTINGS,
    CATEGORY_SEED,
    DROPPED_SETTINGS,
    SHOP_SEED,
    WASTE_REASON_SEED,
    WORK_SEED,
)


def connect_db(path):
    """Open a SQLite connection with WAL mode + foreign keys enabled."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # 30 s lock wait: several writers share this one file (Waitress
    # threads, FRIDAY's heartbeat/queue/tasks, the Gmail sync), and
    # sqlite3's 5 s default surfaces as a 500 under contention.
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def get_db():
    if "db" not in g:
        os.makedirs(os.path.dirname(os.path.abspath(config.DB_PATH)), exist_ok=True)
        g.db = connect_db(config.DB_PATH)
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    schema = os.path.join(config.ROOT, "schema.sql")
    conn = connect_db(config.DB_PATH)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(config.DB_PATH)), exist_ok=True)
        with open(schema, encoding="utf-8") as f:
            conn.executescript(f.read())
        # seed defaults if missing (bills + settings; entries come from seed.py)
        for name, payee, due_day, amount, notes in (
            ("Rent", "YPP Lettings", 1, None, copy.BILL_NOTES["Rent"]),
            ("Council Tax", None, 17, None, copy.BILL_NOTES["Council Tax"]),
        ):
            conn.execute(
                "INSERT OR IGNORE INTO bills (name, payee, due_day, amount, notes) "
                "SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS "
                "(SELECT 1 FROM bills WHERE name = ?)",
                (name, payee, due_day, amount, notes, name),
            )
        for key, value in (("daily_calorie_target", ""),
                           ("monthly_budget", ""),
                           ("category_budgets", "{}"),
                           ("contract_hours_per_week", "37.5")):
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                         (key, value))
        # seed the work days if missing (never overwrites live rows) and
        # link covered days to their finance rows by booking ref.
        # A DB without the v5 tables (pre-migration) just skips this.
        # v11: no weekday column (it is the date, spelled out).
        try:
            for work_date, weekday, status, ref, notes in WORK_SEED:
                conn.execute(
                    "INSERT OR IGNORE INTO work_days "
                    "(work_date, start_time, end_time, break_minutes, "
                    " work_minutes, transport_status, ticket_ref, notes) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (work_date, "09:00", "17:30", 60, 450,
                     status, ref, notes))
            conn.execute(
                "UPDATE work_days SET purchase_id = ("
                "  SELECT id FROM transactions"
                "  WHERE note LIKE '%' || ticket_ref || '%' LIMIT 1)"
                " WHERE transport_status = 'covered' AND ticket_ref IS NOT NULL"
                " AND purchase_id IS NULL"
                " AND EXISTS (SELECT 1 FROM transactions"
                "             WHERE note LIKE '%' || ticket_ref || '%')")
        except sqlite3.Error:
            pass  # pre-v5 DB: tables appear with the migration instead
        # seed the agent roster if missing (never overwrites live rows —
        # a heartbeat may already have changed FRIDAY to online).
        for name, role, host, status, task in AGENT_SEED:
            conn.execute(
                "INSERT OR IGNORE INTO agents (name, role, host, status, current_task) "
                "VALUES (?,?,?,?,?)", (name, role, host, status, task))
        # seed the accounts + daily budgets if missing (never overwrites
        # live rows — a balance may already have moved since seeding).
        # A DB without the v6 tables (pre-migration) just skips this.
        # v11: accounts carry opening_balance (= the seeded balance)
        # + opened_at; budgets carry no categories/period columns —
        # the category links live in budget_categories (written from
        # BUDGET_SEED below, resolved against the seeded categories).
        try:
            for name, kind, notes in SHOP_SEED:
                conn.execute(
                    "INSERT OR IGNORE INTO shops (name, kind, notes) "
                    "VALUES (?,?,?)", (name, kind, notes))
            for name, kind, colour in CATEGORY_SEED:
                conn.execute(
                    "INSERT OR IGNORE INTO categories (name, kind, colour) "
                    "VALUES (?,?,?)", (name, kind, colour))
            for (label,) in WASTE_REASON_SEED:
                conn.execute(
                    "INSERT OR IGNORE INTO waste_reasons (label) "
                    "VALUES (?)", (label,))
            for name, type_, balance, notes in ACCOUNT_SEED:
                conn.execute(
                    "INSERT OR IGNORE INTO accounts "
                    "(name, type, balance, opening_balance, opened_at, "
                    " notes) VALUES (?,?,?,?,?,?)",
                    (name, type_, balance, balance, "2026-11-30", notes))
            for name, categories, daily, pot, rollover, start, end, notes \
                    in BUDGET_SEED:
                pot_id = None
                if pot:
                    row = conn.execute(
                        "SELECT id FROM accounts WHERE name = ?",
                        (pot,)).fetchone()
                    pot_id = row[0] if row else None
                roll_id = None
                if rollover:
                    row = conn.execute(
                        "SELECT id FROM accounts WHERE name = ?",
                        (rollover,)).fetchone()
                    roll_id = row[0] if row else None
                conn.execute(
                    "INSERT OR IGNORE INTO budgets "
                    "(name, daily_target, pot_account_id, "
                    " rollover_account_id, notes, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    # created_at is the true creation date (30 Nov —
                    # the first period's start), not the seed run
                    # date: the rollover floor in _rollover_due must
                    # not shift when the seed runs on a later day.
                    (name, daily, pot_id, roll_id, notes, start))
                budget_row = conn.execute(
                    "SELECT id FROM budgets WHERE name = ?",
                    (name,)).fetchone()
                if budget_row:
                    for cat_name in categories.split(","):
                        cat = conn.execute(
                            "SELECT id FROM categories "
                            "WHERE kind = 'transaction' AND name = ?",
                            (cat_name.strip(),)).fetchone()
                        if cat:
                            conn.execute(
                                "INSERT OR IGNORE INTO budget_categories "
                                "(budget_id, category_id) VALUES (?, ?)",
                                (budget_row[0], cat[0]))
            for key, value in BUDGET_SETTINGS:
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, value))
            # Drop settings that used to be seeded but nothing reads
            # (budget_period_start/end): a stale period must not
            # survive anywhere after 28 Dec.
            for key in DROPPED_SETTINGS:
                conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        except sqlite3.Error:
            pass  # pre-v6 DB: tables appear with the migration instead
        conn.commit()
    finally:
        conn.close()


def purchase_exists(db, purchase_id):
    if purchase_id is None:
        return True
    return db.execute("SELECT 1 FROM transactions WHERE id = ?",
                      (purchase_id,)).fetchone() is not None


def get_setting(db, key, default=""):
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def account_exists(db, account_id):
    if account_id is None:
        return True
    return db.execute("SELECT 1 FROM accounts WHERE id = ?",
                      (account_id,)).fetchone() is not None


