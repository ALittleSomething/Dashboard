#!/usr/bin/env python3
"""Roadmap backend tests — system-analysis items 2, 7, 9, 12 (DB parts)
+ the queue claim/requeue pieces for the stuck-queue sweeper.

Run: ~/workspace/.dash-venv/bin/python tests/test_roadmap_backend.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- migration 8 -> 10 on a v8-shaped DB (pack_date column + dosa
  backfill to 2026-11-25, transfers.rollover_day + unique index,
  idx_tx_account + idx_calories_date, upload_queue.claimed_at;
  the retention settings are NOT seeded — the prune falls back to
  30/90 days when they are missing; second run is a no-op)
- agent_events prune (POST /api/agents/prune): old info rows go,
  recent rows stay, warn/alert rows kept longer, settings respected,
  re-run prunes nothing
- balance reconciliation (GET /api/accounts/reconcile): clean DB
  reports zero diff everywhere; a deliberately drifted DB reports
  the exact difference; pre-seed NULL-account rows are excluded;
  API-created accounts report no expected balance
- account-delete guard also checks budgets (pot + rollover)
- settings allowlist: unknown keys -> 400, retention keys validated
- rollover double-run impossibility: API re-run moves nothing, and
  a direct duplicate (to_account_id, rollover_day) INSERT raises
  sqlite3.IntegrityError
- delete_transaction refund failure: the delete fails and the row
  survives (no silent money loss)
- pre-seed account_id PATCH: linking an account to a transaction
  dated before the account was created -> 400; a legitimate
  unlink/re-link on a later-dated row still works
- pack_date round-trip (POST/PATCH/GET) + the dosa backfill
- account rename cascade onto the transaction `account` label
- queue claim stamps claimed_at; requeue (POST /api/queue/<id>/requeue)
  moves processing -> pending, clears processed_by/claimed_at, 409s
  from any other state

NOT tested here: `docker build` / `docker compose up` — Docker is not
installed on this VM; the image build must be done on the VPS at deploy time.
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "migrations"))

TMP = tempfile.mkdtemp(prefix="roadmap-backend-test-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)
from dashboard.services.finance import (  # noqa: E402
    create_transfer,
    delete_transaction,
)

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {extra}" if extra and not cond else ""))


TODAY = date.today()
NOW = datetime.now()
FMT = "%Y-%m-%d %H:%M:%S"


def days_ago(n):
    return (NOW - timedelta(days=n)).strftime(FMT)


def build_v8_db(path):
    """A v8-shaped DB: init_db() seeds the full live shape (10
    accounts with the consolidated balances, 2 budgets, 5 agents,
    10 work days, bills, 5 settings), then the v9/v10 objects are
    stripped back out and the version stamped 8. Plus the rows the
    roadmap items need: the Delight Dosa batter (pack date only in
    its notes, expiry 2026-12-20) and two pre-seed transactions
    (account_id NULL, dated before the accounts were created)."""
    app_mod.init_db()
    conn = sqlite3.connect(path)
    # The v11 schema.sql has no grocery_items table and no
    # transactions.category / account columns, so the v8 shape is
    # re-created here: the grocery table WITHOUT pack_date (that is
    # what migration 009 adds), plus the two dropped text columns.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS grocery_items ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " name TEXT NOT NULL, quantity REAL, unit TEXT,"
        " purchase_id INTEGER REFERENCES transactions(id)"
        " ON DELETE SET NULL,"
        " store TEXT, price REAL, expiry_date TEXT,"
        " storage TEXT, status TEXT NOT NULL DEFAULT 'fresh',"
        " notes TEXT,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now')) )")
    for col in ("category", "account"):
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(transactions)")}
        if col not in cols:
            conn.execute(
                f"ALTER TABLE transactions ADD COLUMN {col} TEXT")
    # Model the live shape: the seeded accounts were created BEFORE
    # the scenario's activity (as on the live DB, seeded 30 Nov),
    # while the pre-seed transactions below are dated before that —
    # so the pre-seed PATCH/POST guards fire, but a spend dated
    # yesterday (the rollover test's £2 row) is legitimately postable.
    conn.execute(
        "UPDATE accounts SET created_at = ?",
        ((NOW - timedelta(days=5)).strftime(FMT),))
    conn.execute("DROP INDEX IF EXISTS idx_transfers_rollover_unique")
    conn.execute("DROP INDEX IF EXISTS idx_tx_account")
    conn.execute("DROP INDEX IF EXISTS idx_calories_date")
    for table, col in (("grocery_items", "pack_date"),
                       ("transfers", "rollover_day"),
                       ("upload_queue", "claimed_at")):
        try:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
        except sqlite3.Error:
            pass  # older SQLite: the column stays, migration skips it
    conn.execute("PRAGMA user_version=8")
    conn.execute(
        "INSERT INTO grocery_items (name, quantity, unit, store, price, "
        "expiry_date, notes) VALUES ('Delight Dosa batter', 2, 'pack', "
        "'SpiceMarket L1', 2.5, '2026-12-20', "
        "'Pack date 25 Nov 2026 (both packs)')")
    conn.execute(
        "INSERT INTO transactions (tx_date, merchant, amount, category, "
        "account, account_id, note) VALUES (?, 'Old Shop', 5.0, "
        "'Groceries', 'Revolut Metal', NULL, 'pre-seed spend')",
        ((TODAY - timedelta(days=6)).strftime("%Y-%m-%d"),))
    conn.execute(
        "INSERT INTO transactions (tx_date, merchant, amount, category, "
        "account, account_id, note) VALUES (?, 'Uber (Merseyrail)', 0.0, "
        "'Transport', 'Free', NULL, 'Train ticket, travel 2026-11-25')",
        ((TODAY - timedelta(days=6)).strftime("%Y-%m-%d"),))
    conn.commit()
    conn.close()


def start_server(handler_or_app, host="127.0.0.1", port=0):
    from werkzeug.serving import make_server
    srv = make_server(host, port, handler_or_app, threaded=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def sql():
    """A fresh direct connection to the test DB (the server holds its
    own connections; direct writes here are visible to it)."""
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def main():
    # -- 1. migration 8 -> 10 ---------------------------------------
    build_v8_db(DB)
    conn = sql()
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("v8-shaped DB starts at user_version 8", v == 8, f"got {v}")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(grocery_items)")}
    check("v8 DB has no pack_date column yet", "pack_date" not in cols)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(transfers)")}
    check("v8 DB has no rollover_day column yet", "rollover_day" not in cols)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(upload_queue)")}
    check("v8 DB has no claimed_at column yet", "claimed_at" not in cols)
    idx = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    check("v8 DB is missing the two indexes migrate.py must add",
          "idx_tx_account" not in idx and "idx_calories_date" not in idx,
          str(sorted(idx)))
    settings_before = {r["key"]: r["value"] for r in
                       conn.execute("SELECT key, value FROM settings")
                       .fetchall()}
    check("v8 DB has the 5 settings, no retention keys yet",
          len(settings_before) == 5
          and "agent_events_retention_days" not in settings_before,
          str(settings_before))
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0", r.returncode == 0,
          (r.stderr + r.stdout)[-500:])
    conn = sql()
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("DB is user_version 11 after migration", v == 11, f"got {v}")
    # Migration 009 backfilled the dosa pack date and 011 carried the
    # row into a batch, then dropped grocery_items — so the pack date
    # is asserted on the batch now, not on the old table.
    batch = conn.execute(
        "SELECT * FROM grocery_batches").fetchone()
    check("migration 009 backfills the dosa pack date (carried onto"
          " the batch by 011)",
          batch is not None and batch["pack_date"] == "2026-11-25",
          str(dict(batch)) if batch else "no batch row")
    check("migration 011 drops grocery_items after migrating the row",
          conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE"
                       " type='table' AND name='grocery_items'"
                       ).fetchone()[0] == 0
          and conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
          == 1)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(transfers)")}
    check("migration 009 adds transfers.rollover_day",
          "rollover_day" in cols, str(sorted(cols)))
    idx = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    check("migration 009 adds the rollover unique index",
          "idx_transfers_rollover_unique" in idx, str(sorted(idx)))
    check("migration 009 adds the two missing indexes",
          "idx_tx_account" in idx and "idx_calories_date" in idx,
          str(sorted(idx)))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(upload_queue)")}
    check("migration 010 adds upload_queue.claimed_at",
          "claimed_at" in cols, str(sorted(cols)))
    settings = {r["key"]: r["value"] for r in
                conn.execute("SELECT key, value FROM settings").fetchall()}
    check("migration 009 does NOT seed retention settings (the prune "
          "falls back to 30/90 when they are missing) — settings stay "
          "at 5 rows",
          len(settings) == 5
          and "agent_events_retention_days" not in settings
          and "agent_events_retention_warn_days" not in settings,
          str(settings))
    check("migration keeps the 10 seeded accounts + 2 budgets",
          conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 10
          and conn.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 2)
    check("migration keeps the pre-seed transactions account-less",
          conn.execute(
              "SELECT COUNT(*) FROM transactions "
              "WHERE account_id IS NOT NULL").fetchone()[0] == 0)
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("second migrate.py run exits 0 (no-op)",
          r.returncode == 0, (r.stderr + r.stdout)[-300:])
    check("second run reports already at user_version 11",
          "Already at user_version 11" in r.stdout, r.stdout[-200:])
    conn = sql()
    check("second run changes nothing (still 10 accounts, 2 budgets, "
          "dosa pack date intact on the batch)",
          conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 10
          and conn.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 2
          and conn.execute(
              "SELECT pack_date FROM grocery_batches").fetchone()[0]
          == "2026-11-25")
    conn.close()

    # -- 2. API + live server ----------------------------------------
    srv = start_server(app_mod.app)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Api-Key": "test-key"}

    def bal(name):
        rows = requests.get(base + "/api/accounts", headers=hdr).json()
        return [a for a in rows if a["name"] == name][0]["balance"]

    def acct_id(name):
        rows = requests.get(base + "/api/accounts", headers=hdr).json()
        return [a for a in rows if a["name"] == name][0]["id"]

    # -- 2a. agent_events prune --------------------------------------
    conn = sql()
    for level, created in (("info", days_ago(40)), ("info", days_ago(10)),
                           ("info", days_ago(2)), ("warn", days_ago(50)),
                           ("warn", days_ago(100)),
                           ("alert", days_ago(50))):
        conn.execute(
            "INSERT INTO agent_events (agent, level, event, created_at) "
            "VALUES ('FRIDAY', ?, ?, ?)",
            (level, f"prune test {level} {created}", created))
    conn.commit()
    check("6 prune-test events inserted",
          conn.execute("SELECT COUNT(*) FROM agent_events").fetchone()[0]
          == 6)
    conn.close()
    r = requests.post(base + "/api/agents/prune", headers=hdr)
    check("POST /api/agents/prune -> 200, prunes 2 with the default "
          "30/90-day retention (no settings set yet — the prune falls "
          "back to 30/90; info 40d + warn 100d)",
          r.status_code == 200 and r.json()["pruned"] == 2
          and r.json()["pruned_info"] == 1
          and r.json()["pruned_warn"] == 1
          and r.json()["retention_days"] == 30
          and r.json()["retention_warn_days"] == 90,
          f"{r.status_code} {r.text[:200]}")
    conn = sql()
    remaining = {(row["level"], row["created_at"]) for row in conn.execute(
        "SELECT level, created_at FROM agent_events").fetchall()}
    check("prune kept the recent info rows + the 50-day warn/alert rows",
          len(remaining) == 4
          and all(c >= days_ago(50) for _l, c in remaining
                  if _l == "info")
          and ("warn", days_ago(50)) in remaining
          and ("alert", days_ago(50)) in remaining,
          str(sorted(remaining)))
    conn.close()
    r = requests.post(base + "/api/agents/prune", headers=hdr)
    check("prune re-run with nothing due prunes 0 (safe to repeat)",
          r.status_code == 200 and r.json()["pruned"] == 0,
          r.text[:150])
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"agent_events_retention_days": 7})
    check("retention setting updatable via PATCH /api/settings",
          r.status_code == 200
          and r.json()["agent_events_retention_days"] == "7",
          r.text[:150])
    r = requests.post(base + "/api/agents/prune", headers=hdr)
    check("prune respects the new 7-day setting (info 10d now goes, "
          "info 2d stays)",
          r.status_code == 200 and r.json()["pruned"] == 1
          and r.json()["pruned_info"] == 1
          and r.json()["retention_days"] == 7,
          f"{r.status_code} {r.text[:200]}")
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"agent_events_retention_warn_days": 30})
    check("warn retention setting updatable",
          r.status_code == 200
          and r.json()["agent_events_retention_warn_days"] == "30",
          r.text[:150])
    r = requests.post(base + "/api/agents/prune", headers=hdr)
    check("prune respects the new 30-day warn setting (warn + alert "
          "50d go)",
          r.status_code == 200 and r.json()["pruned"] == 2
          and r.json()["pruned_warn"] == 2,
          f"{r.status_code} {r.text[:200]}")
    r = requests.post(base + "/api/agents/prune", headers=hdr)
    check("prune is a no-op once everything due is gone",
          r.status_code == 200 and r.json()["pruned"] == 0,
          r.text[:150])
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"agent_events_retention_days": 30,
                             "agent_events_retention_warn_days": 90})
    check("retention settings restored to 30/90",
          r.status_code == 200
          and r.json()["agent_events_retention_days"] == "30"
          and r.json()["agent_events_retention_warn_days"] == "90",
          r.text[:150])
    check("POST /api/agents/prune without key -> 401",
          requests.post(base + "/api/agents/prune").status_code == 401)

    # -- 2b. reconcile: clean DB --------------------------------------
    r = requests.get(base + "/api/accounts/reconcile", headers=hdr)
    rec = r.json()
    check("GET /api/accounts/reconcile -> 200, 10 accounts checked, "
          "all with a known (seed) opening",
          r.status_code == 200 and rec["checked"] == 10
          and rec["with_known_opening"] == 10, r.text[:200])
    check("clean DB reconciles to zero everywhere (drifted 0, total 0)",
          rec["drifted"] == 0 and rec["total_difference"] == 0
          and all(a["difference"] == 0 for a in rec["accounts"]),
          str(rec)[:400])
    check("reconcile documents the pre-seed exclusion in its notes",
          any("Pre-seed" in n and "account_id NULL" in n
              for n in rec["notes"]))
    check("reconcile reports the seed opening (Savings £2,195.71)",
          [a for a in rec["accounts"]
           if a["name"] == "Revolut Savings"][0]["opening_balance"]
          == 2195.71, str(rec["accounts"])[:300])
    check("GET /api/accounts/reconcile without key -> 401",
          requests.get(base + "/api/accounts/reconcile").status_code == 401)

    # -- 2c. account-delete guard also checks budgets ------------------
    r = requests.post(base + "/api/accounts", headers=hdr, json={
        "name": "Guard Pot", "type": "savings", "balance": 0})
    check("throwaway Guard Pot created", r.status_code == 201, r.text[:120])
    guard_id = r.json().get("id")
    r = requests.post(base + "/api/budgets", headers=hdr, json={
        "name": "Guard Budget", "categories": "Shopping",
        "daily_target": 1.0, "pot_account_id": guard_id})
    check("budget using Guard Pot as its pot -> 201",
          r.status_code == 201, r.text[:200])
    guard_budget = r.json().get("id")
    r = requests.delete(base + f"/api/accounts/{guard_id}", headers=hdr)
    check("DELETE account referenced as a budget pot -> 400 (no silent "
          "SET NULL detach)",
          r.status_code == 400 and "budget" in r.text, r.text[:150])
    r = requests.post(base + "/api/accounts", headers=hdr, json={
        "name": "Guard Roll", "type": "savings", "balance": 0})
    guard_roll = r.json().get("id")
    r = requests.patch(base + f"/api/budgets/{guard_budget}", headers=hdr,
                       json={"rollover_account_id": guard_roll})
    check("budget patched to use Guard Roll as rollover -> 200",
          r.status_code == 200, r.text[:150])
    r = requests.delete(base + f"/api/accounts/{guard_roll}", headers=hdr)
    check("DELETE account referenced as a budget rollover -> 400",
          r.status_code == 400 and "budget" in r.text, r.text[:150])
    r = requests.delete(base + f"/api/budgets/{guard_budget}", headers=hdr)
    check("DELETE the guard budget -> 200",
          r.status_code == 200, r.text[:120])
    r = requests.delete(base + f"/api/accounts/{guard_id}", headers=hdr)
    check("DELETE Guard Pot once the budget is gone -> 200",
          r.status_code == 200, r.text[:120])
    r = requests.delete(base + f"/api/accounts/{guard_roll}", headers=hdr)
    check("DELETE Guard Roll once the budget is gone -> 200",
          r.status_code == 200, r.text[:120])

    # -- 2d. settings allowlist ---------------------------------------
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"bogus_key_xyz": "1"})
    check("PATCH /api/settings with an unknown key -> 400",
          r.status_code == 400 and "bogus_key_xyz" in r.text,
          r.text[:150])
    r = requests.get(base + "/api/settings", headers=hdr)
    check("rejected unknown key was not stored",
          "bogus_key_xyz" not in r.json(), str(r.json()))
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"agent_events_retention_days": 0})
    check("PATCH retention days 0 -> 400 (must be positive)",
          r.status_code == 400, r.text[:120])
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"agent_events_retention_warn_days": "soon"})
    check("PATCH retention days 'soon' -> 400",
          r.status_code == 400, r.text[:120])
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"daily_calorie_target": "2000"})
    check("PATCH a known key still works",
          r.status_code == 200
          and r.json()["daily_calorie_target"] == "2000",
          r.text[:150])

    # -- 2e. pack_date round-trip --------------------------------------
    r = requests.get(base + "/api/groceries", headers=hdr)
    dosa = [g for g in r.json() if g["name"] == "Delight Dosa batter"]
    check("GET /api/groceries returns the backfilled dosa pack_date",
          r.status_code == 200 and len(dosa) == 1
          and dosa[0]["pack_date"] == "2026-11-25"
          and dosa[0]["expiry_date"] == "2026-12-20", r.text[:200])
    r = requests.post(base + "/api/groceries", headers=hdr, json={
        "name": "Milk", "quantity": 1, "unit": "bottle",
        "pack_date": "2026-11-28", "expiry_date": "2026-12-05"})
    check("POST grocery with pack_date -> 201, pack_date returned",
          r.status_code == 201 and r.json()["pack_date"] == "2026-11-28",
          r.text[:200])
    milk_id = r.json().get("id")
    # Single-record GETs are session-auth (the browser has no API
    # key), so log in for this one call.
    s = requests.Session()
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("login for the session-auth single-record GET works",
          r.status_code == 302, str(r.status_code))
    r = s.get(base + f"/api/groceries/{milk_id}")
    check("GET single grocery returns pack_date",
          r.status_code == 200 and r.json()["pack_date"] == "2026-11-28",
          r.text[:150])
    r = requests.patch(base + f"/api/groceries/{milk_id}", headers=hdr,
                       json={"pack_date": "2026-11-29"})
    check("PATCH grocery pack_date -> 200, updated",
          r.status_code == 200 and r.json()["pack_date"] == "2026-11-29",
          r.text[:150])

    # -- 2f. account rename cascade ------------------------------------
    r = requests.post(base + "/api/accounts", headers=hdr, json={
        "name": "Rename Me", "type": "savings", "balance": 50})
    check("Rename Me account created", r.status_code == 201, r.text[:120])
    rename_id = r.json().get("id")
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Rename Shop", "amount": 5.0,
        "date": TODAY.strftime("%Y-%m-%d"), "category": "Shopping",
        "account_id": rename_id})
    check("transaction posted against Rename Me (label auto-filled)",
          r.status_code == 201 and r.json()["account"] == "Rename Me",
          r.text[:200])
    rename_tx = r.json().get("id")
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Free Sample", "amount": 0.0,
        "date": TODAY.strftime("%Y-%m-%d"), "category": "Other",
        "account": "Something Else"})
    # v11: the TEXT account column is gone (audit R7) — a legacy
    # `account` label on an account-less row is accepted and ignored,
    # so the row posts but carries no account.
    check("£0 transaction with an unrelated label posts",
          r.status_code == 201 and r.json()["account"] is None,
          r.text[:150])
    other_tx = r.json().get("id")
    r = requests.patch(base + f"/api/accounts/{rename_id}", headers=hdr,
                       json={"name": "Renamed Pot"})
    check("PATCH account name -> 200",
          r.status_code == 200 and r.json()["name"] == "Renamed Pot",
          r.text[:150])
    txs = requests.get(base + "/api/transactions", headers=hdr).json()
    renamed = [t for t in txs if t["id"] == rename_tx][0]
    other = [t for t in txs if t["id"] == other_tx][0]
    check("rename cascades: the transaction label follows the new name",
          renamed["account"] == "Renamed Pot", str(renamed))
    check("rename leaves unrelated rows alone (no account either way)",
          other["account"] is None, str(other))
    check("rename does not move the balance (still £45.00)",
          bal("Renamed Pot") == 45.00, str(bal("Renamed Pot")))

    # -- 2g. pre-seed account_id PATCH ----------------------------------
    conn = sql()
    old_tx = conn.execute(
        "SELECT id FROM transactions WHERE merchant = 'Old Shop'"
        ).fetchone()["id"]
    conn.close()
    sav_id = acct_id("Revolut Savings")
    r = requests.patch(base + f"/api/transactions/{old_tx}", headers=hdr,
                       json={"account_id": sav_id})
    check("PATCH account_id onto a pre-seed transaction (dated before "
          "the account was created) -> 400, no double-count",
          r.status_code == 400 and "already includes that spend" in r.text,
          r.text[:200])
    check("rejected pre-seed PATCH left the Savings balance alone",
          bal("Revolut Savings") == 2195.71,
          str(bal("Revolut Savings")))
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Relink Me", "amount": 10.0,
        "date": (TODAY + timedelta(days=2)).strftime("%Y-%m-%d"),
        "category": "Shopping", "account_id": sav_id})
    check("later-dated transaction posts against Savings",
          r.status_code == 201, r.text[:150])
    relink_id = r.json().get("id")
    before = bal("Revolut Savings")
    r = requests.patch(base + f"/api/transactions/{relink_id}",
                       headers=hdr, json={"account_id": None})
    check("PATCH account_id null (explicit unlink) -> 200, refunded",
          r.status_code == 200 and r.json()["account_id"] is None
          and bal("Revolut Savings") == before + 10.0, r.text[:150])
    r = requests.patch(base + f"/api/transactions/{relink_id}",
                       headers=hdr, json={"account_id": sav_id})
    check("PATCH re-link on a later-dated row -> 200 (the guard only "
          "fires before the account's creation date)",
          r.status_code == 200 and r.json()["account_id"] == sav_id
          and bal("Revolut Savings") == before, r.text[:150])

    # -- 2g2. pre-seed account_id POST (same hole, create path) ---------
    before = bal("Revolut Savings")
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Old Shop Again", "amount": 5.0,
        "date": (TODAY - timedelta(days=6)).strftime("%Y-%m-%d"),
        "category": "Groceries", "account_id": sav_id})
    check("POST account_id on a pre-seed-dated transaction -> 400, "
          "no double-count",
          r.status_code == 400 and "already includes that spend" in r.text,
          r.text[:200])
    check("rejected pre-seed POST left the Savings balance alone",
          bal("Revolut Savings") == before,
          str(bal("Revolut Savings")))
    # (The allow-path — POST on/after the creation date works — is
    # already covered by the TODAY / TODAY+2 posts elsewhere in this
    # file, so no extra row is posted here: later checks assert exact
    # Savings balances.)

    # -- 2g3. pack_date through the web form + Groceries tab ------------
    s = requests.Session()
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("login for the groceries web-form check works",
          r.status_code in (200, 302), r.text[:150])
    r = s.post(base + "/groceries/add", data={
        "name": "Web Pack Test", "quantity": "1", "unit": "pack",
        "store": "Test Store", "expiry_date": "2026-12-20",
        "pack_date": "2026-11-24", "status": "fresh"})
    check("web /groceries/add accepts pack_date",
          r.status_code in (200, 302), r.text[:200])
    r = s.get(base + "/?tab=groceries")
    check("Groceries tab shows the packed date (dosa backfill + web item)",
          r.status_code == 200 and "Packed 2026-11-25" in r.text
          and "Packed 2026-11-24" in r.text, r.text[:300])

    # -- 2h. rollover double-run impossibility --------------------------
    com_id = acct_id("Revolut Combined Budget")
    ext_id = acct_id("Revolut Combined Extra")
    roll_day = (TODAY - timedelta(days=1)).strftime("%Y-%m-%d")
    r = requests.post(base + "/api/transactions", headers=hdr, json={
        "merchant": "Rollover Groceries", "amount": 2.0, "date": roll_day,
        "category": "Groceries", "account_id": com_id})
    check("£2 Groceries row posted for the rollover day",
          r.status_code == 201, r.text[:150])
    n_tr = len(requests.get(base + "/api/transfers", headers=hdr).json())
    r = requests.post(base + "/api/budgets/rollover", headers=hdr,
                      json={"day": roll_day})
    res = r.json()["results"][0] if r.status_code == 200 else {}
    check("rollover moves the known £3.00 (5.00 - 2.00 spent) and "
          "stamps rollover_day on the transfer",
          r.status_code == 200 and res.get("amount") == 3.00
          and res.get("transfer_id") is not None,
          r.text[:250])
    trs = requests.get(base + "/api/transfers", headers=hdr).json()
    rolled = [t for t in trs if t.get("note") == "Rollover: Combined Budget"]
    check("the rollover transfer carries rollover_day = the day rolled",
          len(rolled) == 1 and rolled[0].get("rollover_day") == roll_day,
          str(rolled)[:250])
    check("rollover balances: Combined £0 - £2 - £3 = -£5.00, "
          "Extra £0 + £3 = £3.00",
          bal("Revolut Combined Budget") == -5.00
          and bal("Revolut Combined Extra") == 3.00,
          f"{bal('Revolut Combined Budget')} / "
          f"{bal('Revolut Combined Extra')}")
    r = requests.post(base + "/api/budgets/rollover", headers=hdr,
                      json={"day": roll_day})
    res2 = r.json()["results"][0] if r.status_code == 200 else {}
    check("rollover re-run for the same day moves nothing twice",
          r.status_code == 200 and res2.get("transfer_id") is None
          and res2.get("amount") == 0.0
          and len(requests.get(base + "/api/transfers", headers=hdr)
                  .json()) == n_tr + 1,
          r.text[:250])
    conn = sql()
    dup_failed = False
    try:
        create_transfer(conn, com_id, ext_id, 1.0, roll_day,
                        "Rollover: Combined Budget", rollover_day=roll_day)
    except sqlite3.IntegrityError:
        dup_failed = True
    finally:
        conn.close()
    check("a direct duplicate (to_account_id, rollover_day) INSERT "
          "raises sqlite3.IntegrityError — a double rollover is "
          "impossible, not just unlikely",
          dup_failed)
    check("the refused duplicate moved no money (Extra still £3.00)",
          bal("Revolut Combined Extra") == 3.00,
          str(bal("Revolut Combined Extra")))

    # -- 2i. delete_transaction refund failure (service level) ----------
    scratch = os.path.join(TMP, "scratch.db")
    scon = sqlite3.connect(scratch)
    scon.row_factory = sqlite3.Row
    scon.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, "
                 "balance REAL NOT NULL DEFAULT 0)")
    scon.execute("CREATE TABLE transactions (id INTEGER PRIMARY KEY, "
                 "account_id INTEGER, amount REAL)")
    scon.execute("INSERT INTO accounts (id, balance) VALUES (1, 100.0)")
    scon.execute("INSERT INTO transactions (id, account_id, amount) "
                 "VALUES (1, 1, 10.0)")
    scon.commit()
    scon.execute(
        "CREATE TRIGGER fail_refund BEFORE UPDATE ON accounts BEGIN "
        "SELECT RAISE(ABORT, 'refund boom'); END")
    refund_failed = False
    try:
        delete_transaction(scon, 1)
    except sqlite3.Error:
        refund_failed = True
    still_there = scon.execute(
        "SELECT COUNT(*) FROM transactions WHERE id = 1").fetchone()[0]
    check("delete_transaction with a failing refund raises instead of "
          "deleting (no silent money loss)",
          refund_failed and still_there == 1,
          f"raised={refund_failed} rows_left={still_there}")
    check("failed refund leaves the balance untouched (£100.00)",
          scon.execute("SELECT balance FROM accounts WHERE id = 1")
          .fetchone()[0] == 100.0)
    scon.execute("DROP TRIGGER fail_refund")
    delete_transaction(scon, 1)
    check("with the trigger gone the delete succeeds and refunds "
          "(balance £100 -> £110, row gone)",
          scon.execute("SELECT balance FROM accounts WHERE id = 1")
          .fetchone()[0] == 110.0
          and scon.execute("SELECT COUNT(*) FROM transactions")
          .fetchone()[0] == 0)
    scon.close()

    # -- 2j. reconcile: deliberately drifted DB --------------------------
    conn = sql()
    conn.execute("UPDATE accounts SET balance = balance + 5 "
                 "WHERE name = 'Revolut Savings'")
    conn.commit()
    conn.close()
    r = requests.get(base + "/api/accounts/reconcile", headers=hdr)
    rec = r.json()
    sav = [a for a in rec["accounts"]
           if a["name"] == "Revolut Savings"][0]
    check("drifted DB: Savings reports exactly +£5.00 (stored minus "
          "expected)",
          r.status_code == 200 and sav["difference"] == 5.00
          and sav["stored_balance"] == 2190.71
          and sav["expected_balance"] == 2185.71, str(sav))
    check("drifted DB: exactly one account drifted, total +£5.00",
          rec["drifted"] == 1 and rec["total_difference"] == 5.00,
          str({k: rec[k] for k in ("drifted", "total_difference")}))
    check("the pre-seed NULL-account rows still do not affect any "
          "account (every other seeded account still reconciles to 0)",
          all(a["difference"] == 0 for a in rec["accounts"]
              if a["name"] not in ("Revolut Savings", "Renamed Pot")),
          str([(a["name"], a["difference"]) for a in rec["accounts"]
               if a["difference"]]))
    renamed = [a for a in rec["accounts"]
               if a["name"] == "Renamed Pot"][0]
    check("API-created account: opening balance recorded at creation "
          "(audit O2 — every account reconcilable), so expected is "
          "computable (stored £45.00 = £50.00 opening minus the £5.00 "
          "transaction, difference £0.00; implied opening still £50.00, "
          "the balance it was created with)",
          renamed["opening_balance"] == 50.00
          and renamed["expected_balance"] == 45.00
          and renamed["difference"] == 0.0
          and renamed["implied_opening_balance"] == 50.00,
          str(renamed))

    # -- 2k. queue claim stamps claimed_at + requeue ---------------------
    conn = sql()
    cur = conn.execute(
        "INSERT INTO upload_queue (kind, source, status) "
        "VALUES ('food', 'roadmap test', 'pending')")
    queue_id = cur.lastrowid
    conn.commit()
    conn.close()
    r = requests.get(base + "/api/queue?status=pending", headers=hdr)
    pending = [q for q in r.json() if q["id"] == queue_id]
    check("test queue item listed as pending with claimed_at null",
          len(pending) == 1 and pending[0]["status"] == "pending"
          and pending[0].get("claimed_at") is None, r.text[:200])
    r = requests.post(base + f"/api/queue/{queue_id}/claim", headers=hdr,
                      json={"agent": "FRIDAY"})
    claimed = r.json().get("claimed_at") if r.status_code == 200 else None
    claimed_ok = False
    if claimed:
        try:
            parsed = datetime.strptime(claimed, FMT)
            claimed_ok = (NOW - timedelta(minutes=5)) <= parsed <= (
                datetime.now() + timedelta(minutes=1))
        except ValueError:
            claimed_ok = False
    check("claim -> 200, processing, processed_by FRIDAY, claimed_at "
          "stamped as UTC 'YYYY-MM-DD HH:MM:SS' just now",
          r.status_code == 200 and r.json()["status"] == "processing"
          and r.json()["processed_by"] == "FRIDAY" and claimed_ok,
          f"{r.status_code} {r.text[:200]}")
    r = requests.post(base + f"/api/queue/{queue_id}/claim", headers=hdr,
                      json={"agent": "FRIDAY"})
    check("second claim on the same item -> 409",
          r.status_code == 409, r.text[:120])
    r = requests.post(base + f"/api/queue/{queue_id}/requeue", headers=hdr,
                      json={})
    check("requeue -> 200, back to pending, processed_by + claimed_at "
          "cleared",
          r.status_code == 200 and r.json()["status"] == "pending"
          and r.json()["processed_by"] is None
          and r.json().get("claimed_at") is None,
          f"{r.status_code} {r.text[:200]}")
    r = requests.post(base + f"/api/queue/{queue_id}/requeue", headers=hdr,
                      json={})
    check("requeue from pending -> 409 (only processing re-queues)",
          r.status_code == 409, r.text[:120])
    r = requests.post(base + f"/api/queue/{queue_id}/claim", headers=hdr,
                      json={"agent": "FRIDAY"})
    check("claim again after requeue -> 200 (the item is claimable)",
          r.status_code == 200 and r.json()["status"] == "processing",
          r.text[:150])
    r = requests.post(base + f"/api/queue/{queue_id}/resolve", headers=hdr,
                      json={"status": "done", "result_summary": "test"})
    check("resolve the re-claimed item -> 200 (claim stamp does not "
          "break resolve)",
          r.status_code == 200 and r.json()["status"] == "done",
          r.text[:150])
    r = requests.post(base + f"/api/queue/{queue_id}/requeue", headers=hdr,
                      json={})
    check("requeue from done -> 409",
          r.status_code == 409, r.text[:120])
    r = requests.post(base + "/api/queue/999999/requeue", headers=hdr,
                      json={})
    check("requeue of a missing item -> 404",
          r.status_code == 404, r.text[:120])
    r = requests.post(base + "/api/queue/999999/claim", headers=hdr,
                      json={"agent": "FRIDAY"})
    check("claim of a missing item -> 404",
          r.status_code == 404, r.text[:120])
    check("claim without key -> 401",
          requests.post(base + f"/api/queue/{queue_id}/claim",
                        json={"agent": "FRIDAY"}).status_code == 401)
    check("requeue without key -> 401",
          requests.post(base + f"/api/queue/{queue_id}/requeue",
                        json={}).status_code == 401)

    srv.shutdown()
    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for n in failed:
            print(" -", n)
        sys.exit(1)
    print("ALL ROADMAP BACKEND TESTS PASSED")


if __name__ == "__main__":
    main()
