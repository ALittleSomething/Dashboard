#!/usr/bin/env python3
"""Budgets + balances tests — migration 006 + 007 + accounts/budgets/
transfers API + Finance tab.

Run: /tmp/dash-venv/bin/python tests/test_budgets.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- migration 5 -> 8 on a v5-shaped DB (rows kept, bills amounts kept,
  10 accounts seeded with the consolidated balances — everything in
  the one Savings pot, £2,195.71 — 2 budgets seeded, 0 transfers,
  1 budget setting (anchor day only — the old period start/end
  settings are no longer seeded), second run is a no-op; the v7
  payment columns land on transactions, NULL for existing rows)
- budget period math (anchor day 28; first period 2026-11-30 ->
  2026-12-27; later periods 28th -> 27th)
- budget summary math, incl. the dosa case (Combined today £5.00 of
  £5.00, rollover £0) and a rollover case (unspent days add up)
- accounts CRUD + delete-blocked-when-referenced
- transfers: the two planned top-ups (£67.50 Savings -> Personal,
  £135.00 Savings -> Combined), balance math, and the 400s
  (same account, zero/negative amount, unknown account); a transfer
  from an empty pot is never blocked — it goes through with a warning
  and the pot goes below zero
- no spending without an account: a money-out transaction without
  account_id -> 400 (API + web form), £0 rows still post without one
- daily auto-rollover (POST /api/budgets/rollover): the known case
  (Combined £5/day, £2 spent on 1 Dec -> £3 moves to Extra),
  idempotent on re-run, and rollover_due drops to what is still
  outstanding after the move
- transaction creation deducting from the named account, and the
  web delete giving the money back
- payment method / path / reward rate: API + web form round-trip,
  negative rate -> 400, Rewards column + earned amount on the page
- /api/summary accounts + budgets blocks
- Finance tab rendering (balances, budgets, transfers, Paid from)
- UI redesign: no manual balance editing anywhere (web route gone,
  no balance inputs on the page), Add-record modal with Payment /
  Transfer tabs, Settings pop-up with one sub-panel per page,
  budget + bill edit panels, scrollable lists, daily + period-left
  hero, single budgets section, Note last in the transactions table,
  linked-record pop-ups (GET single endpoints, session auth),
  calories nutrition hero + charts + day cards

NOT tested here: `docker build` / `docker compose up` — Docker is not
installed on this VM; the image build must be done on the VPS at deploy time.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import date

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "migrations"))

TMP = tempfile.mkdtemp(prefix="budgets-test-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)
import migrate  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {extra}" if extra and not cond else ""))


TODAY = date.today()

# The live finance log as it sits in the DB: the 6 December tickets
# (£0.00) + the dosa batter (£5.00, Groceries, 30 Nov), plus two
# extra rows so the budget math has something to chew on.
TICKETS = [
    ("2026-12-01", "CX5496LN"),
    ("2026-12-02", "736L8W78"),
    ("2026-12-03", "JC8R538C"),
    ("2026-12-04", "52KBWH2X"),
    ("2026-12-05", "TJBR7L2C"),
    ("2026-12-07", "WFHBFGR3"),
]

# Seeded work days (mirrors the live v5 DB — migration 006 must not
# lose them; migrate.py asserts 10 after the run).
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


def build_v5_db(path):
    """A v5-shaped DB: full v7 schema.sql minus the v6+v7 objects,
    user_version 5, plus rows mirroring the live DB (2 calorie
    entries, 10 transactions incl. the 6 December tickets + the dosa
    + 3 budget-math rows, 1 grocery item, 5 agents, 10 work days,
    bills with their real amounts).

    The v11 schema.sql no longer has the columns/tables a v5 DB had
    (transactions.category / account, work_days.weekday,
    grocery_items), so they are re-created here first — the builder
    models the OLD shape, and migration 011 then backfills and
    drops them again."""
    conn = sqlite3.connect(path)
    conn.executescript(open(os.path.join(REPO, "schema.sql")).read())
    for table, col, ddl in (
            ("transactions", "category", "TEXT"),
            ("transactions", "account", "TEXT"),
            ("work_days", "weekday", "TEXT")):
        cols = {r[1] for r in conn.execute(
            f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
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
    for table in ("accounts", "budgets", "transfers"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("DROP INDEX IF EXISTS idx_tx_account")
    try:
        conn.execute("ALTER TABLE transactions DROP COLUMN account_id")
    except sqlite3.Error:
        pass  # older SQLite: the column stays, migration skips it
    for col in ("payment_method", "payment_path", "reward_rate"):
        try:
            conn.execute(f"ALTER TABLE transactions DROP COLUMN {col}")
        except sqlite3.Error:
            pass  # older SQLite: the column stays, migration skips it
    conn.execute("PRAGMA user_version=5")
    conn.execute(
        "INSERT INTO calorie_entries (entry_date, item, kcal) "
        "VALUES ('2026-11-29', 'Coffee Shake', 595), "
        "       ('2026-11-30', 'Cream Éclair', 323)")
    for i, (travel, ref) in enumerate(TICKETS, start=1):
        conn.execute(
            "INSERT INTO transactions (id, tx_date, merchant, amount, "
            "category, account, note) VALUES (?,?,?,?,?,?,?)",
            (i, "2026-11-30", "Uber (Merseyrail)", 0.0, "Transport",
             "Free", f"Train ticket, travel {travel}, booking {ref}"))
    conn.execute(
        "INSERT INTO transactions (id, tx_date, merchant, amount, "
        "category, account, note) VALUES "
        "(7, '2026-11-30', 'SpiceMarket', 5.0, 'Groceries', 'Teya', "
        "'2x Delight Dosa batter')")
    # budget-math rows: Pret on 30 Nov (Personal today), Sainsbury's
    # on 1 Dec (£2 of the £5 Combined day), Tesco on 2 Dec (£3).
    conn.execute(
        "INSERT INTO transactions (id, tx_date, merchant, amount, "
        "category, account, note) VALUES "
        "(8, '2026-11-30', 'Pret', 2.0, 'Work food', 'Revolut Metal', ''),"
        "(9, '2026-12-01', 'Sainsbury''s', 2.0, 'Groceries', 'Teya', ''),"
        "(10, '2026-12-02', 'Tesco', 3.0, 'Groceries', 'Teya', '')")
    conn.execute(
        "INSERT INTO grocery_items (name, quantity, unit, purchase_id, "
        "store, price) VALUES ('Delight Dosa batter', 2, 'pack', 7, "
        "'SpiceMarket L1', 2.5)")
    for name in ("JARVIS", "EDITH", "FRIDAY", "DUM-E", "U"):
        conn.execute(
            "INSERT INTO agents (name, role, host, status) "
            "VALUES (?, 'test role', 'test host', 'off')", (name,))
    for work_date, weekday, status, ref, notes in WORK_SEED:
        conn.execute(
            "INSERT INTO work_days (work_date, weekday, start_time, "
            "end_time, break_minutes, work_minutes, transport_status, "
            "ticket_ref, notes) VALUES (?,?,?,?,?,?,?,?,?)",
            (work_date, weekday, "09:00", "17:30", 60, 450, status, ref,
             notes))
    for name, payee, due, amount in (("Rent", "YPP Lettings", 1, 929.0),
                                     ("Council Tax", None, 17, 198.0)):
        conn.execute(
            "INSERT INTO bills (name, payee, due_day, amount) "
            "VALUES (?,?,?,?)", (name, payee, due, amount))
    for key, value in (("daily_calorie_target", ""),
                       ("monthly_budget", ""),
                       ("category_budgets", "{}"),
                       ("contract_hours_per_week", "37.5")):
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)",
                     (key, value))
    conn.commit()
    conn.close()


def start_server(handler_or_app, host="127.0.0.1", port=0):
    from werkzeug.serving import make_server
    srv = make_server(host, port, handler_or_app, threaded=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def main():
    # -- 1. migration 5 -> 8 ----------------------------------------
    build_v5_db(DB)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("v5-shaped DB starts at user_version 5", v == 5, f"got {v}")
    before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("calorie_entries", "transactions",
                        "grocery_items", "agents", "work_days", "bills")}
    bills_before = {r["name"]: r["amount"] for r in
                    conn.execute("SELECT name, amount FROM bills").fetchall()}
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0", r.returncode == 0,
          (r.stderr + r.stdout)[-500:])
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("DB is user_version 11 after migration", v == 11, f"got {v}")
    after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
             for t in ("calorie_entries", "transactions",
                       "agents", "work_days", "bills")}
    check("existing rows preserved by migration",
          all(before[t] == after[t] for t in after),
          f"{before} -> {after}")
    # grocery_items is replaced by products + batches in 011, so it
    # is not in the preserved-counts comparison: the one dosa row
    # becomes product 1 + batch 1, and the table is gone.
    check("grocery row migrated to product 1 + batch 1, table dropped",
          conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE"
                       " type='table' AND name='grocery_items'"
                       ).fetchone()[0] == 0
          and conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
          == 1
          and conn.execute("SELECT COUNT(*) FROM grocery_batches"
                           ).fetchone()[0] == 1
          and conn.execute("SELECT name FROM products WHERE id = 1"
                           ).fetchone()[0] == "Delight Dosa batter")
    bills_after = {r["name"]: r["amount"] for r in
                   conn.execute("SELECT name, amount FROM bills").fetchall()}
    check("bills untouched by migration (Rent £929, Council Tax £198)",
          bills_before == bills_after == {"Rent": 929.0,
                                          "Council Tax": 198.0},
          str(bills_after))
    accts = {r["name"]: dict(r) for r in
             conn.execute("SELECT * FROM accounts").fetchall()}
    check("10 accounts seeded", len(accts) == 10, f"got {len(accts)}")
    check("consolidated balances: Savings £2,195.71, the rest £0 "
          "(PayPal £1.54)",
          accts["Revolut Savings"]["balance"] == 2195.71
          and accts["Revolut Main"]["balance"] == 0.0
          and accts["Revolut Credit Budget"]["balance"] == 0.0
          and accts["Revolut Personal Budget"]["balance"] == 0.0
          and accts["Revolut Combined Budget"]["balance"] == 0.0
          and accts["Revolut Combined Extra"]["balance"] == 0.0
          and accts["Revolut Joint"]["balance"] == 0.0
          and accts["Lloyds Bank"]["balance"] == 0.0
          and accts["PayPal"]["balance"] == 1.54
          and accts["Aqua Credit Card"]["balance"] == 0.0,
          str({k: a["balance"] for k, a in accts.items()}))
    check("consolidation maths: 2195.71 = 120.72 + 2074.42 + 0.28 + 0.29",
          abs(120.72 + 2074.42 + 0.28 + 0.29 - 2195.71) < 0.001)
    check("account types right",
          accts["Revolut Main"]["type"] == "main"
          and accts["Revolut Savings"]["type"] == "savings"
          and accts["Lloyds Bank"]["type"] == "linked"
          and accts["PayPal"]["type"] == "wallet"
          and accts["Aqua Credit Card"]["type"] == "credit")
    budgets = {r["name"]: dict(r) for r in
               conn.execute("SELECT * FROM budgets").fetchall()}
    check("2 budgets seeded", len(budgets) == 2, f"got {len(budgets)}")
    pers = budgets["Personal Budget"]
    comb = budgets["Combined Budget"]
    # The category links live in budget_categories now (011); the
    # period columns are gone (the period is computed live from the
    # salary anchor day). Same facts, new shape.
    bcats = {}
    for b_id, c_name in conn.execute(
            "SELECT bc.budget_id, c.name FROM budget_categories bc"
            " JOIN categories c ON c.id = bc.category_id"):
        bcats.setdefault(b_id, []).append(c_name)
    check("Personal Budget: Work food, £2.50/day, pot Personal, no rollover",
          bcats.get(pers["id"]) == ["Work food"]
          and pers["daily_target"] == 2.50
          and pers["pot_account_id"] == accts["Revolut Personal Budget"]["id"]
          and pers["rollover_account_id"] is None, str(pers))
    check("Combined Budget: Groceries/Eating out/Takeaway, £5/day, "
          "pot Combined, rollover Combined Extra",
          sorted(bcats.get(comb["id"], []))
          == ["Eating out", "Groceries", "Takeaway"]
          and comb["daily_target"] == 5.00
          and comb["pot_account_id"] == accts["Revolut Combined Budget"]["id"]
          and comb["rollover_account_id"]
          == accts["Revolut Combined Extra"]["id"], str(comb))
    n_transfers = conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0]
    check("0 transfers after migration (top-ups are NOT pre-applied)",
          n_transfers == 0, f"got {n_transfers}")
    settings = {r["key"]: r["value"] for r in
                conn.execute("SELECT key, value FROM settings").fetchall()}
    check("budget settings seeded (anchor 28 only — the old period "
          "start/end settings are no longer seeded)",
          settings.get("budget_anchor_day") == "28"
          and "budget_period_start" not in settings
          and "budget_period_end" not in settings,
          str(settings))
    check("transactions gained the account_id column, all NULL",
          conn.execute(
              "SELECT COUNT(*) FROM transactions WHERE account_id IS NOT NULL"
          ).fetchone()[0] == 0)
    tx_cols = {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}
    check("transactions gained the payment columns (method, path, rate)",
          all(c in tx_cols for c in ("payment_method", "payment_path",
                                     "reward_rate")), str(sorted(tx_cols)))
    check("payment columns are NULL for the pre-migration rows",
          conn.execute(
              "SELECT COUNT(*) FROM transactions WHERE payment_method "
              "IS NOT NULL OR payment_path IS NOT NULL "
              "OR reward_rate IS NOT NULL"
          ).fetchone()[0] == 0)

    # -- 2. migration re-runnable ------------------------------------
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("second migrate.py run exits 0 (no-op)", r.returncode == 0,
          (r.stderr + r.stdout)[-300:])
    check("second run changes nothing (still 10 accounts, 2 budgets)",
          conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 10
          and conn.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 2)
    check("second run keeps the consolidated balances",
          conn.execute(
              "SELECT balance FROM accounts WHERE name = 'Revolut Savings'"
          ).fetchone()[0] == 2195.71)

    # -- 3. period + summary math (pure functions, no server) --------
    check("anchor period for 30 Nov: 28 Nov -> 27 Dec",
          app_mod.anchor_period(date(2026, 11, 30), 28)
          == (date(2026, 11, 28), date(2026, 12, 27)))
    check("anchor period for 28 Dec: 28 Dec -> 27 Jan",
          app_mod.anchor_period(date(2026, 12, 28), 28)
          == (date(2026, 12, 28), date(2027, 1, 27)))
    check("anchor period for 27 Dec: 28 Nov -> 27 Dec",
          app_mod.anchor_period(date(2026, 12, 27), 28)
          == (date(2026, 11, 28), date(2026, 12, 27)))
    row = conn.execute(
        "SELECT * FROM budgets WHERE name = 'Combined Budget'").fetchone()
    check("anchor period wins for 30 Nov (no stored stub period — "
          "periods are anchor-only, salary day 28th)",
          app_mod.budget_period_for(row, date(2026, 11, 30), 28)
          == (date(2026, 11, 28), date(2026, 12, 27)))
    check("period rolls to the anchor period once the stub ends (28 Dec)",
          app_mod.budget_period_for(row, date(2026, 12, 28), 28)
          == (date(2026, 12, 28), date(2027, 1, 27)))

    s30 = app_mod.budget_summary(conn, date(2026, 11, 30))
    by_name = {b["name"]: b for b in s30["budgets"]}
    check("summary 30 Nov: period 2026-11-28 -> 2026-12-27, anchor 28",
          s30["period_start"] == "2026-11-28"
          and s30["period_end"] == "2026-12-27"
          and s30["anchor_day"] == 28, str(s30))
    c30 = by_name["Combined Budget"]
    check("dosa case: Combined today £5.00 of £5.00, £0 left, "
          "27 days left, rollover £0 (period £10.00 here — the test DB "
          "also holds the 1–2 Dec rows; live it is £5.00)",
          c30["spent_today"] == 5.00 and c30["remaining_today"] == 0.00
          and c30["spent_period"] == 10.00 and c30["days_left"] == 27
          and c30["rollover_due"] == 0.0
          and c30["remaining_period"] == 135.00, str(c30))
    p30 = by_name["Personal Budget"]
    check("30 Nov: Personal today £2.00 of £2.50, £0.50 left, no rollover",
          p30["spent_today"] == 2.00 and p30["remaining_today"] == 0.50
          and p30["spent_period"] == 2.00 and p30["rollover_due"] is None
          and p30["remaining_period"] == 68.00, str(p30))
    s3 = app_mod.budget_summary(conn, date(2026, 12, 3))
    by_name3 = {b["name"]: b for b in s3["budgets"]}
    c3 = by_name3["Combined Budget"]
    check("3 Dec: Combined period £10.00 (5+2+3), rollover £5.00 "
          "(0 on 30 Nov + £3 on 1 Dec + £2 on 2 Dec), today £0, 24 days left",
          c3["spent_period"] == 10.00 and c3["rollover_due"] == 5.00
          and c3["spent_today"] == 0.00 and c3["remaining_today"] == 5.00
          and c3["days_left"] == 24 and c3["remaining_period"] == 125.00,
          str(c3))
    check("3 Dec: Personal period £2.00, still no rollover account",
          by_name3["Personal Budget"]["spent_period"] == 2.00
          and by_name3["Personal Budget"]["rollover_due"] is None)
    check("allocation_total uses absolute values: a -£5 account "
          "does not shrink the denominator (100 + 5, not 100 - 5)",
          app_mod.allocation_total(
              [{"balance": 100.0}, {"balance": -5.0}, {"balance": 0.0},
               {"balance": None}]) == 105.0)
    conn.close()

    # -- 4. API + web, live server ------------------------------------
    srv = start_server(app_mod.app)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Api-Key": "test-key"}

    def bal(name):
        rows = requests.get(base + "/api/accounts", headers=hdr).json()
        return [a for a in rows if a["name"] == name][0]["balance"]

    check("GET /api/accounts without key -> 401",
          requests.get(base + "/api/accounts").status_code == 401)
    r = requests.get(base + "/api/accounts", headers=hdr)
    check("GET /api/accounts returns 10 accounts",
          r.status_code == 200 and len(r.json()) == 10,
          f"{r.status_code} {len(r.json()) if r.status_code == 200 else r.text[:100]}")

    r = requests.get(base + "/api/summary", headers=hdr)
    s = r.json()
    check("GET /api/summary: accounts total £2,197.25 (2195.71 + 1.54)",
          r.status_code == 200
          and s["accounts"]["total"] == 2197.25
          and len(s["accounts"]["accounts"]) == 10, str(s.get("accounts")))
    check("GET /api/summary: budgets block has both daily budgets",
          len(s["budgets"]["budgets"]) == 2
          and {b["name"] for b in s["budgets"]["budgets"]}
          == {"Personal Budget", "Combined Budget"}
          and {b["daily_target"] for b in s["budgets"]["budgets"]}
          == {2.5, 5.0}, str(s.get("budgets")))

    r = requests.get(base + "/api/budgets/summary?today=2026-11-30",
                     headers=hdr)
    by_name = {b["name"]: b for b in r.json()["budgets"]}
    check("summary endpoint, dosa case: Combined 5.00/5.00, rollover 0.0",
          r.status_code == 200
          and by_name["Combined Budget"]["spent_today"] == 5.00
          and by_name["Combined Budget"]["remaining_today"] == 0.00
          and by_name["Combined Budget"]["rollover_due"] == 0.0,
          r.text[:200])
    r = requests.get(base + "/api/budgets/summary?today=2026-12-03",
                     headers=hdr)
    by_name = {b["name"]: b for b in r.json()["budgets"]}
    check("summary endpoint, 3 Dec: Combined rollover £5.00, period £10.00",
          by_name["Combined Budget"]["rollover_due"] == 5.00
          and by_name["Combined Budget"]["spent_period"] == 10.00,
          r.text[:200])

    # accounts CRUD
    r = requests.post(base + "/api/accounts", headers=hdr, json={
        "name": "Test Pot", "type": "savings", "balance": 10.0})
    check("POST account -> 201", r.status_code == 201, r.text[:200])
    pot_id = r.json().get("id")
    check("new account fields stored",
          r.json()["balance"] == 10.0 and r.json()["type"] == "savings"
          and r.json()["currency"] == "GBP", r.text[:200])
    r = requests.post(base + "/api/accounts", headers=hdr, json={
        "name": "Test Pot", "type": "savings"})
    check("POST duplicate account name -> 400", r.status_code == 400,
          r.text[:120])
    r = requests.post(base + "/api/accounts", headers=hdr, json={
        "name": "Bad Type", "type": "vault"})
    check("POST invalid account type -> 400", r.status_code == 400)
    r = requests.post(base + "/api/accounts", headers=hdr, json={
        "name": ""})
    check("POST account without name -> 400", r.status_code == 400)
    r = requests.patch(base + f"/api/accounts/{pot_id}", headers=hdr,
                       json={"balance": 25.0})
    check("PATCH account balance -> 400 (balances move through "
          "transactions/transfers, never by direct set)",
          r.status_code == 400 and "cannot be set directly" in r.text,
          r.text[:200])
    check("rejected balance PATCH leaves the balance at 10.00",
          bal("Test Pot") == 10.0, str(bal("Test Pot")))
    r = requests.patch(base + f"/api/accounts/{pot_id}", headers=hdr,
                       json={"type": "vault"})
    check("PATCH invalid type -> 400", r.status_code == 400)
    r = requests.patch(base + "/api/accounts/999999", headers=hdr,
                       json={"balance": 1.0})
    check("PATCH missing account -> 404", r.status_code == 404)

    # budgets CRUD
    r = requests.get(base + "/api/budgets", headers=hdr)
    check("GET /api/budgets returns 2 budgets",
          r.status_code == 200 and len(r.json()) == 2, r.text[:120])
    r = requests.post(base + "/api/budgets", headers=hdr, json={
        "name": "Test Budget", "categories": "Shopping",
        "daily_target": 10.0, "period_start": "2026-11-30",
        "period_end": "2026-12-27"})
    check("POST budget -> 201", r.status_code == 201, r.text[:200])
    budget_id = r.json().get("id")
    r = requests.post(base + "/api/budgets", headers=hdr, json={
        "name": "Test Budget"})
    check("POST duplicate budget name -> 400", r.status_code == 400)
    r = requests.post(base + "/api/budgets", headers=hdr, json={
        "name": "Bad Pot", "pot_account_id": 999999})
    check("POST budget with unknown pot account -> 400",
          r.status_code == 400)
    r = requests.post(base + "/api/budgets", headers=hdr, json={
        "name": "Bad Period", "daily_target": 1.0,
        "period_start": "2026-12-27", "period_end": "2026-11-30"})
    check("POST budget with period fields: they are ignored (no period "
          "columns any more) -> 201, no period keys in response",
          r.status_code == 201 and "period_start" not in r.json()
          and "period_end" not in r.json(), r.text[:200])
    r = requests.patch(base + f"/api/budgets/{budget_id}", headers=hdr,
                       json={"daily_target": 12.5})
    check("PATCH budget daily_target 10 -> 12.5",
          r.status_code == 200 and r.json()["daily_target"] == 12.5,
          r.text[:200])
    r = requests.patch(base + "/api/budgets/999999", headers=hdr,
                       json={"daily_target": 1.0})
    check("PATCH missing budget -> 404", r.status_code == 404)

    # transfers — the two planned top-ups, then the 400s
    accts = {a["name"]: a for a in
             requests.get(base + "/api/accounts", headers=hdr).json()}
    sav_id = accts["Revolut Savings"]["id"]
    per_id = accts["Revolut Personal Budget"]["id"]
    com_id = accts["Revolut Combined Budget"]["id"]
    ext_id = accts["Revolut Combined Extra"]["id"]
    main_id = accts["Revolut Main"]["id"]
    r = requests.post(base + "/api/transfers", headers=hdr, json={
        "from_account_id": sav_id, "to_account_id": per_id,
        "amount": 67.50, "transfer_date": "2026-11-30",
        "note": "Personal Budget top-up, 1-27 Dec"})
    check("transfer £67.50 Savings -> Personal Budget -> 201",
          r.status_code == 201 and r.json()["amount"] == 67.50
          and r.json()["from_account"] == "Revolut Savings"
          and r.json()["to_account"] == "Revolut Personal Budget",
          r.text[:200])
    check("balances after first top-up: Savings £2,128.21, Personal £67.50",
          bal("Revolut Savings") == 2128.21
          and bal("Revolut Personal Budget") == 67.50,
          f"{bal('Revolut Savings')} / {bal('Revolut Personal Budget')}")
    r = requests.post(base + "/api/transfers", headers=hdr, json={
        "from_account_id": sav_id, "to_account_id": com_id,
        "amount": 135.00, "transfer_date": "2026-11-30",
        "note": "Combined Budget top-up, 1-27 Dec"})
    check("transfer £135.00 Savings -> Combined Budget -> 201",
          r.status_code == 201, r.text[:200])
    check("balances after second top-up: Savings £1,993.21, Combined £135.00",
          bal("Revolut Savings") == 1993.21
          and bal("Revolut Combined Budget") == 135.00,
          f"{bal('Revolut Savings')} / {bal('Revolut Combined Budget')}")
    r = requests.post(base + "/api/transfers", headers=hdr, json={
        "from_account_id": sav_id, "to_account_id": sav_id,
        "amount": 1.0})
    check("transfer from == to -> 400", r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/transfers", headers=hdr, json={
        "from_account_id": sav_id, "to_account_id": per_id, "amount": 0})
    check("transfer amount 0 -> 400", r.status_code == 400)
    r = requests.post(base + "/api/transfers", headers=hdr, json={
        "from_account_id": sav_id, "to_account_id": per_id,
        "amount": -5.0})
    check("transfer negative amount -> 400", r.status_code == 400)
    r = requests.post(base + "/api/accounts", headers=hdr, json={
        "name": "Warning Pot", "type": "savings", "balance": 0})
    check("throwaway Warning Pot created for the transfer test",
          r.status_code == 201, r.text[:120])
    warn_id = r.json().get("id")
    joint_id = accts["Revolut Joint"]["id"]
    r = requests.post(base + "/api/transfers", headers=hdr, json={
        "from_account_id": warn_id, "to_account_id": joint_id,
        "amount": 1.0})
    check("transfer from an empty pot (£0) -> 201 with a warning "
          "(never blocked; the pot goes £1.00 below zero)",
          r.status_code == 201 and "warning" in r.json()
          and "below zero" in r.json()["warning"], r.text[:200])
    check("warned transfer leaves the pot at -£1.00 (Joint +£1.00, "
          "net total unchanged)",
          bal("Warning Pot") == -1.00 and bal("Revolut Joint") == 1.00,
          f"{bal('Warning Pot')} / {bal('Revolut Joint')}")
    r = requests.post(base + "/api/transfers", headers=hdr, json={
        "from_account_id": 999999, "to_account_id": per_id, "amount": 1.0})
    check("transfer from unknown account -> 400", r.status_code == 400)
    r = requests.get(base + "/api/transfers", headers=hdr)
    check("GET /api/transfers lists the 2 top-ups + the warned transfer",
          r.status_code == 200 and len(r.json()) == 3
          and {t["amount"] for t in r.json()} == {67.50, 135.00, 1.00},
          r.text[:200])

    # transaction creation deducts from the named account
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Tesco", "amount": 1.50, "date": "2026-12-03",
        "category": "Groceries", "account_id": sav_id})
    check("POST transaction with account_id -> 201, label filled from account",
          r.status_code == 201 and r.json()["account_id"] == sav_id
          and r.json()["account"] == "Revolut Savings", r.text[:200])
    check("Savings deducted: £1,993.21 -> £1,991.71",
          bal("Revolut Savings") == 1991.71,
          str(bal("Revolut Savings")))
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Nope", "amount": 1.0, "account_id": 999999})
    check("POST transaction with unknown account_id -> 400",
          r.status_code == 400)
    before = bal("Revolut Savings")
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Cash", "amount": 2.0, "date": "2026-12-03",
        "category": "Other"})
    check("POST money-out without account_id -> 400 (no spending "
          "without an account), balance unchanged",
          r.status_code == 400 and "account is required" in r.text
          and bal("Revolut Savings") == before, r.text[:200])
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Free Ticket", "amount": 0.0, "date": "2026-12-03",
        "category": "Transport"})
    check("POST £0 transaction without account_id -> 201 (exempt)",
          r.status_code == 201 and r.json()["account_id"] is None,
          r.text[:200])
    # explicit unlink on PATCH is a correction: the deduction is
    # refunded and the row shows no account (e.g. a spend already
    # reflected in a starting balance). Re-linking restores it.
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Unlink Me", "amount": 10.0, "date": "2026-12-03",
        "category": "Shopping", "account_id": sav_id})
    unlink_id = r.json()["id"]
    before = bal("Revolut Savings")
    r = requests.patch(base + f"/api/transactions/{unlink_id}",
                       headers=hdr, json={"account_id": None})
    check("PATCH account_id null -> 200, deduction refunded, no account",
          r.status_code == 200 and r.json()["account_id"] is None
          and bal("Revolut Savings") == before + 10.0, r.text[:200])
    r = requests.patch(base + f"/api/transactions/{unlink_id}",
                       headers=hdr, json={"amount": 12.0})
    check("PATCH amount on account-less row -> 400 (still needs account)",
          r.status_code == 400 and "account is required" in r.text,
          r.text[:200])
    r = requests.patch(base + f"/api/transactions/{unlink_id}",
                       headers=hdr, json={"account_id": sav_id})
    check("PATCH re-link account -> 200, deduction applied again",
          r.status_code == 200 and r.json()["account_id"] == sav_id
          and bal("Revolut Savings") == before, r.text[:200])
    r = requests.delete(base + f"/api/transactions/{unlink_id}",
                        headers=hdr)
    check("DELETE unlinked-then-relinked row -> 200, balance restored",
          r.status_code == 200 and bal("Revolut Savings") == before + 10.0,
          r.text[:200])

    # payment method / path / reward rate round-trip (migration 007)
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Zilch Test Shop", "amount": 100.0, "date": "2026-12-03",
        "category": "Shopping", "account_id": sav_id,
        "payment_method": "Zilch",
        "payment_path": "Zilch → PayPal+ → Revolut Savings",
        "reward_rate": 2.0})
    check("POST transaction with card + path + rate -> 201, fields stored",
          r.status_code == 201
          and r.json()["payment_method"] == "Zilch"
          and r.json()["payment_path"] == "Zilch → PayPal+ → Revolut Savings"
          and r.json()["reward_rate"] == 2.0, r.text[:300])
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Bad Rate", "amount": 1.0, "account_id": sav_id,
        "reward_rate": -1})
    check("POST transaction with negative reward_rate -> 400",
          r.status_code == 400)
    txs = requests.get(base + "/api/transactions", headers=hdr).json()
    zt = [t for t in txs if t["merchant"] == "Zilch Test Shop"]
    check("GET /api/transactions includes the payment fields",
          len(zt) == 1 and zt[0]["payment_method"] == "Zilch"
          and zt[0]["payment_path"] == "Zilch → PayPal+ → Revolut Savings"
          and zt[0]["reward_rate"] == 2.0
          and zt[0]["reward_earned"] == 2.0, str(zt))
    plain = [t for t in txs if t["merchant"] == "Tesco"][0]
    check("transactions without the new fields store NULLs",
          plain["payment_method"] is None
          and plain["payment_path"] is None
          and plain["reward_rate"] is None, str(plain))

    # account delete rules
    r = requests.delete(base + f"/api/accounts/{sav_id}", headers=hdr)
    check("DELETE account referenced by transfers/transactions -> 400",
          r.status_code == 400, r.text[:120])
    r = requests.delete(base + "/api/accounts/999999", headers=hdr)
    check("DELETE missing account -> 404", r.status_code == 404)
    r = requests.delete(base + f"/api/accounts/{pot_id}", headers=hdr)
    check("DELETE unreferenced account -> 200",
          r.status_code == 200 and r.json().get("deleted") == pot_id,
          r.text[:120])

    # -- 5. web UI -----------------------------------------------------
    s = requests.Session()
    r = s.get(base + "/dashboard", allow_redirects=False)
    check("dashboard without login redirects to /login",
          r.status_code == 302 and "/login" in r.headers.get("Location", ""))
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("correct password logs in", r.status_code == 302, str(r.status_code))
    r = s.get(base + "/dashboard?tab=finance")
    body = r.text
    check("Finance tab renders (200)", r.status_code == 200,
          str(r.status_code))
    check("Finance tab shows the Savings balance after the API moves "
          "(£1,891.71 — £1,993.21 less the £1.50 Tesco row and the "
          "£100 Zilch test row, both now deducted from Savings)",
          "Revolut Savings" in body and "1,891.71" in body, "")
    check("Finance tab shows the budget period label (salary 28th)",
          "salary 28th" in body, "")
    if date(2026, 11, 30) <= TODAY <= date(2026, 12, 27):
        check("Finance tab shows '30 Nov – 27 Dec 2026 (salary 28th)'",
              "30 Nov – 27 Dec 2026 (salary 28th)" in body, "")
    check("Finance tab has a Paid from column + account dropdown",
          "Paid from" in body and "account_id" in body, "")
    check("Finance tab has the transfer form",
          "From…" in body and "To…" in body, "")
    check("Finance tab shows the dosa transaction",
          "SpiceMarket" in body and "2x Delight Dosa batter" in body, "")
    # web transfer form: £5 Combined -> Main
    r = s.post(base + "/transfers/add",
               data={"from_account_id": str(com_id),
                     "to_account_id": str(main_id), "amount": "5.00",
                     "transfer_date": "2026-12-03",
                     "note": "web transfer test"})
    check("web transfer form posts and redirects to the dashboard",
          r.status_code == 200 and "web transfer test" in r.text,
          str(r.status_code))
    check("web transfer moved the money (Combined £130.00, Main £5.00)",
          bal("Revolut Combined Budget") == 130.00
          and bal("Revolut Main") == 5.00,
          f"{bal('Revolut Combined Budget')} / {bal('Revolut Main')}")
    # web transaction add with the account dropdown
    r = s.post(base + "/transactions/add",
               data={"merchant": "Web Shop Test", "amount": "2.00",
                     "tx_date": "2026-12-03", "category": "Work food",
                     "account_id": str(per_id), "note": ""})
    check("web add-transaction form posts and redirects",
          r.status_code == 200 and "Web Shop Test" in r.text,
          str(r.status_code))
    check("web transaction deducted Personal Budget (£67.50 -> £65.50)",
          bal("Revolut Personal Budget") == 65.50,
          str(bal("Revolut Personal Budget")))
    txs = requests.get(base + "/api/transactions", headers=hdr).json()
    web_tx = [t for t in txs if t["merchant"] == "Web Shop Test"]
    check("web transaction stored with account_id + account label",
          len(web_tx) == 1 and web_tx[0]["account_id"] == per_id
          and web_tx[0]["account"] == "Revolut Personal Budget",
          str(web_tx))
    r = s.get(base + "/dashboard?tab=finance")
    check("Finance tab shows the web transaction paid from Personal Budget",
          "Web Shop Test" in r.text and "Revolut Personal Budget" in r.text)
    # web add-transaction form with the card fields (migration 007)
    r = s.post(base + "/transactions/add",
               data={"merchant": "Web Card Test", "amount": "10.00",
                     "tx_date": "2026-12-03", "category": "Shopping",
                     "account_id": str(sav_id),
                     "payment_method": "Curve",
                     "payment_path": "Curve → Revolut Metal",
                     "reward_rate": "0.5", "note": ""})
    check("web add-transaction with card fields posts and redirects",
          r.status_code == 200 and "Web Card Test" in r.text,
          str(r.status_code))
    txs = requests.get(base + "/api/transactions", headers=hdr).json()
    wct = [t for t in txs if t["merchant"] == "Web Card Test"]
    check("web transaction stored its card + path + rate",
          len(wct) == 1 and wct[0]["payment_method"] == "Curve"
          and wct[0]["payment_path"] == "Curve → Revolut Metal"
          and wct[0]["reward_rate"] == 0.5, str(wct))
    fin = s.get(base + "/dashboard?tab=finance").text
    check("Finance tab has a How paid column",
          "How paid" in fin, "")
    check("Finance tab has a Rewards column",
          '<th class="num">Rewards</th>' in fin, "")
    check("Finance tab shows the Zilch payment path + earned £2.00 (2%)",
          "Zilch → PayPal+ → Revolut Savings" in fin
          and "£2.00 (2%)" in fin, "")
    check("Finance tab shows the Curve row + earned £0.05 (0.5%)",
          "Curve → Revolut Metal" in fin
          and "£0.05 (0.5%)" in fin, "")
    check("Add-record Payment tab has Card / Path / Cashback fields",
          'name="payment_method"' in fin and 'name="payment_path"' in fin
          and 'name="reward_rate"' in fin, "")
    check("Card field has a datalist of cards used before",
          'id="card-list"' in fin and 'value="Zilch"' in fin
          and 'value="Curve"' in fin, "")
    # web delete gives the money back
    r = s.post(base + f"/transactions/{web_tx[0]['id']}/delete")
    check("web delete posts and redirects",
          r.status_code == 200, str(r.status_code))
    check("deleted transaction refunds the account (£65.50 -> £67.50)",
          bal("Revolut Personal Budget") == 67.50,
          str(bal("Revolut Personal Budget")))
    # -- new UI: no manual balance editing, Add-record modal, --------
    # -- Settings pop-up, edit panels, scrollable lists -------------
    r = s.get(base + "/dashboard?tab=finance")
    fin = r.text
    check("Finance tab has NO balance-edit form (manual editing removed)",
          'action="/accounts/' not in fin and "Set balance" not in fin)
    check("web balance-edit route is gone (POST /accounts/<id> -> 404)",
          s.post(base + "/accounts/1",
                 data={"balance": "1.00"}).status_code == 404)
    check("Finance tab has the Add-record modal (Payment + Transfer tabs)",
          'id="modal-add-record"' in fin and "Add record" in fin
          and 'data-modal-tab="payment"' in fin
          and 'data-modal-tab="transfer"' in fin
          and 'action="/transactions/add"' in fin
          and 'action="/transfers/add"' in fin)
    check("Finance tab hero shows left-to-spend today",
          "left today" in fin)
    check("Finance tab hero shows period left as its own line",
          "left in the period" in fin)
    check("Finance tab has no duplicate budgets section",
          "Edit daily target" not in fin)
    check("Finance settings panel lists daily budgets to edit",
          "Daily budgets" in fin and "Edit target" in fin
          and "Combined Budget" in fin)
    tx_head = fin.index("<h3>Transactions</h3>")
    tx_table = fin[tx_head:]
    check("Transactions table has Note last, before the actions",
          tx_table.index('<th class="num">Amount</th>')
          < tx_table.index("<th>Note</th>"))
    check("Finance tab has the linked-record pop-up modal",
          'id="modal-linked-record"' in fin)
    check("Finance tab shows the balances allocation bar",
          'class="bal-bar"' in fin and "Where the money sits" in fin)
    check("Finance tab has the Settings pop-up with a panel per page",
          'id="modal-settings"' in fin
          and all(f'data-settings-panel="{p}"' in fin for p in
                  ("overview", "calories", "finance", "groceries",
                   "work", "agents", "uploads")))
    check("Finance tab has gear shortcuts to the settings pop-up",
          'data-open-settings="finance"' in fin)
    check("Finance tab has budget + bill edit panels",
          'id="modal-budget-' in fin and 'id="modal-edit-bill"' in fin
          and 'id="modal-add-bill"' in fin)
    check("Finance tab lists are scrollable",
          "scroll-list" in fin)
    # budget edit panel route: raise Combined 5.00 -> 6.00, then back
    budgets = requests.get(base + "/api/budgets", headers=hdr).json()
    comb = [b for b in budgets if b["name"] == "Combined Budget"][0]
    r = s.post(base + f"/budgets/{comb['id']}",
               data={"daily_target": "6.00", "notes": comb["notes"] or ""})
    check("web budget edit posts and redirects",
          r.status_code == 200, str(r.status_code))
    budgets = requests.get(base + "/api/budgets", headers=hdr).json()
    comb2 = [b for b in budgets if b["name"] == "Combined Budget"][0]
    check("web budget edit stored (daily target £5.00 -> £6.00)",
          comb2["daily_target"] == 6.00, str(comb2["daily_target"]))
    r = s.post(base + f"/budgets/{comb['id']}",
               data={"daily_target": "5.00", "notes": comb["notes"] or ""})
    budgets = requests.get(base + "/api/budgets", headers=hdr).json()
    comb3 = [b for b in budgets if b["name"] == "Combined Budget"][0]
    check("web budget edit restores the £5.00 target",
          comb3["daily_target"] == 5.00, str(comb3["daily_target"]))
    r = s.post(base + "/budgets/999999", data={"daily_target": "1.00"})
    check("web budget edit for a missing budget -> 404",
          r.status_code == 404, str(r.status_code))
    # settings pop-up form: monthly budget + return to the right tab
    r = s.post(base + "/settings",
               data={"daily_calorie_target": "", "monthly_budget": "100",
                     "tab": "overview"}, allow_redirects=False)
    check("settings form posts and redirects back to its tab",
          r.status_code == 302 and "tab=overview" in r.headers.get("Location", ""),
          str(r.status_code) + " " + r.headers.get("Location", ""))
    r = s.get(base + "/dashboard?tab=overview")
    check("settings form stored the monthly budget (£100.00)",
          "100.00" in r.text and "Monthly budget" in r.text)
    # every tab renders with the new shell (gear + scrollable lists)
    for t in ("overview", "calories", "groceries", "work", "agents", "uploads"):
        r = s.get(base + f"/dashboard?tab={t}")
        check(f"{t} tab renders with a settings gear",
              r.status_code == 200 and f'data-open-settings="{t}"' in r.text,
              str(r.status_code))
    r = s.get(base + "/dashboard?tab=calories")
    check("Calories tab has the Add-entry modal, not an inline form",
          'id="modal-add-entry"' in r.text
          and 'action="/calories/add"' in r.text)
    check("Calories tab has the nutrition hero (today / this week / this month)",
          "cal-hero" in r.text and "Today" in r.text
          and "This week" in r.text and "This month" in r.text
          and "macro-bars" in r.text and "cal-chart" in r.text
          and "macro-donut" in r.text)
    check("Calories tab groups entries into day cards",
          "day-card" in r.text and "Coffee Shake" in r.text
          and "Cream Éclair" in r.text)
    # single-record GETs for the linked-record pop-up (session auth)
    r = s.get(base + "/api/transactions/7")
    tx7 = r.json()
    check("GET /api/transactions/<id> returns the row + linked groceries",
          r.status_code == 200 and tx7["merchant"] == "SpiceMarket"
          and tx7["reward_earned"] is None
          and len(tx7["linked_groceries"]) == 1
          and tx7["linked_groceries"][0]["product"] == "Delight Dosa batter"
          and tx7["linked_calories"] == [], str(tx7)[:300])
    r = s.get(base + "/api/transactions/999999")
    check("GET /api/transactions/<missing id> -> 404",
          r.status_code == 404, str(r.status_code))
    r = s.get(base + "/api/calories/1")
    check("GET /api/calories/<id> returns the entry",
          r.status_code == 200 and r.json()["item"] == "Coffee Shake",
          str(r.status_code))
    r = s.get(base + "/api/calories/999999")
    check("GET /api/calories/<missing id> -> 404",
          r.status_code == 404, str(r.status_code))
    r = s.get(base + "/api/groceries/1")
    gr1 = r.json()
    check("GET /api/groceries/<id> returns the item + linked purchase",
          r.status_code == 200 and gr1["name"] == "Delight Dosa batter"
          and gr1.get("purchase", {}).get("merchant") == "SpiceMarket",
          str(gr1)[:300])
    r = s.get(base + "/api/groceries/999999")
    check("GET /api/groceries/<missing id> -> 404",
          r.status_code == 404, str(r.status_code))
    r = s.get(base + "/dashboard?tab=groceries")
    check("Groceries tab has the Add-item modal",
          'id="modal-add-grocery"' in r.text
          and 'action="/groceries/add"' in r.text)
    r = s.get(base + "/dashboard?tab=work")
    check("Work tab has Add-work-day and Add-payslip modals",
          'id="modal-add-workday"' in r.text
          and 'id="modal-add-payslip"' in r.text)
    r = s.get(base + "/dashboard?tab=uploads")
    check("Uploads tab has the upload modal with the same form id",
          'id="modal-upload"' in r.text and 'id="upload-form"' in r.text)

    # -- 6. daily auto-rollover (POST /api/budgets/rollover) ----------
    # Known case: Combined £5/day, £2 spent on 1 Dec -> £3 moves to
    # Extra. Runs last: it moves money (Combined £130 -> £127,
    # Extra £0 -> £3) and nothing after it asserts those balances.
    r = requests.post(base + "/api/budgets/rollover", headers=hdr,
                      json={"day": "2026-12-01"})
    check("POST /api/budgets/rollover 1 Dec -> 200, one result",
          r.status_code == 200 and len(r.json().get("results", [])) == 1,
          r.text[:200])
    res = r.json()["results"][0]
    check("rollover moves the known £3.00 (5.00 - 2.00 spent)",
          res["budget"] == "Combined Budget" and res["amount"] == 3.00
          and res["transfer_id"] is not None
          and res["skipped_reason"] is None, str(res))
    check("rollover balances: Combined £130 -> £127, Extra £0 -> £3",
          bal("Revolut Combined Budget") == 127.00
          and bal("Revolut Combined Extra") == 3.00,
          f"{bal('Revolut Combined Budget')} / "
          f"{bal('Revolut Combined Extra')}")
    n_tr = len(requests.get(base + "/api/transfers", headers=hdr).json())
    r = requests.post(base + "/api/budgets/rollover", headers=hdr,
                      json={"day": "2026-12-01"})
    res2 = r.json()["results"][0]
    check("rollover re-run for the same day moves nothing twice "
          "(idempotent by date)",
          r.status_code == 200 and res2["transfer_id"] is None
          and res2["amount"] == 0.0
          and res2["skipped_reason"] == "nothing left to move for this day"
          and len(requests.get(base + "/api/transfers", headers=hdr).json())
          == n_tr, str(res2))
    r = requests.get(base + "/api/budgets/summary?today=2026-12-03",
                     headers=hdr)
    c3 = [b for b in r.json()["budgets"]
          if b["name"] == "Combined Budget"][0]
    check("rollover_due is outstanding-only after the move "
          "(3 Dec: £5.00 was due, £3.00 moved, £2.00 left)",
          c3["rollover_due"] == 2.00, str(c3))
    r = requests.post(base + "/api/budgets/rollover", headers=hdr,
                      json={"day": "not-a-date"})
    check("POST /api/budgets/rollover with a bad day -> 400",
          r.status_code == 400, r.text[:120])

    srv.shutdown()
    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for n in failed:
            print(" -", n)
        sys.exit(1)
    print("ALL BUDGET TESTS PASSED")


if __name__ == "__main__":
    main()
