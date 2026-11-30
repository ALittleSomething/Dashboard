#!/usr/bin/env python3
"""Seed the dashboard SQLite DB from the calorie log spreadsheet.

Usage:
    python seed.py [path/to/calories-log.xlsx] [--db PATH] [--force]

- Reads the "Log" sheet (header row 4, entries from row 5) with openpyxl.
- Imports every entry into calorie_entries, preserving all columns.
- Also seeds the bills table (Rent / Council Tax, amounts unset) and
  default settings (daily calorie target + monthly budget blank).
- Safe to re-run: calorie import is skipped if the table already has
  rows, unless --force is given (which clears calorie_entries first).
- The .xlsx is user data: never commit it to git. It is read from the
  path you pass in, not bundled with the repo.

Requires: openpyxl
"""
import argparse
import datetime
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(HERE, "schema.sql")

# Excel header (row 4) -> DB column
HEADER_MAP = {
    "Entry #": None,
    "Date": "entry_date",
    "Time": "time_eaten",
    "Weekday": "weekday",
    "Meal / occasion": "meal",
    "Brand": "brand",
    "Outlet / place": "outlet",
    "Address": "address",
    "Item": "item",
    "Category": "category",
    "Size / portion": "size_portion",
    "Qty": "qty",
    "Ingredients (full list from app / menu)": "ingredients",
    "Milk / base choice": "milk_base",
    "Add-ons / extras": "addons",
    "Other customisations": "other_customisations",
    "Energy (kJ)": "energy_kj",
    "Total kcal": "kcal",
    "Protein (g) — total": "protein_g",
    "Carbs (g) — total": "carbs_g",
    "Sugars (g) — total": "sugars_g",
    "Fat (g) — total": "fat_g",
    "Saturated fat (g)": "saturated_fat_g",
    "Fibre (g)": "fibre_g",
    "Sodium (mg)": "sodium_mg",
    "Allergens": "allergens",
    "Data confidence / source type": "data_confidence",
    "Nutrition basis / source detail": "nutrition_basis",
    "Price listed (£)": "price_listed",
    "Discount (£)": "discount",
    "Amount paid (£)": "amount_paid",
    "How paid / discount": "how_paid",
    "Points shown for item": "points_shown",
    "Points earned": "points_earned",
    "Entry source": "entry_source",
    "Nutrition source": "nutrition_source",
    "Notes": "notes",
    "Salt (g) — total": "salt_g",
}

DEFAULT_BILLS = [
    ("Rent", "YPP Lettings", 1, None, "Monthly rent"),
    ("Council Tax", None, 17, None, "Monthly council tax"),
]

DEFAULT_SETTINGS = {
    "daily_calorie_target": "",
    "monthly_budget": "",
    "category_budgets": "{}",
}


def coerce(column, value):
    """Convert an Excel cell value to a DB-ready value."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if value == "":
            return None
        return value
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%d") if column == "entry_date" else value.isoformat()
    if isinstance(value, datetime.time):
        return value.strftime("%H:%M")
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    return str(value)


def init_db(conn):
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        conn.executescript(f.read())


def seed_bills_and_settings(conn):
    for name, payee, due_day, amount, notes in DEFAULT_BILLS:
        conn.execute(
            "INSERT OR IGNORE INTO bills (name, payee, due_day, amount, notes) "
            "SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM bills WHERE name = ?)",
            (name, payee, due_day, amount, notes, name),
        )
    for key, value in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, value)
        )


def import_log(conn, xlsx_path):
    import openpyxl

    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb["Log"]
    rows = list(ws.iter_rows(values_only=True))
    header = [str(c).strip() if c is not None else "" for c in rows[3]]  # row 4
    col_index = {}
    for i, h in enumerate(header):
        db_col = HEADER_MAP.get(h)
        if db_col:
            col_index[db_col] = i
    missing = [c for c in HEADER_MAP.values() if c and c not in col_index]
    if missing:
        print(f"WARNING: headers not found in sheet, columns skipped: {missing}",
              file=sys.stderr)

    imported = 0
    for r in rows[4:]:  # entries from row 5
        if r is None:
            continue
        if all(v is None or (isinstance(v, str) and v.strip() == "") for v in r):
            continue  # entirely blank row
        if r[0] is None and (r[8] is None or str(r[8]).strip() == ""):
            continue  # no entry number and no item -> blank row
        entry = {}
        for db_col, i in col_index.items():
            entry[db_col] = coerce(db_col, r[i] if i < len(r) else None)
        if not entry.get("item") or not entry.get("entry_date"):
            continue
        cols = sorted(entry.keys())
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO calorie_entries ({', '.join(cols)}) VALUES ({placeholders})",
            [entry[c] for c in cols],
        )
        imported += 1
    return imported


def main():
    ap = argparse.ArgumentParser(description="Seed dashboard DB from calories-log.xlsx")
    ap.add_argument("xlsx", nargs="?", default=None,
                    help="Path to calories-log.xlsx (default: $SEED_XLSX or ./calories-log.xlsx)")
    ap.add_argument("--db", default=os.environ.get(
        "DASHBOARD_DB", os.path.join(HERE, "data", "dashboard.db")),
        help="SQLite DB path")
    ap.add_argument("--force", action="store_true",
                    help="Clear calorie_entries first, then re-import")
    args = ap.parse_args()

    xlsx = args.xlsx or os.environ.get("SEED_XLSX") or os.path.join(HERE, "calories-log.xlsx")
    if not os.path.exists(xlsx):
        print(f"ERROR: spreadsheet not found: {xlsx}", file=sys.stderr)
        print("Pass the path: python seed.py /path/to/calories-log.xlsx", file=sys.stderr)
        sys.exit(1)

    db_dir = os.path.dirname(os.path.abspath(args.db))
    os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        init_db(conn)
        existing = conn.execute("SELECT COUNT(*) FROM calorie_entries").fetchone()[0]
        if existing and not args.force:
            print(f"calorie_entries already has {existing} row(s) — skipping import "
                  f"(use --force to re-import).")
        else:
            if args.force and existing:
                conn.execute("DELETE FROM calorie_entries")
            n = import_log(conn, xlsx)
            print(f"Imported {n} calorie entries from {xlsx}")
        seed_bills_and_settings(conn)
        conn.commit()
        total = conn.execute("SELECT COALESCE(SUM(kcal),0) FROM calorie_entries").fetchone()[0]
        days = conn.execute("SELECT COUNT(DISTINCT entry_date) FROM calorie_entries").fetchone()[0]
        print(f"DB now: {conn.execute('SELECT COUNT(*) FROM calorie_entries').fetchone()[0]} "
              f"entries over {days} day(s), {total:g} kcal total; "
              f"{conn.execute('SELECT COUNT(*) FROM bills').fetchone()[0]} bills; "
              f"{conn.execute('SELECT COUNT(*) FROM settings').fetchone()[0]} settings.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
