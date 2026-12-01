#!/usr/bin/env python3
"""Redesign tests — the behaviours migration 011 + the new services
added that NO other suite covers.

Run: ~/workspace/.dash-venv/bin/python tests/test_redesign.py
(exits non-zero if any check fails; prints a summary at the end)

Covers (each item checked against the existing suites first):
1. B20 (audit's most dangerous failure): budget math before/after
   the v10 -> v11 migration is identical. A v10-shaped DB (text
   categories, budgets.categories text) is built, the v10 math is
   computed with the old text-category sums, the DB is migrated to
   v11, and budget_summary + _rollover_due must return the exact
   same spent/remaining/rollover figures.
2. Events-based stock (audit O1): a batch's remaining + status
   computed from events — 1 pack used of 2, 2 eggs used of a
   15-egg carton (13 left), fully-used reads 'used', and the
   auto-expire job expires only what is left (B9).
3. Waste maths (B17): one wasted dosa pack = £2.50; two cracked
   eggs = £0.28; a batch with no price shows as
   "£X + N items with no price", never silently £0.
4. Refunds (B10): negative transaction with kind='refund' +
   refunds_transaction_id; a 'returned' event removes the batch
   from stock; monthly spend shows gross vs net. (The 'returned'
   event NOT reducing stock was a real bug — the
   grocery_batch_stock view excluded 'returned' from its reducing
   events, so a returned batch stayed 'fresh' with full stock.
   Fixed in schema.sql + migrations/migrate.py + the Python status
   in services/groceries.py; these tests pin the fix.)
5. Bill paid-matching (B19/C3): a bill matches its transaction by
   payee + amount in the due window (closest to the due day wins);
   an unmatched bill shows unpaid; a manual override corrects a
   wrong match, and clearing it restores the auto match.
6. Monthly report (GET /api/monthly): spend per shop/category,
   counts, waste £, calories — computed live from a seeded v11 DB;
   the dosa/SpiceMarket figures match the seed data.
7. Ask-for-a-view: each fixed intent (waste, spend-by-shop,
   spend-by-category, calories, stock/expiry) returns 200 with the
   right component; an unmatched question returns the plain
   "no match" response, never a 500.
8. Config re-log + recipe maths: logging config 1 creates an entry
   with 595 kcal snapshotted; recipe 1's ingredient lines sum to
   260; duplicate-logging returns the confirm flag (not a second
   entry, not a block).
9. Barcode lookup with fixtures: known barcode resolves locally
   without network; unknown barcode -> NULL macros + needs_review,
   never 0 (B2/B12); OFF unreachable -> graceful fallback (the HTTP
   layer is mocked — the live API is never hit in tests).
10. Migration 011 idempotency + the deploy-order guard: a second
    migrate.py run is a clean no-op; /tmp/verify/build_and_check.py
    stays 67/67 green; deploy.sh runs migrate in a one-off container
    BEFORE the app restarts (asserted textually — Docker is not
    run here).

Deliberately NOT re-tested here (already covered elsewhere):
- budget_summary on a v11 DB (test_budgets.py), the FRIDAY-side
  rollover/auto-expire catch-up + queue recording incl. the B11
  flag, config/recipe/barcode suggestion flows and merge/shop
  resolve (test_roadmap_friday.py), bills CRUD (test_bills_api.py),
  migration 8 -> 10 (test_roadmap_backend.py), the library routes
  (no suite covers them yet — out of scope for this file).
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import date, timedelta

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "migrations"))

TMP = tempfile.mkdtemp(prefix="redesign-test-")
DATA10 = os.path.join(TMP, "v10")
DATA11 = os.path.join(TMP, "v11")
os.makedirs(DATA10)
os.makedirs(DATA11)
DB10 = os.path.join(DATA10, "dashboard.db")
DB11 = os.path.join(DATA11, "dashboard.db")

# The app serves DB10 first (its config.DB_PATH is read from the env
# at import); the test switches config.DB_PATH to DB11 afterwards.
os.environ["DASHBOARD_DB"] = DB10
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)
from dashboard import config as cfg  # noqa: E402
from dashboard.services import foods as foods_mod  # noqa: E402
from dashboard.services.bills import (  # noqa: E402
    bill_paid_match,
    bills_with_paid,
    set_override,
)
from dashboard.services.configs import (  # noqa: E402
    create_config,
    create_recipe,
    log_from_config,
    log_from_recipe,
    recipe_dict,
)
from dashboard.services.finance import (  # noqa: E402
    _rollover_due,
    add_transaction,
    anchor_period,
    budget_summary,
    month_spend,
    resolve_category_id,
    spent_in_categories,
)
from dashboard.services.foods import (  # noqa: E402
    create_food,
    create_unknown_food,
    lookup_barcode,
)
from dashboard.services.groceries import (  # noqa: E402
    add_event,
    auto_expire,
    batch_stock,
    create_batch,
    create_product,
    expiring_groups,
    waste_summary,
)
from dashboard.services.reporting import monthly_report  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {extra}" if extra and not cond else ""))


TODAY = date(2026, 12, 3)
V11_TABLES = ("shops", "categories", "products", "grocery_batches",
              "grocery_events", "waste_reasons", "foods", "saved_configs",
              "config_addons", "recipes", "recipe_ingredients",
              "budget_categories", "shop_aliases", "product_barcodes")


def sql(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def run_migrate(db_path):
    return subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", db_path], capture_output=True, text=True)


# ------------------------------------------------------------------
# 1. B20: budget math before/after the v10 -> v11 migration
# ------------------------------------------------------------------

def build_v10_db(path):
    """A v10-shaped DB: init_db() seeds the full live shape, then
    the v11 objects are stripped back out and the v10 text columns
    + grocery_items are re-created, version stamped 10. Plus the
    rows the budget math needs (text categories, the dosa purchase
    as transaction 12, one rollover transfer, entries 1 + 9, the
    dosa grocery row with the live fingerprint)."""
    app_mod.init_db()
    conn = sql(path)
    conn.execute("DROP VIEW IF EXISTS grocery_batch_stock")
    for table in V11_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for table, col in (
            ("transactions", "shop_id"), ("transactions", "category_id"),
            ("transactions", "kind"),
            ("transactions", "refunds_transaction_id"),
            ("transactions", "related_transfer_id"),
            ("calorie_entries", "food_id"), ("calorie_entries", "config_id"),
            ("calorie_entries", "recipe_id"),
            ("calorie_entries", "batch_id")):
        try:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
        except sqlite3.Error:
            pass  # older SQLite: the column stays, migration skips it
    for table, col, ddl in (
            ("transactions", "category", "TEXT"),
            ("transactions", "account", "TEXT"),
            ("budgets", "categories", "TEXT"),
            ("budgets", "period_start", "TEXT"),
            ("budgets", "period_end", "TEXT"),
            ("calorie_entries", "weekday", "TEXT"),
            ("calorie_entries", "energy_kj", "REAL"),
            ("calorie_entries", "discount", "REAL"),
            ("calorie_entries", "salt_g", "REAL"),
            ("work_days", "weekday", "TEXT")):
        cols = {r[1] for r in conn.execute(
            f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS grocery_items ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " name TEXT NOT NULL, quantity REAL, unit TEXT,"
        " purchase_id INTEGER REFERENCES transactions(id)"
        " ON DELETE SET NULL,"
        " store TEXT, price REAL, expiry_date TEXT, pack_date TEXT,"
        " storage TEXT, status TEXT NOT NULL DEFAULT 'fresh',"
        " notes TEXT,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now')) )")
    conn.execute(
        "UPDATE budgets SET categories = ?, period_start = ?,"
        " period_end = ? WHERE name = ?",
        ("Work food", "2026-11-30", "2026-12-27", "Personal Budget"))
    conn.execute(
        "UPDATE budgets SET categories = ?, period_start = ?,"
        " period_end = ? WHERE name = ?",
        ("Groceries,Eating out,Takeaway", "2026-11-30", "2026-12-27",
         "Combined Budget"))
    # account_id stays NULL: migration 011 backfills it from the
    # TEXT label (audit R7) — the label is the v10 fact. The dosa
    # row's label names a real account ('Revolut Main'), so it
    # backfills; the others say 'Revolut Metal' (the card/plan, not
    # an account), so they stay unlinked with an [011: ...] note.
    for tx_id, tx_date, merchant, amount, category, account, note in (
            (8, "2026-11-30", "Pret", 2.0, "Work food",
             "Revolut Metal", ""),
            (9, "2026-12-01", "Sainsbury's", 2.0, "Groceries",
             "Revolut Metal", ""),
            (10, "2026-12-02", "Tesco", 3.0, "Groceries",
             "Revolut Metal", ""),
            (11, "2026-12-01", "Pret", 2.5, "Work food",
             "Revolut Metal", ""),
            (12, "2026-11-30", "SpiceMarket", 5.0, "Groceries",
             "Revolut Main", "2x Delight Dosa batter"),
            (13, "2026-12-03", "Tesco", 4.0, "Groceries",
             "Revolut Metal", ""),
            (14, "2026-12-03", "Pret", 1.0, "Work food",
             "Revolut Metal", "")):
        conn.execute(
            "INSERT INTO transactions (id, tx_date, merchant, amount,"
            " category, account, note) VALUES (?,?,?,?,?,?,?)",
            (tx_id, tx_date, merchant, amount, category,
             account, note))
    pot = conn.execute(
        "SELECT id FROM accounts WHERE name = 'Revolut Combined Budget'"
        ).fetchone()["id"]
    extra = conn.execute(
        "SELECT id FROM accounts WHERE name = 'Revolut Combined Extra'"
        ).fetchone()["id"]
    # The 1 Dec rollover already moved (£5 - £2 spent = £3), with
    # both the note AND rollover_day set, so the v10 note-match and
    # the v11 column-match agree on what already moved (audit O4).
    conn.execute(
        "INSERT INTO transfers (from_account_id, to_account_id, amount,"
        " transfer_date, note, rollover_day) VALUES (?,?,?,?,?,?)",
        (pot, extra, 3.0, "2026-12-01", "Rollover: Combined Budget",
         "2026-12-01"))
    conn.execute(
        "INSERT INTO calorie_entries (id, entry_date, item, kcal,"
        " protein_g, carbs_g, fat_g) VALUES"
        " (1, '2026-11-29', 'Coffee Shake', 595, 26, 86, 18),"
        " (9, '2026-12-02', 'Dosa (from Delight batter)', 1120, 32,"
        " 208, 28)")
    conn.execute(
        "INSERT INTO grocery_items (name, quantity, unit, purchase_id,"
        " store, price, expiry_date, pack_date, notes) VALUES"
        " ('Delight Dosa batter', 2, 'pack', 12, 'SpiceMarket L1',"
        " 2.5, '2026-12-20', '2026-11-25',"
        " 'Pack date 25 Nov 2026 (both packs)')")
    conn.execute("PRAGMA user_version=10")
    conn.commit()
    conn.close()


def v10_spent(conn, categories, start, end):
    """The v10 budget sum: transactions filtered on the TEXT
    category column — the query migration 011 replaces."""
    marks = ",".join("?" for _ in categories)
    row = conn.execute(
        "SELECT COALESCE(SUM(amount),0) AS s FROM transactions "
        f"WHERE tx_date BETWEEN ? AND ? AND category IN ({marks})",
        [start, end] + list(categories)).fetchone()
    return row["s"]


def v10_rollover_due(conn, budget, day):
    """The v10 rollover due for one day: daily target minus the
    day's text-category spend minus what the rollover job already
    moved — found by the note text (audit O4: the v10 way). Days
    before the budget existed accrue nothing."""
    created = (budget["created_at"] or "")[:10]
    if created and day < created:
        return 0.0
    cats = [c.strip() for c in (budget["categories"] or "").split(",")
            if c.strip()]
    if not cats:
        return 0.0
    spent = v10_spent(conn, cats, day, day)
    moved = 0.0
    if budget["rollover_account_id"]:
        moved = conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS m FROM transfers "
            "WHERE to_account_id = ? AND transfer_date = ? "
            "AND note LIKE 'Rollover: %'",
            (budget["rollover_account_id"], day)).fetchone()["m"]
    return max(0.0, (budget["daily_target"] or 0) - spent - moved)


def v10_budget_figures(conn, today):
    """Both budgets' figures the v10 way: spent today / spent in
    the anchor period / remaining today / remaining period /
    rollover due for completed days / days left."""
    start, end = anchor_period(today, 28)
    out = {}
    for row in conn.execute(
            "SELECT * FROM budgets ORDER BY id").fetchall():
        b = dict(row)
        cats = [c.strip() for c in (b["categories"] or "").split(",")
                if c.strip()]
        spent_today = v10_spent(conn, cats, today.isoformat(),
                                today.isoformat())
        spent_period = v10_spent(conn, cats, start.isoformat(),
                                 end.isoformat())
        daily = b["daily_target"]
        rollover_due = None
        if b["rollover_account_id"] is not None and daily is not None:
            rollover_due = 0.0
            day = start
            while day < today:
                rollover_due += v10_rollover_due(conn, b,
                                                 day.isoformat())
                day += timedelta(days=1)
            rollover_due = round(rollover_due, 2)
        out[b["name"]] = {
            "spent_today": round(spent_today, 2),
            "spent_period": round(spent_period, 2),
            "remaining_today": round(daily - spent_today, 2),
            "remaining_period": round(
                daily * ((end - today).days + 1) - spent_today, 2),
            "days_left": (end - today).days,
            "rollover_due": rollover_due,
        }
    return out


def main():
    # -- 1. B20: budget math before/after v10 -> v11 ---------------
    build_v10_db(DB10)
    conn = sql(DB10)
    check("v10-shaped DB starts at user_version 10",
          conn.execute("PRAGMA user_version").fetchone()[0] == 10)
    check("v10 DB still has the text category column",
          "category" in {r[1] for r in conn.execute(
              "PRAGMA table_info(transactions)")})
    check("v10 DB still has budgets.categories text",
          "categories" in {r[1] for r in conn.execute(
              "PRAGMA table_info(budgets)")})
    before = v10_budget_figures(conn, TODAY)
    check("v10 Combined math is what the seed says "
          "(today £4.00, period £14.00, rollover £2.00)",
          before["Combined Budget"] == {
              "spent_today": 4.0, "spent_period": 14.0,
              "remaining_today": 1.0, "remaining_period": 121.0,
              "days_left": 24, "rollover_due": 2.0},
          str(before["Combined Budget"]))
    check("v10 Personal math is what the seed says "
          "(today £1.00, period £5.50, no rollover account)",
          before["Personal Budget"] == {
              "spent_today": 1.0, "spent_period": 5.5,
              "remaining_today": 1.5, "remaining_period": 61.5,
              "days_left": 24, "rollover_due": None},
          str(before["Personal Budget"]))
    conn.close()
    r = run_migrate(DB10)
    check("migrate.py 10 -> 11 exits 0", r.returncode == 0,
          (r.stderr + r.stdout)[-400:])
    conn = sql(DB10)
    check("DB is user_version 11 after migration",
          conn.execute("PRAGMA user_version").fetchone()[0] == 11,
          str(conn.execute("PRAGMA user_version").fetchone()[0]))
    check("migration 011 drops the text category column",
          "category" not in {r[1] for r in conn.execute(
              "PRAGMA table_info(transactions)")})
    check("migration 011 drops budgets.categories text",
          "categories" not in {r[1] for r in conn.execute(
              "PRAGMA table_info(budgets)")})
    check("migration 011 drops grocery_items after migrating the row",
          conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE"
                       " type='table' AND name='grocery_items'"
                       ).fetchone()[0] == 0)
    groc = conn.execute(
        "SELECT id FROM categories WHERE kind = 'transaction'"
        " AND name = 'Groceries'").fetchone()["id"]
    workfood = conn.execute(
        "SELECT id FROM categories WHERE kind = 'transaction'"
        " AND name = 'Work food'").fetchone()["id"]
    check("migration 011 backfills the dosa purchase to Groceries",
          conn.execute("SELECT category_id FROM transactions WHERE id = 12"
                       ).fetchone()[0] == groc)
    check("migration 011 backfills the Pret rows to Work food",
          conn.execute("SELECT category_id FROM transactions WHERE id = 8"
                       ).fetchone()[0] == workfood)
    check("migration 011 backfills the account from the text label",
          conn.execute("SELECT account_id FROM transactions WHERE id = 12"
                       ).fetchone()[0] == conn.execute(
              "SELECT id FROM accounts WHERE name = 'Revolut Main'"
              ).fetchone()[0])
    check("migration 011 leaves an unmatched account label unlinked "
          "with an [011: ...] note, not a wrong link",
          conn.execute("SELECT account_id FROM transactions WHERE id = 8"
                       ).fetchone()[0] is None
          and "[011: account 'Revolut Metal' had no matching account"
          in (conn.execute("SELECT note FROM transactions WHERE id = 8"
                           ).fetchone()[0] or ""))
    after = {b["name"]: b for b in
             budget_summary(conn, TODAY)["budgets"]}
    for name in ("Combined Budget", "Personal Budget"):
        got = {k: after[name][k] for k in before[name]}
        check(f"B20: {name} budget math is identical after v11 "
              f"(spent {got['spent_today']}/{got['spent_period']}, "
              f"rollover {got['rollover_due']})",
              got == before[name],
              f"before={before[name]} after={got}")
    check("B20: _rollover_due for Combined on 2 Dec is £2.00 "
          "(1 Dec already moved £3.00, found by rollover_day)",
          _rollover_due(conn, conn.execute(
              "SELECT * FROM budgets WHERE name = 'Combined Budget'"
              ).fetchone(), "2026-12-02") == 2.0)
    check("B20: _rollover_due for Combined on 1 Dec is £0.00 "
          "(already moved — no double-move)",
          _rollover_due(conn, conn.execute(
              "SELECT * FROM budgets WHERE name = 'Combined Budget'"
              ).fetchone(), "2026-12-01") == 0.0)
    dosa = conn.execute(
        "SELECT id FROM grocery_batches").fetchone()
    stock = batch_stock(conn, dosa["id"], today=TODAY)
    check("migration 011 carries the dosa batch as "
          "(1.0, 'partially_used') — 1 of 2 packs used",
          stock is not None and stock["qty_remaining"] == 1.0
          and stock["status"] == "partially_used",
          str(stock))
    counts_before = {t: conn.execute(
        f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in
        ("transactions", "budgets", "transfers", "grocery_batches")}
    conn.close()

    # -- 10a. migration 011 idempotency ------------------------------
    r = run_migrate(DB10)
    check("migration 011 re-run exits 0 (idempotent)",
          r.returncode == 0, (r.stderr + r.stdout)[-300:])
    conn = sql(DB10)
    check("migration 011 re-run leaves user_version at 11",
          conn.execute("PRAGMA user_version").fetchone()[0] == 11)
    counts_after = {t: conn.execute(
        f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in
        ("transactions", "budgets", "transfers", "grocery_batches")}
    check("migration 011 re-run changes no row counts",
          counts_after == counts_before,
          f"{counts_before} -> {counts_after}")
    dosa = conn.execute("SELECT id FROM grocery_batches").fetchone()
    stock = batch_stock(conn, dosa["id"], today=TODAY)
    check("migration 011 re-run keeps the dosa batch at "
          "(1.0, 'partially_used')",
          stock is not None and stock["qty_remaining"] == 1.0
          and stock["status"] == "partially_used")
    conn.close()

    # -- v11 DB for items 2-9 ----------------------------------------
    cfg.DB_PATH = DB11
    app_mod.init_db()
    conn = sql(DB11)
    # Accounts are seeded with created_at = now; pin it to 30 Nov
    # (as on the live DB) so December transactions are postable
    # whenever this suite runs — the pre-seed date guard in
    # add_transaction would otherwise reject them on a later day.
    conn.execute("UPDATE accounts SET created_at = '2026-11-30'")
    conn.commit()
    metal = conn.execute(
        "SELECT id FROM accounts WHERE name = 'Revolut Main'"
        ).fetchone()["id"]
    groc_cat = conn.execute(
        "SELECT id FROM categories WHERE kind = 'transaction'"
        " AND name = 'Groceries'").fetchone()["id"]
    work_cat = conn.execute(
        "SELECT id FROM categories WHERE kind = 'transaction'"
        " AND name = 'Work food'").fetchone()["id"]
    eggs_groc = conn.execute(
        "SELECT id FROM categories WHERE kind = 'grocery'"
        " AND name = 'Eggs & dairy'").fetchone()["id"]
    batter_groc = conn.execute(
        "SELECT id FROM categories WHERE kind = 'grocery'"
        " AND name = 'Batter & flour'").fetchone()["id"]
    spice = conn.execute(
        "SELECT id FROM shops WHERE name = 'SpiceMarket'").fetchone()["id"]
    tesco = conn.execute(
        "SELECT id FROM shops WHERE name = 'Tesco'").fetchone()["id"]
    cracked = conn.execute(
        "SELECT id FROM waste_reasons WHERE label = 'Damaged / cracked'"
        ).fetchone()["id"]

    # -- 2. events-based stock (O1/B9) -------------------------------
    eggs, _, _ = create_product(conn, {
        "name": "Free Range Eggs", "brand": "Happy Egg",
        "category_id": eggs_groc, "default_unit": "carton",
        "pack_contents_qty": 15, "pack_contents_unit": "egg"})
    egg_batch, _, _ = create_batch(conn, {
        "product_id": eggs["id"], "qty_bought": 1, "unit": "carton",
        "price_per_unit": 2.10, "expiry_date": "2026-12-20"},
        today=date(2026, 12, 1))
    _ev, after = add_event(conn, egg_batch["id"], "used", 2, "egg",
                           event_date="2026-12-01",
                           today=date(2026, 12, 1))
    check("O1: using 2 eggs from a 15-egg carton leaves 13 eggs",
          after["contents_remaining"] == 13.0,
          str(after["contents_remaining"]))
    check("O1: the carton reads 'partially_used' after 2 eggs",
          after["status"] == "partially_used"
          and after["qty_remaining"] == round(1 - 2 / 15, 4),
          f"{after['qty_remaining']} {after['status']}")
    _ev, after = add_event(conn, egg_batch["id"], "used", 13, "egg",
                           event_date="2026-12-01",
                           today=date(2026, 12, 1))
    check("O1: a fully-used batch reads 'used' with nothing left",
          after["qty_remaining"] == 0.0 and after["status"] == "used",
          f"{after['qty_remaining']} {after['status']}")
    dosa_prod, _, _ = create_product(conn, {
        "name": "Delight Dosa batter", "brand": "Delight",
        "category_id": batter_groc, "default_unit": "pack"})
    dosa_batch, _, _ = create_batch(conn, {
        "product_id": dosa_prod["id"], "qty_bought": 2, "unit": "pack",
        "price_per_unit": 2.50, "expiry_date": "2026-12-20"},
        today=date(2026, 12, 1))
    _ev, after = add_event(conn, dosa_batch["id"], "used", 1, "pack",
                           event_date="2026-12-02",
                           today=date(2026, 12, 2))
    check("O1: 1 pack used of 2 reads (1.0, 'partially_used')",
          after["qty_remaining"] == 1.0
          and after["status"] == "partially_used",
          f"{after['qty_remaining']} {after['status']}")
    expired = auto_expire(conn, today=date(2026, 12, 21))
    check("B9: auto-expire expires the dosa batch once it is past date",
          len(expired) == 1 and expired[0]["batch_id"] == dosa_batch["id"]
          and expired[0]["qty"] == 1.0 and expired[0]["unit"] == "pack",
          str(expired))
    ev_rows = conn.execute(
        "SELECT qty, unit FROM grocery_events WHERE batch_id = ?"
        " AND event_type = 'expired'", (dosa_batch["id"],)).fetchall()
    check("B9: the expired event holds only the remaining 1 pack —"
          " the used pack is not wasted",
          len(ev_rows) == 1 and ev_rows[0]["qty"] == 1.0,
          str([dict(r) for r in ev_rows]))
    after = batch_stock(conn, dosa_batch["id"], today=date(2026, 12, 21))
    check("B9: the half-used batch now reads (0.0, 'expired')",
          after["qty_remaining"] == 0.0 and after["status"] == "expired",
          f"{after['qty_remaining']} {after['status']}")

    # -- 3. waste maths (B17) ----------------------------------------
    waste_dosa, _, _ = create_batch(conn, {
        "product_id": dosa_prod["id"], "qty_bought": 1, "unit": "pack",
        "price_per_unit": 2.50, "expiry_date": "2026-12-31"},
        today=date(2026, 12, 1))
    add_event(conn, waste_dosa["id"], "wasted", 1, "pack",
              reason_id=cracked, event_date="2026-11-15",
              today=date(2026, 12, 1))
    waste_eggs, _, _ = create_batch(conn, {
        "product_id": eggs["id"], "qty_bought": 1, "unit": "carton",
        "price_per_unit": 2.10, "expiry_date": "2026-12-31"},
        today=date(2026, 12, 1))
    add_event(conn, waste_eggs["id"], "wasted", 2, "egg",
              reason_id=cracked, event_date="2026-11-16",
              today=date(2026, 12, 1))
    gift, _, _ = create_product(conn, {
        "name": "Gift Biscuits", "brand": None,
        "category_id": None, "default_unit": "pack"})
    gift_batch, _, _ = create_batch(conn, {
        "product_id": gift["id"], "qty_bought": 1, "unit": "pack",
        "price_per_unit": None, "expiry_date": "2026-12-31"},
        today=date(2026, 12, 1))
    add_event(conn, gift_batch["id"], "wasted", 1, "pack",
              reason_id=cracked, event_date="2026-11-17",
              today=date(2026, 12, 1))
    waste = waste_summary(conn, "2026-11")
    check("B17: one wasted dosa pack (£2.50) + two cracked eggs "
          "(£0.28) = £2.78",
          waste["value"] == 2.78 and waste["events"] == 3,
          str(waste))
    check("B17: the batch with no price is counted, never silently £0",
          waste["no_price_count"] == 1
          and waste["display"] == "£2.78 + 1 item with no price",
          waste["display"])
    empty = waste_summary(conn, "2026-10")
    check("B17: a month with no waste reads £0.00, no unpriced items",
          empty["value"] == 0.0 and empty["no_price_count"] == 0
          and empty["display"] == "£0.00", str(empty))

    # -- 4. refunds (B10) --------------------------------------------
    bal0 = conn.execute(
        "SELECT balance FROM accounts WHERE id = ?", (metal,)).fetchone()[0]
    purchase = add_transaction(
        conn, "Tesco", 2.10, "2026-12-01", category="Groceries",
        account_id=metal)
    bal1 = conn.execute(
        "SELECT balance FROM accounts WHERE id = ?", (metal,)).fetchone()[0]
    check("B10: the purchase deducts £2.10 from the account",
          round(bal0 - bal1, 2) == 2.10, f"{bal0} -> {bal1}")
    refund = add_transaction(
        conn, "Tesco", -2.10, "2026-12-02", kind="refund",
        refunds_transaction_id=purchase["id"], category="Groceries",
        account_id=metal)
    bal2 = conn.execute(
        "SELECT balance FROM accounts WHERE id = ?", (metal,)).fetchone()[0]
    check("B10: the refund carries kind='refund' + the original id",
          refund["kind"] == "refund"
          and refund["refunds_transaction_id"] == purchase["id"],
          str(dict(refund)))
    check("B10: the refund gives the £2.10 back to the account",
          round(bal2 - bal0, 2) == 0.0, f"{bal0} -> {bal2}")
    dec = month_spend(conn, "2026-12")
    check("B10: December spend shows gross £2.10 vs net £0.00",
          dec["gross"] == 2.10 and dec["refunds"] == -2.10
          and dec["total"] == 0.0 and dec["net"] == 0.0
          and dec["count"] == 2, str(dec))
    check("B10: the refund reduces the category's spent to £0.00",
          spent_in_categories(conn, [groc_cat], "2026-12-01",
                              "2026-12-31") == 0.0)
    for bad in ({"amount": -1.0, "kind": "spend"},
                {"amount": 1.0, "kind": "refund"}):
        try:
            add_transaction(conn, "Tesco", bad["amount"], "2026-12-03",
                            kind=bad["kind"], category="Groceries",
                            account_id=metal)
            ok = False
        except ValueError:
            ok = True
        check(f"B10: {bad} is rejected, not stored", ok)
    try:
        add_transaction(conn, "Tesco", -1.0, "2026-12-03", kind="refund",
                        refunds_transaction_id=999999,
                        category="Groceries", account_id=metal)
        ok = False
    except ValueError:
        ok = True
    check("B10: a refund pointing at an unknown purchase is rejected",
          ok)
    milk, _, _ = create_product(conn, {
        "name": "Test Milk", "brand": None, "category_id": None,
        "default_unit": "pack"})
    milk_batch, _, _ = create_batch(conn, {
        "product_id": milk["id"], "qty_bought": 1, "unit": "pack",
        "price_per_unit": 1.20, "expiry_date": "2026-12-20"},
        today=date(2026, 12, 1))
    _ev, after = add_event(conn, milk_batch["id"], "returned", 1, "pack",
                           event_date="2026-12-02",
                           today=date(2026, 12, 2))
    check("B10: a 'returned' event removes the batch from stock "
          "(0.0, 'returned')",
          after["qty_remaining"] == 0.0 and after["status"] == "returned",
          f"{after['qty_remaining']} {after['status']}")
    groups = expiring_groups(conn, today=date(2026, 12, 2))
    all_ids = [b["id"] for g in groups.values() for b in g]
    check("B10: the returned batch is not listed as expiring stock",
          milk_batch["id"] not in all_ids)

    # -- 5. bill paid-matching (B19/C3, October) ----------------------
    for name, payee, due, amount in (
            ("Test Rent", "YPP Lettings", 1, 929.0),
            ("Test Lebara", "Lebara", 27, 1.48),
            ("Test Council Tax", None, 17, 198.0)):
        conn.execute(
            "INSERT INTO bills (name, payee, due_day, amount) "
            "VALUES (?,?,?,?)", (name, payee, due, amount))
    conn.commit()
    tx_ids = {}
    for merchant, amount, tx_date in (
            ("YPP Lettings", 929.0, "2026-10-01"),
            ("YPP Lettings", 929.0, "2026-10-20"),
            ("YPP Lettings", 500.0, "2026-10-15"),
            ("Lebara", 1.48, "2026-10-27")):
        cur = conn.execute(
            "INSERT INTO transactions (tx_date, merchant, amount) "
            "VALUES (?,?,?)", (tx_date, merchant, amount))
        tx_ids[(merchant, amount, tx_date)] = cur.lastrowid
    conn.commit()
    bills = {b["name"]: b for b in bills_with_paid(conn, month="2026-10")}
    rent = bills["Test Rent"]["paid"]
    check("B19: the rent bill matches its £929 payment on 1 Oct "
          "(closest to due day 1, not the 20 Oct one)",
          rent["paid"] is True
          and rent["transaction_id"] == tx_ids[("YPP Lettings", 929.0,
                                                "2026-10-01")]
          and rent["matched_by"] == "auto",
          str(rent))
    lebara = bills["Test Lebara"]["paid"]
    check("B19: the Lebara bill matches its £1.48 payment on 27 Oct",
          lebara["paid"] is True
          and lebara["transaction_id"] == tx_ids[("Lebara", 1.48,
                                                  "2026-10-27")]
          and lebara["matched_by"] == "auto",
          str(lebara))
    tax = bills["Test Council Tax"]["paid"]
    check("B19: a bill with no matching payment shows unpaid",
          tax["paid"] is False and tax["transaction_id"] is None,
          str(tax))
    rent_id = bills["Test Rent"]["id"]
    wrong_id = tx_ids[("YPP Lettings", 500.0, "2026-10-15")]
    set_override(conn, rent_id, "2026-10", wrong_id)
    fixed = bill_paid_match(conn, bills["Test Rent"], month="2026-10")
    check("B19: a manual override corrects a wrong match",
          fixed["paid"] is True
          and fixed["transaction_id"] == wrong_id
          and fixed["matched_by"] == "manual",
          str(fixed))
    set_override(conn, rent_id, "2026-10", None)
    back = bill_paid_match(conn, bills["Test Rent"], month="2026-10")
    check("B19: clearing the override restores the auto match",
          back["paid"] is True
          and back["transaction_id"] == tx_ids[("YPP Lettings", 929.0,
                                                "2026-10-01")]
          and back["matched_by"] == "auto",
          str(back))

    # -- 6. monthly report seeds (November) ---------------------------
    conn.execute(
        "INSERT INTO transactions (tx_date, merchant, amount, shop_id,"
        " category_id, account_id) VALUES"
        " ('2026-11-30', 'SpiceMarket', 5.0, ?, ?, ?),"
        " ('2026-11-29', 'Tesco', 3.0, ?, ?, ?),"
        " ('2026-11-30', 'Pret', 2.0, NULL, ?, ?)",
        (spice, groc_cat, metal, tesco, groc_cat, metal, work_cat, metal))
    conn.execute(
        "INSERT INTO calorie_entries (entry_date, item, kcal) VALUES"
        " ('2026-11-29', 'Coffee Shake', 595),"
        " ('2026-11-30', 'Egg fried rice', 260)")
    conn.commit()
    rep = monthly_report(conn, "2026-11")
    shop_totals = {r["shop"]: (r["total"], r["n"])
                   for r in rep["money"]["spend_per_shop"]}
    check("monthly: spend per shop has SpiceMarket £5.00 (n=1)",
          shop_totals.get("SpiceMarket") == (5.0, 1), str(shop_totals))
    check("monthly: spend per shop has Tesco £3.00 and No shop £2.00",
          shop_totals.get("Tesco") == (3.0, 1)
          and shop_totals.get("No shop") == (2.0, 1), str(shop_totals))
    cat_totals = {r["category"]: (r["total"], r["n"])
                  for r in rep["money"]["spend_per_category"]}
    check("monthly: spend per category has Groceries £8.00, "
          "Work food £2.00",
          cat_totals.get("Groceries") == (8.0, 2)
          and cat_totals.get("Work food") == (2.0, 1), str(cat_totals))
    check("monthly: November totals are £10.00 gross, 3 transactions",
          rep["money"]["total"] == 10.0
          and rep["money"]["gross"] == 10.0
          and rep["money"]["refunds"] == 0.0
          and rep["money"]["count"] == 3, str(rep["money"]))
    check("monthly: November food is 855 kcal over 2 logged days "
          "(avg 427.5)",
          rep["food"]["total_kcal"] == 855.0
          and rep["food"]["days_logged"] == 2
          and rep["food"]["avg_kcal_per_logged_day"] == 427.5,
          str(rep["food"]))
    check("monthly: November waste is £2.78 + 1 item with no price",
          rep["groceries"]["waste_value"] == 2.78
          and rep["groceries"]["waste_no_price_count"] == 1
          and rep["groceries"]["waste_display"]
          == "£2.78 + 1 item with no price",
          str(rep["groceries"]))
    budgets_rep = {b["name"]: b for b in rep["money"]["budgets"]}
    check("monthly: Combined spent £8.00 in November, "
          "Personal £2.00",
          budgets_rep["Combined Budget"]["spent"] == 8.0
          and budgets_rep["Personal Budget"]["spent"] == 2.0,
          str(budgets_rep))
    conn.close()

    # -- HTTP server on the v11 DB ------------------------------------
    from werkzeug.serving import make_server
    srv = make_server("127.0.0.1", 0, app_mod.app, threaded=True)
    port = srv.server_port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Api-Key": "test-key"}

    # -- 6 (HTTP). GET /api/monthly ----------------------------------
    r = requests.get(base + "/api/monthly",
                     params={"month": "2026-11"}, headers=hdr, timeout=10)
    check("GET /api/monthly returns 200", r.status_code == 200,
          f"got {r.status_code}")
    data = r.json()
    shop_totals = {x["shop"]: x["total"]
                   for x in data["money"]["spend_per_shop"]}
    check("GET /api/monthly: SpiceMarket £5.00, food 855 kcal",
          shop_totals.get("SpiceMarket") == 5.0
          and data["food"]["total_kcal"] == 855.0,
          str(data["money"])[:200])
    r = requests.get(base + "/api/monthly",
                     params={"month": "not-a-month"}, headers=hdr,
                     timeout=10)
    check("GET /api/monthly with a bad month -> 400, not 500",
          r.status_code == 400, f"got {r.status_code}")

    # -- 7. ask-for-a-view (HTTP) -------------------------------------
    s = requests.Session()
    r = s.post(base + "/login", data={"password": "test-pass"},
               timeout=10)
    check("ask: login works", r.status_code in (200, 302),
          f"got {r.status_code}")

    def ask(q):
        resp = s.get(base + "/dashboard", params={"ask": q}, timeout=15)
        return resp

    r = ask("how much did I waste in November?")
    check("ask waste: 200 with the Waste component + waste note",
          r.status_code == 200 and "Waste — 2026-11" in r.text
          and "£2.78 + 1 item with no price" in r.text,
          f"got {r.status_code}")
    r = ask("how much did I spend at SpiceMarket in November?")
    check("ask spend-by-shop: 200 with the SpiceMarket component",
          r.status_code == 200
          and "Spend at SpiceMarket — 2026-11" in r.text,
          f"got {r.status_code}")
    r = ask("show me groceries and takeaway spending in November")
    check("ask spend-by-category: 200 with the category component",
          r.status_code == 200
          and "Spend by category — 2026-11" in r.text,
          f"got {r.status_code}")
    r = ask("how many calories did I eat in November?")
    check("ask calories: 200 with the Calories component",
          r.status_code == 200
          and "Calories — last 14 days" in r.text,
          f"got {r.status_code}")
    r = ask("what is left in the fridge?")
    check("ask stock: 200 with the Fridge & stock component",
          r.status_code == 200
          and "Fridge" in r.text and "expiring soon" in r.text,
          f"got {r.status_code}")
    r = ask("what is the weather in Paris?")
    check("ask no-match: 200 with the plain no-match note, never a 500",
          r.status_code == 200
          and "No view matches that question yet." in r.text,
          f"got {r.status_code}")

    # -- 8. config re-log + recipe maths ------------------------------
    conn = sql(DB11)
    food1, _ = create_food(conn, {
        "name": "Coffee Shake", "brand": "Joe & The Juice",
        "serving_qty": 16, "serving_unit": "oz",
        "kcal_per_serving": 595, "protein_per_serving": 26,
        "carbs_per_serving": 86, "sugars_per_serving": 85,
        "fat_per_serving": 18, "saturated_fat_per_serving": 12,
        "sodium_per_serving": 335, "allergens": "MILK",
        "confidence": "verified",
        "nutrition_source": "Joe & The Juice app nutrition screen"})
    config1 = create_config(conn, {
        "name": "Coffee Shake 16oz + Vanilla Milk + Extra Collagen "
                "& Whey",
        "food_id": food1["id"], "brand": "Joe & The Juice",
        "outlet": "Joe & The Juice, 60 Bold Street", "size_portion": "16 oz",
        "kcal": 595, "protein_g": 26, "carbs_g": 86, "sugars_g": 85,
        "fat_g": 18, "saturated_fat_g": 12, "fibre_g": 0,
        "sodium_mg": 335, "allergens": "MILK", "price_listed": 7.85,
        "confidence": "verified",
        "nutrition_source": "Joe & The Juice app nutrition screen",
        "addons": ["Vanilla Milk", "Extra Collagen & Whey Protein"]})
    check("config 1 is the 595 kcal Coffee Shake with both add-ons",
          config1["kcal"] == 595
          and config1["addons"] == ["Vanilla Milk",
                                    "Extra Collagen & Whey Protein"],
          str(config1))
    recipe1 = create_recipe(conn, {
        "name": "Egg fried rice", "servings": 1,
        "kcal_per_serving": 260, "protein_per_serving": 6,
        "carbs_per_serving": 40.5, "fat_per_serving": 7.5,
        "confidence": "estimated",
        "estimation_note": "1 egg + 115 g cooked rice + 1 tsp oil",
        "ingredients": [
            {"product_id": None, "qty": 1, "unit": "egg", "kcal": 70},
            {"product_id": None, "qty": 115, "unit": "g", "kcal": 150},
            {"product_id": None, "qty": 1, "unit": "tsp", "kcal": 40}]})
    rd = recipe_dict(conn, recipe1)
    check("recipe 1's ingredient lines sum to 260 "
          "(70 + 150 + 40), matching its per-serving total",
          rd["ingredients_kcal_total"] == 260
          and rd["kcal_per_serving"] == 260,
          str(rd["ingredients_kcal_total"]))
    out = log_from_config(conn, config1["id"], "2026-12-04",
                          time_eaten="19:05")
    check("logging config 1 creates an entry with 595 kcal "
          "snapshotted (price £7.85, config + food linked)",
          out["created"] is True and out["entry"]["kcal"] == 595
          and out["entry"]["price_listed"] == 7.85
          and out["entry"]["config_id"] == config1["id"]
          and out["entry"]["food_id"] == food1["id"],
          str(out))
    dup = log_from_config(conn, config1["id"], "2026-12-04",
                          time_eaten="19:30")
    n = conn.execute(
        "SELECT COUNT(*) FROM calorie_entries WHERE config_id = ?"
        " AND entry_date = '2026-12-04'",
        (config1["id"],)).fetchone()[0]
    check("duplicate config log returns the confirm flag — no second"
          " entry, no block",
          dup["created"] is False and dup["entry"] is None
          and dup["already_logged"] is not None
          and "19:05" in (dup["already_logged"]["flag"] or "")
          and n == 1,
          f"created={dup['created']} n={n}")
    out2 = log_from_config(conn, config1["id"], "2026-12-04",
                           time_eaten="19:30", confirm_duplicate=True)
    check("confirming the duplicate logs the second shake (595 kcal)",
          out2["created"] is True and out2["entry"]["kcal"] == 595,
          str(out2))
    rout = log_from_recipe(conn, recipe1["id"], "2026-12-04",
                           time_eaten="12:30")
    check("logging recipe 1 creates a 260 kcal entry",
          rout["created"] is True and rout["entry"]["kcal"] == 260
          and rout["entry"]["recipe_id"] == recipe1["id"],
          str(rout))
    rout2 = log_from_recipe(conn, recipe1["id"], "2026-12-05",
                            time_eaten="12:30", qty=2)
    check("logging recipe 1 with qty 2 creates a 520 kcal entry "
          "(qty x per-serving)",
          rout2["created"] is True and rout2["entry"]["kcal"] == 520,
          str(rout2))
    conn.close()

    # -- 9. barcode lookup with fixtures (OFF mocked) -----------------
    conn = sql(DB11)
    known, _ = create_food(conn, {
        "name": "Test Biscuits", "brand": "Test",
        "barcode": "5012345678900", "serving_qty": 3,
        "serving_unit": "biscuits", "kcal_per_serving": 204,
        "confidence": "verified",
        "nutrition_source": "Pack nutrition label"})
    calls = []

    def _boom(path, params=None):
        calls.append(path)
        raise AssertionError("network must not be hit for a local barcode")

    real_off_get = foods_mod._off_get
    foods_mod._off_get = _boom
    try:
        res = lookup_barcode(conn, "5012345678900")
        check("barcode: a known barcode resolves locally, no network",
              res["source"] == "food"
              and res["food"]["name"] == "Test Biscuits"
              and res["food"]["kcal_per_serving"] == 204
              and not calls,
              str(res)[:200])
    finally:
        foods_mod._off_get = real_off_get
    # The product-barcode path needs a product row, not a mock:
    prod2, _, _ = create_product(conn, {
        "name": "Barcoded Milk", "brand": "Test",
        "barcode": "5999888777666", "default_unit": "pack"})
    res = lookup_barcode(conn, "5999888777666")
    check("barcode: products are checked before foods (D7)",
          res["source"] == "product"
          and res["product"]["name"] == "Barcoded Milk",
          str(res)[:200])

    def _unknown(path, params=None):
        return {"status": 0}

    def _down(path, params=None):
        return None

    foods_mod._off_get = _unknown
    try:
        res = lookup_barcode(conn, "0000000000000")
        check("barcode: an unknown barcode returns 'unknown', no food",
              res["source"] == "unknown" and res["food"] is None,
              str(res))
    finally:
        foods_mod._off_get = real_off_get
    food_u, created_u = create_unknown_food(conn, "0000000000000")
    check("barcode: unknown barcode is saved with NULL macros + "
          "needs_review, never 0",
          created_u is True and food_u["kcal_per_serving"] is None
          and food_u["kcal_per_100g"] is None
          and food_u["confidence"] == "unknown"
          and food_u["needs_review"] is True,
          str(food_u))
    foods_mod._off_get = _boom
    try:
        res = lookup_barcode(conn, "0000000000000")
        check("barcode: the second scan of an unknown barcode is "
              "local (saved on the first scan)",
              res["source"] == "food" and not calls,
              str(res)[:200])
    finally:
        foods_mod._off_get = real_off_get
    foods_mod._off_get = _down
    try:
        res = lookup_barcode(conn, "1111111111111")
        check("barcode: OFF unreachable returns 'unavailable', "
              "gracefully",
              res["source"] == "unavailable" and res["food"] is None,
              str(res))
        r = requests.post(base + "/api/foods/lookup-barcode",
                          json={"barcode": "2222222222222"}, headers=hdr,
                          timeout=10)
        check("barcode API: OFF unreachable is a 200 'unavailable', "
              "not a 500",
              r.status_code == 200
              and r.json().get("source") == "unavailable",
              f"got {r.status_code} {r.text[:120]}")
    finally:
        foods_mod._off_get = real_off_get
    foods_mod._off_get = _unknown
    try:
        r = requests.post(base + "/api/foods/lookup-barcode",
                          json={"barcode": "3333333333333"}, headers=hdr,
                          timeout=10)
        body = r.json()
        check("barcode API: unknown barcode is 200 'unknown' with "
              "NULL macros + needs_review",
              r.status_code == 200 and body.get("source") == "unknown"
              and body.get("needs_review") is True
              and body["food"]["kcal_per_serving"] is None
              and body["food"]["kcal_per_100g"] is None,
              f"got {r.status_code} {r.text[:200]}")
    finally:
        foods_mod._off_get = real_off_get
    conn.close()

    # -- 10b. build_and_check.py + deploy-order guard -----------------
    r = subprocess.run(
        [sys.executable, "/tmp/verify/build_and_check.py"],
        capture_output=True, text=True, timeout=300)
    check("build_and_check.py stays 67/67 green",
          r.returncode == 0 and "67/67 checks passed" in r.stdout,
          (r.stderr + r.stdout)[-300:])
    deploy = open(os.path.join(REPO, "scripts", "deploy.sh")).read()
    migrate_at = deploy.find('run --rm "${CONTAINER}" python migrations/migrate.py')
    stop_at = deploy.find('stop "${CONTAINER}"')
    build_at = deploy.find("${COMPOSE} build")
    # The restart step — not the `up -d` inside rollback(), which
    # appears earlier in the file.
    restart_at = deploy.find('step "restart app')
    up_at = deploy.find("${COMPOSE} up -d", restart_at)
    check("deploy.sh: image builds before the migrate step",
          0 <= build_at < migrate_at,
          f"build={build_at} migrate={migrate_at}")
    check("deploy.sh: old container stops before the migrate step",
          0 <= stop_at < migrate_at,
          f"stop={stop_at} migrate={migrate_at}")
    check("deploy.sh: migrate runs in a one-off container "
          "(`run --rm`) before the app restarts (`up -d`)",
          migrate_at > 0 and 0 <= up_at and migrate_at < up_at,
          f"migrate={migrate_at} up={up_at}")
    check("deploy.sh: migrate uses the NEW image's migration code "
          "(one-off container, not the old app container)",
          'run --rm "${CONTAINER}" python migrations/migrate.py' in deploy)

    srv.shutdown()
    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for n in failed:
            print(" -", n)
        sys.exit(1)
    print("ALL REDESIGN CHECKS PASSED")


if __name__ == "__main__":
    main()
