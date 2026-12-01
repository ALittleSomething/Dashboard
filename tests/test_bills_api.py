#!/usr/bin/env python3
"""Bills CRUD + API-completeness tests — migration 008 + the gaps the
API audit found.

Run: /tmp/dash-venv/bin/python tests/test_bills_api.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- migration 7 -> 8 on a v7-shaped DB (bills.payment_method lands,
  backfilled from notes saying "charged on X", other rows stay NULL,
  row counts kept, second run is a no-op)
- bills CRUD: GET /api/bills, POST, PATCH, DELETE + the 400s (missing
  name, due_day outside 1-31, duplicate name) and 404s; 401 without key
- the other gaps the audit found, so every routine data change has an
  API route: PATCH + DELETE /api/calories, DELETE /api/transactions
  (money refunded to the paying account), DELETE /api/budgets,
  DELETE /api/transfers (money moved back), DELETE /api/work-days,
  DELETE /api/payslips, GET + PATCH /api/settings
- the Bills section: cards show name / payee / amount / due day /
  how paid, Add + Edit modals present, web add/edit/delete round-trip
- the helper CLI (scripts/add_transaction.py): dry run prints the
  payload and sends nothing; --post --direct against this test server
  adds the transaction, incl. card / path / reward rate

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

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "migrations"))

TMP = tempfile.mkdtemp(prefix="bills-test-")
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


# Live bills as they sit in the DB (names, payees, due days, amounts,
# and the notes the "how paid" info used to hide in).
LIVE_BILLS = [
    ("Rent", "YPP Lettings", 1, 929.0, "Monthly rent"),
    ("Council Tax", None, 17, 198.0, "Monthly council tax"),
    ("Lebara", "Lebara", 27, 1.48, "Monthly, charged on Zilch card"),
    ("Revolut Metal", "Revolut", 8, 14.99,
     "Monthly plan, charged on Revolut main account"),
]


def build_v7_db(path):
    """A v7-shaped DB: current schema.sql minus bills.payment_method,
    user_version 7, plus the live bills and one row of each kind the
    delete endpoints need (account, transaction, calorie entry, work
    day, budget, transfer). The full live shape is mirrored where
    migrate.py asserts it (5 agents, 10 work days, 10 accounts,
    2 budgets, 0 payslips — the payslip is added after migrating).

    The v11 schema.sql no longer has the columns a v7 DB had
    (transactions.category / account, work_days.weekday,
    budgets.categories / period_start / period_end), so they are
    re-added here first — the builder models the OLD shape, and
    migration 011 then backfills and drops them again."""
    conn = sqlite3.connect(path)
    conn.executescript(open(os.path.join(REPO, "schema.sql")).read())
    for table, col, ddl in (
            ("transactions", "category", "TEXT"),
            ("transactions", "account", "TEXT"),
            ("work_days", "weekday", "TEXT"),
            ("budgets", "categories", "TEXT"),
            ("budgets", "period_start", "TEXT"),
            ("budgets", "period_end", "TEXT")):
        cols = {r[1] for r in conn.execute(
            f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    try:
        conn.execute("ALTER TABLE bills DROP COLUMN payment_method")
    except sqlite3.Error:
        pass  # older SQLite: the column stays, migration skips it
    conn.execute("PRAGMA user_version=7")
    for name, payee, due, amount, notes in LIVE_BILLS:
        conn.execute(
            "INSERT INTO bills (name, payee, due_day, amount, notes) "
            "VALUES (?,?,?,?,?)", (name, payee, due, amount, notes))
    conn.execute(
        "INSERT INTO accounts (id, name, type, balance, currency, notes) "
        "VALUES (1, 'Revolut Savings', 'savings', 100.0, 'GBP', ''), "
        "       (2, 'Revolut Main', 'main', 10.0, 'GBP', ''), "
        "       (3, 'Revolut Credit Budget', 'savings', 0.0, 'GBP', ''), "
        "       (4, 'Revolut Personal Budget', 'savings', 0.0, 'GBP', ''), "
        "       (5, 'Revolut Combined Budget', 'savings', 0.0, 'GBP', ''), "
        "       (6, 'Revolut Combined Extra', 'savings', 0.0, 'GBP', ''), "
        "       (7, 'Revolut Joint', 'main', 0.0, 'GBP', ''), "
        "       (8, 'Lloyds Bank', 'linked', 0.0, 'GBP', ''), "
        "       (9, 'PayPal', 'wallet', 0.0, 'GBP', ''), "
        "       (10, 'Aqua Credit Card', 'credit', 0.0, 'GBP', '')")
    conn.execute(
        "INSERT INTO transactions (id, tx_date, merchant, amount, "
        "category, account, account_id, note) VALUES "
        "(1, '2026-11-30', 'SpiceMarket', 5.0, 'Groceries', "
        " 'Revolut Savings', 1, '2x Delight Dosa batter')")
    conn.execute(
        "UPDATE accounts SET balance = balance - 5.0 WHERE id = 1")
    conn.execute(
        "INSERT INTO calorie_entries (id, entry_date, item, kcal, "
        "purchase_id) VALUES (1, '2026-11-30', 'Dosa', 300, 1)")
    for i, (work_date, weekday) in enumerate((
            ("2026-11-25", "Wednesday"), ("2026-11-26", "Thursday"),
            ("2026-11-27", "Friday"), ("2026-11-28", "Saturday"),
            ("2026-12-01", "Tuesday"), ("2026-12-02", "Wednesday"),
            ("2026-12-03", "Thursday"), ("2026-12-04", "Friday"),
            ("2026-12-05", "Saturday"), ("2026-12-07", "Monday")),
            start=1):
        conn.execute(
            "INSERT INTO work_days (id, work_date, weekday, start_time, "
            "end_time, break_minutes, work_minutes, transport_status) "
            "VALUES (?,?,?,?,?,?,?, 'covered')",
            (i, work_date, weekday, "09:00", "17:30", 60, 450))
    conn.execute(
        "INSERT INTO budgets (id, name, categories, daily_target, "
        "pot_account_id, period_start, period_end) VALUES "
        "(1, 'Combined Budget', 'Groceries', 5.0, 1, '2026-11-30', "
        "'2026-12-27'), "
        "(2, 'Personal Budget', 'Work food', 2.5, 1, '2026-11-30', "
        "'2026-12-27')")
    conn.execute(
        "INSERT INTO transfers (id, from_account_id, to_account_id, "
        "amount, transfer_date, note) VALUES (1, 1, 2, 20.0, "
        "'2026-11-30', 'top-up')")
    conn.execute(
        "UPDATE accounts SET balance = balance - 20.0 WHERE id = 1")
    conn.execute(
        "UPDATE accounts SET balance = balance + 20.0 WHERE id = 2")
    for name in ("JARVIS", "EDITH", "FRIDAY", "DUM-E", "U"):
        conn.execute(
            "INSERT INTO agents (name, role, host, status) "
            "VALUES (?, 'test role', 'test host', 'off')", (name,))
    for key, value in (("daily_calorie_target", ""),
                       ("monthly_budget", ""),
                       ("category_budgets", "{}"),
                       ("contract_hours_per_week", "37.5"),
                       ("budget_anchor_day", "28"),
                       ("budget_period_start", "2026-11-30"),
                       ("budget_period_end", "2026-12-27")):
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)",
                     (key, value))
    conn.commit()
    conn.close()


def seed_payslip_after_migration():
    """migrate.py asserts 0 payslips after the run, so the payslip the
    DELETE test needs is added after migrating, before the server
    starts."""
    conn = sqlite3.connect(DB)
    conn.execute(
        "INSERT INTO payslips (id, pay_month, gross_pay, net_pay) "
        "VALUES (1, '2026-11', 1000.0, 800.0)")
    conn.commit()
    conn.close()


def start_server(handler_or_app, host="127.0.0.1", port=0):
    from werkzeug.serving import make_server
    srv = make_server(host, port, handler_or_app, threaded=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def main():
    # -- 1. migration 7 -> 8 ----------------------------------------
    build_v7_db(DB)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("v7-shaped DB starts at user_version 7", v == 7, f"got {v}")
    check("v7-shaped DB has no bills.payment_method column",
          "payment_method" not in {r[1] for r in
                                   conn.execute("PRAGMA table_info(bills)")},
          str([r[1] for r in conn.execute("PRAGMA table_info(bills)")]))
    before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("calorie_entries", "transactions", "bills",
                        "accounts", "work_days", "payslips", "budgets",
                        "transfers")}
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0", r.returncode == 0,
          (r.stderr + r.stdout)[-300:])
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("DB is user_version 11 after migration", v == 11, f"got {v}")
    after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
             for t in before}
    check("existing rows preserved by migration", before == after,
          f"{before} -> {after}")
    bills = {r["name"]: dict(r) for r in
             conn.execute("SELECT * FROM bills").fetchall()}
    check("backfill: Lebara payment_method from notes ('Zilch card')",
          bills["Lebara"]["payment_method"] == "Zilch card",
          str(bills["Lebara"]))
    check("backfill: Revolut Metal payment_method from notes "
          "('Revolut main account')",
          bills["Revolut Metal"]["payment_method"]
          == "Revolut main account", str(bills["Revolut Metal"]))
    check("backfill: Rent + Council Tax stay NULL (nothing to infer)",
          bills["Rent"]["payment_method"] is None
          and bills["Council Tax"]["payment_method"] is None,
          str({k: v["payment_method"] for k, v in bills.items()}))
    check("backfill: notes untouched",
          bills["Lebara"]["notes"] == "Monthly, charged on Zilch card"
          and bills["Rent"]["notes"] == "Monthly rent")
    conn.close()

    # -- 2. migration re-runnable ------------------------------------
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("second migrate.py run exits 0 (no-op)", r.returncode == 0,
          (r.stderr + r.stdout)[-300:])
    check("second run keeps user_version 11",
          sqlite3.connect(DB).execute(
              "PRAGMA user_version").fetchone()[0] == 11)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    bills2 = {r["name"]: r["payment_method"] for r in
              conn.execute("SELECT name, payment_method FROM bills")}
    check("second run does not rewrite the backfill",
          bills2["Lebara"] == "Zilch card"
          and bills2["Revolut Metal"] == "Revolut main account"
          and bills2["Rent"] is None)
    conn.close()

    # -- 3. API, live server ------------------------------------------
    seed_payslip_after_migration()
    srv = start_server(app_mod.app)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Api-Key": "test-key"}

    def bal(name):
        rows = requests.get(base + "/api/accounts", headers=hdr).json()
        return [a for a in rows if a["name"] == name][0]["balance"]

    # ---- bills CRUD ----
    check("GET /api/bills without key -> 401",
          requests.get(base + "/api/bills").status_code == 401)
    r = requests.get(base + "/api/bills", headers=hdr)
    got = r.json()
    check("GET /api/bills returns the 4 bills, due-day order",
          r.status_code == 200 and len(got) == 4
          and [b["due_day"] for b in got] == [1, 8, 17, 27]
          and all("payment_method" in b for b in got),
          f"{r.status_code} {str(got)[:200]}")
    r = requests.post(base + "/api/bills", headers=hdr, json={
        "name": "Test Sub", "payee": "Test Co", "due_day": 15,
        "amount": 9.99, "payment_method": "Test card"})
    check("POST /api/bills creates (201, all fields round-trip)",
          r.status_code == 201 and r.json()["name"] == "Test Sub"
          and r.json()["due_day"] == 15
          and r.json()["payment_method"] == "Test card",
          f"{r.status_code} {r.text[:200]}")
    bill_id = r.json()["id"]
    r = requests.post(base + "/api/bills", headers=hdr,
                      json={"payee": "No Name"})
    check("POST /api/bills without name -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = requests.post(base + "/api/bills", headers=hdr,
                      json={"name": "Bad Day", "due_day": 32})
    check("POST /api/bills due_day 32 -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = requests.post(base + "/api/bills", headers=hdr,
                      json={"name": "Rent", "amount": 1})
    check("POST /api/bills duplicate name -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = requests.patch(base + f"/api/bills/{bill_id}", headers=hdr,
                       json={"amount": 12.5, "payment_method": "Other card"})
    check("PATCH /api/bills partial update (amount + how paid)",
          r.status_code == 200 and r.json()["amount"] == 12.5
          and r.json()["payment_method"] == "Other card"
          and r.json()["name"] == "Test Sub",
          f"{r.status_code} {r.text[:200]}")
    r = requests.patch(base + f"/api/bills/{bill_id}", headers=hdr,
                       json={"due_day": 0})
    check("PATCH /api/bills due_day 0 -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = requests.patch(base + "/api/bills/999999", headers=hdr,
                       json={"amount": 1})
    check("PATCH /api/bills unknown id -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")
    r = requests.patch(base + f"/api/bills/{bill_id}", headers=hdr,
                       json={"name": "Rent"})
    check("PATCH /api/bills to a duplicate name -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = requests.patch(base + f"/api/bills/{bill_id}", headers=hdr,
                       json={"payment_method": None})
    check("PATCH /api/bills null clears payment_method",
          r.status_code == 200 and r.json()["payment_method"] is None,
          f"{r.status_code} {r.text[:200]}")
    r = requests.delete(base + f"/api/bills/{bill_id}", headers=hdr)
    check("DELETE /api/bills removes it",
          r.status_code == 200 and r.json() == {"deleted": bill_id},
          f"{r.status_code} {r.text[:120]}")
    r = requests.delete(base + f"/api/bills/{bill_id}", headers=hdr)
    check("DELETE /api/bills again -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")
    r = requests.get(base + "/api/bills", headers=hdr)
    check("GET /api/bills back to 4 after delete",
          len(r.json()) == 4, str(len(r.json())))
    r = requests.get(base + "/api/summary", headers=hdr)
    by_name = {b["name"]: b for b in r.json()["bills"]}
    check("GET /api/summary bills carry payment_method",
          by_name["Lebara"]["payment_method"] == "Zilch card"
          and by_name["Rent"]["payment_method"] is None,
          str(by_name.get("Lebara")))

    # ---- settings ----
    r = requests.get(base + "/api/settings", headers=hdr)
    check("GET /api/settings returns the settings object",
          r.status_code == 200
          and r.json().get("budget_anchor_day") == "28"
          and r.json().get("contract_hours_per_week") == "37.5",
          f"{r.status_code} {r.text[:200]}")
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"daily_calorie_target": "2000",
                             "budget_anchor_day": 28})
    check("PATCH /api/settings upserts (number + anchor day)",
          r.status_code == 200
          and r.json()["daily_calorie_target"] == "2000"
          and r.json()["budget_anchor_day"] == "28",
          f"{r.status_code} {r.text[:200]}")
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"daily_calorie_target": "not-a-number"})
    check("PATCH /api/settings non-numeric target -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = requests.patch(base + "/api/settings", headers=hdr,
                       json={"budget_anchor_day": 31})
    check("PATCH /api/settings anchor day 31 -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = requests.patch(base + "/api/settings", headers=hdr, json={})
    check("PATCH /api/settings empty body -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")

    # ---- calories PATCH + DELETE ----
    r = requests.patch(base + "/api/calories/1", headers=hdr,
                       json={"kcal": 350, "item": "Dosa (2x)"})
    check("PATCH /api/calories edits kcal + item",
          r.status_code == 200 and r.json()["kcal"] == 350
          and r.json()["item"] == "Dosa (2x)",
          f"{r.status_code} {r.text[:200]}")
    r = requests.patch(base + "/api/calories/1", headers=hdr,
                       json={"purchase_id": 999999})
    check("PATCH /api/calories unknown purchase -> 400",
          r.status_code == 400, f"{r.status_code} {r.text[:120]}")
    r = requests.patch(base + "/api/calories/999999", headers=hdr,
                       json={"kcal": 1})
    check("PATCH /api/calories unknown id -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")
    r = requests.delete(base + "/api/calories/1", headers=hdr)
    check("DELETE /api/calories removes it",
          r.status_code == 200 and r.json() == {"deleted": 1},
          f"{r.status_code} {r.text[:120]}")
    r = requests.delete(base + "/api/calories/1", headers=hdr)
    check("DELETE /api/calories again -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")

    # ---- transactions DELETE refunds the account ----
    check("Savings is £75 before the tx delete "
          "(100 - 5 dosa - 20 transfer)",
          bal("Revolut Savings") == 75.0, str(bal("Revolut Savings")))
    r = requests.delete(base + "/api/transactions/1", headers=hdr)
    check("DELETE /api/transactions removes it",
          r.status_code == 200 and r.json() == {"deleted": 1},
          f"{r.status_code} {r.text[:120]}")
    check("DELETE /api/transactions refunds £5 to Savings (£80)",
          bal("Revolut Savings") == 80.0, str(bal("Revolut Savings")))
    r = requests.delete(base + "/api/transactions/1", headers=hdr)
    check("DELETE /api/transactions again -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")

    # ---- transfers DELETE moves the money back ----
    check("Main is £30 before the transfer delete (10 + 20)",
          bal("Revolut Main") == 30.0, str(bal("Revolut Main")))
    r = requests.delete(base + "/api/transfers/1", headers=hdr)
    check("DELETE /api/transfers removes it",
          r.status_code == 200 and r.json() == {"deleted": 1},
          f"{r.status_code} {r.text[:120]}")
    check("DELETE /api/transfers reverses: Savings £100, Main £10",
          bal("Revolut Savings") == 100.0 and bal("Revolut Main") == 10.0,
          f"Savings {bal('Revolut Savings')} Main {bal('Revolut Main')}")
    r = requests.delete(base + "/api/transfers/1", headers=hdr)
    check("DELETE /api/transfers again -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")

    # ---- budgets / work-days / payslips DELETE ----
    r = requests.delete(base + "/api/budgets/1", headers=hdr)
    check("DELETE /api/budgets removes it",
          r.status_code == 200 and r.json() == {"deleted": 1},
          f"{r.status_code} {r.text[:120]}")
    r = requests.delete(base + "/api/budgets/1", headers=hdr)
    check("DELETE /api/budgets again -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")
    r = requests.delete(base + "/api/work-days/1", headers=hdr)
    check("DELETE /api/work-days removes it",
          r.status_code == 200 and r.json() == {"deleted": 1},
          f"{r.status_code} {r.text[:120]}")
    r = requests.delete(base + "/api/work-days/1", headers=hdr)
    check("DELETE /api/work-days again -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")
    r = requests.delete(base + "/api/payslips/1", headers=hdr)
    check("DELETE /api/payslips removes it",
          r.status_code == 200 and r.json() == {"deleted": 1},
          f"{r.status_code} {r.text[:120]}")
    r = requests.delete(base + "/api/payslips/1", headers=hdr)
    check("DELETE /api/payslips again -> 404",
          r.status_code == 404, f"{r.status_code} {r.text[:120]}")

    # -- 4. Bills section + web forms -------------------------------
    s = requests.Session()
    r = s.get(base + "/dashboard?tab=finance", allow_redirects=False)
    check("dashboard without login redirects to /login",
          r.status_code == 302 and "/login" in r.headers.get("Location", ""))
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("login works", r.status_code == 302, str(r.status_code))
    r = s.get(base + "/dashboard?tab=finance")
    check("Finance tab shows all 4 bills with How paid",
          r.status_code == 200 and "Bills &amp; subscriptions" in r.text
          and "Zilch card" in r.text
          and "Revolut main account" in r.text
          and "How paid" in r.text
          and "£929.00" in r.text and "£1.48" in r.text,
          f"{r.status_code} len={len(r.text)}")
    check("Finance tab has Add-bill + Edit-bill modals",
          'id="modal-add-bill"' in r.text
          and 'id="modal-edit-bill"' in r.text
          and 'id="edit-bill-form"' in r.text)
    check("Finance tab has no per-bill amount-only edit modals left",
          'modal-bill-' not in r.text)
    r = s.get(base + "/dashboard?tab=overview")
    check("Overview bills table has a How paid column",
          "How paid" in r.text and "Zilch card" in r.text,
          f"{r.status_code} len={len(r.text)}")
    r = s.post(base + "/bills/add?tab=finance", data={
        "name": "Web Sub", "payee": "Web Co", "due_day": "5",
        "amount": "3.33", "payment_method": "Web card"},
        allow_redirects=False)
    check("web POST /bills/add adds the bill",
          r.status_code == 302, f"{r.status_code} {r.text[:200]}")
    r = requests.get(base + "/api/bills", headers=hdr)
    web_bill = [b for b in r.json() if b["name"] == "Web Sub"]
    check("web-added bill visible via the API",
          len(web_bill) == 1 and web_bill[0]["payment_method"] == "Web card"
          and web_bill[0]["due_day"] == 5, str(web_bill))
    web_id = web_bill[0]["id"]
    r = s.post(base + f"/bills/{web_id}?tab=finance", data={
        "name": "Web Sub", "payee": "Web Co", "due_day": "6",
        "amount": "4.44", "payment_method": "Changed card", "notes": ""},
        allow_redirects=False)
    check("web POST /bills/<id> edits every field",
          r.status_code == 302, f"{r.status_code} {r.text[:200]}")
    r = requests.get(base + "/api/bills", headers=hdr)
    edited = [b for b in r.json() if b["id"] == web_id][0]
    check("web edit landed (due 6th, £4.44, Changed card)",
          edited["due_day"] == 6 and edited["amount"] == 4.44
          and edited["payment_method"] == "Changed card", str(edited))
    r = s.post(base + f"/bills/{web_id}/delete?tab=finance",
               allow_redirects=False)
    check("web POST /bills/<id>/delete removes it",
          r.status_code == 302, f"{r.status_code} {r.text[:200]}")
    r = requests.get(base + "/api/bills", headers=hdr)
    check("web-deleted bill gone from the API",
          all(b["id"] != web_id for b in r.json()))

    # -- 5. helper CLI -----------------------------------------------
    cli = os.path.join(REPO, "scripts", "add_transaction.py")
    r = subprocess.run(
        [sys.executable, cli, "CLI Shop", "7.25", "--category", "Shopping",
         "--card", "Zilch", "--path", "Zilch -> PayPal+ -> Revolut",
         "--reward-rate", "2"],
        capture_output=True, text=True)
    check("helper CLI dry run prints the payload, sends nothing",
          r.returncode == 0 and "DRY RUN" in r.stdout
          and '"merchant": "CLI Shop"' in r.stdout
          and '"payment_method": "Zilch"' in r.stdout,
          (r.stderr + r.stdout)[-300:])
    n_before = len(requests.get(base + "/api/transactions",
                                headers=hdr).json())
    env = dict(os.environ, DASHBOARD_API_URL=base,
               DASHBOARD_API_KEY="test-key")
    r = subprocess.run(
        [sys.executable, cli, "CLI Shop", "7.25", "--category", "Shopping",
         "--account-id", "2", "--card", "Zilch",
         "--path", "Zilch -> PayPal+ -> Revolut", "--reward-rate", "2",
         "--direct", "--post"],
        capture_output=True, text=True, env=env)
    check("helper CLI --post --direct adds the transaction",
          r.returncode == 0 and "added transaction id" in r.stdout,
          (r.stderr + r.stdout)[-300:])
    rows = requests.get(base + "/api/transactions", headers=hdr).json()
    cli_tx = [t for t in rows if t["merchant"] == "CLI Shop"]
    check("CLI transaction has card / path / reward rate, deducted "
          "from Main (£10 -> £2.75)",
          len(rows) == n_before + 1 and len(cli_tx) == 1
          and cli_tx[0]["payment_method"] == "Zilch"
          and cli_tx[0]["payment_path"] == "Zilch -> PayPal+ -> Revolut"
          and cli_tx[0]["reward_rate"] == 2.0
          and bal("Revolut Main") == 2.75,
          f"{str(cli_tx)[:300]} Main={bal('Revolut Main')}")

    srv.shutdown()
    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for n in failed:
            print(" -", n)
        sys.exit(1)
    print("ALL BILLS API TESTS PASSED")


if __name__ == "__main__":
    main()
