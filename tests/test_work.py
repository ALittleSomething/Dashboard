#!/usr/bin/env python3
"""Work tracking tests — migration 005 + work-days/payslips API + Work tab.

Run: /tmp/dash-venv/bin/python tests/test_work.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- migration 4 -> 8 on a v4-shaped DB (rows kept, 10 work days seeded,
  correct refs/statuses, Dec purchase links resolve to the matching
  transactions, 25 Nov transport unknown)
- migration 005 re-runnable with no changes on second run
- hours math (450 min/day; 25-28 Nov week = 30.0h work, 4.0h break,
  34.0h on site; 1-5 Dec week = 37.5h work, exactly the contract)
- summary endpoint math incl. per-week vs 37.5 and needs_ticket
- create/patch validation (duplicate date 400, end<=start 400,
  break>=span 400, future default not_covered, past default unknown)
- payslip CRUD + duplicate month 400
- Work tab rendering (summary cards, needs-ticket panel, empty payslip
  state, edit pages)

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
from datetime import date, timedelta

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "migrations"))

TMP = tempfile.mkdtemp(prefix="work-test-")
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
FUTURE = TODAY + timedelta(days=30)   # always in the future
PAST = TODAY - timedelta(days=30)     # always in the past

# The six December tickets as they sit in the live finance log:
# Uber (Merseyrail), £0.00, note holds the booking ref + travel date.
TICKETS = [
    ("2026-12-01", "CX5496LN"),
    ("2026-12-02", "736L8W78"),
    ("2026-12-03", "JC8R538C"),
    ("2026-12-04", "52KBWH2X"),
    ("2026-12-05", "TJBR7L2C"),
    ("2026-12-07", "WFHBFGR3"),
]
NOV_REFS = {
    "2026-11-26": "N524G8BF",
    "2026-11-27": "43N8TFJ6",
    "2026-11-28": "93F36KHR",
}


def build_v4_db(path):
    """A v4-shaped DB: full v5 schema.sql minus the work tables,
    user_version 4, plus rows mirroring the live DB (2 calorie entries,
    7 transactions incl. the 6 December tickets, 1 grocery item,
    5 agents).

    The v11 schema.sql no longer has the columns/tables a v4 DB had
    (transactions.category / account, grocery_items), so they are
    re-created here first — the builder models the OLD shape, and
    migration 011 then backfills and drops them again."""
    conn = sqlite3.connect(path)
    conn.executescript(open(os.path.join(REPO, "schema.sql")).read())
    for table, col, ddl in (
            ("transactions", "category", "TEXT"),
            ("transactions", "account", "TEXT")):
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
    for table in ("work_days", "payslips"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("PRAGMA user_version=4")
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
    conn.execute(
        "INSERT INTO grocery_items (name, quantity, unit, purchase_id, "
        "store, price) VALUES ('Delight Dosa batter', 2, 'pack', 7, "
        "'SpiceMarket L1', 2.5)")
    for name in ("JARVIS", "EDITH", "FRIDAY", "DUM-E", "U"):
        conn.execute(
            "INSERT INTO agents (name, role, host, status) "
            "VALUES (?, 'test role', 'test host', 'off')", (name,))
    conn.commit()
    conn.close()


def start_server(handler_or_app, host="127.0.0.1", port=0):
    from werkzeug.serving import make_server
    srv = make_server(host, port, handler_or_app, threaded=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def main():
    # -- 1. migration 4 -> 8 ----------------------------------------
    build_v4_db(DB)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("v4-shaped DB starts at user_version 4", v == 4, f"got {v}")
    before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("calorie_entries", "transactions",
                        "grocery_items", "agents")}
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
             for t in ("calorie_entries", "transactions", "agents")}
    check("existing rows preserved by migration",
          all(before[t] == after[t] for t in after),
          f"{before} -> {after}")
    # grocery_items is replaced by products + batches in 011.
    check("grocery row migrated to product 1 + batch 1, table dropped",
          conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE"
                       " type='table' AND name='grocery_items'"
                       ).fetchone()[0] == 0
          and conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
          == 1
          and conn.execute("SELECT COUNT(*) FROM grocery_batches"
                           ).fetchone()[0] == 1)
    n_days = conn.execute("SELECT COUNT(*) FROM work_days").fetchone()[0]
    check("10 work days seeded", n_days == 10, f"got {n_days}")
    n_slips = conn.execute("SELECT COUNT(*) FROM payslips").fetchone()[0]
    check("0 payslips after migration", n_slips == 0, f"got {n_slips}")
    setting = conn.execute(
        "SELECT value FROM settings WHERE key = 'contract_hours_per_week'"
    ).fetchone()
    check("contract target 37.5 stored as a setting",
          setting is not None and float(setting[0]) == 37.5,
          str(setting))
    days = {row["work_date"]: dict(row) for row in
            conn.execute("SELECT * FROM work_days").fetchall()}
    check("every seeded day is 09:00-17:30, break 60, work 450",
          all(d["start_time"] == "09:00" and d["end_time"] == "17:30"
              and d["break_minutes"] == 60 and d["work_minutes"] == 450
              for d in days.values()))
    d25 = days["2026-11-25"]
    check("25 Nov: transport unknown, no ref, first-day note",
          d25["transport_status"] == "unknown"
          and d25["ticket_ref"] is None
          and d25["purchase_id"] is None
          and d25["notes"] == "First day — no ticket record found",
          str(d25))
    nov_ok = all(days[d]["transport_status"] == "covered"
                 and days[d]["ticket_ref"] == ref
                 and days[d]["purchase_id"] is None
                 for d, ref in NOV_REFS.items())
    check("26-28 Nov: covered with refs, unlinked (no finance rows)",
          nov_ok)
    dec_ok = True
    for travel, ref in TICKETS:
        d = days[travel]
        if d["transport_status"] != "covered" or d["ticket_ref"] != ref:
            dec_ok = False
            break
        tx = conn.execute(
            "SELECT * FROM transactions WHERE id = ?",
            (d["purchase_id"],)).fetchone()
        if tx is None or ref not in (tx["note"] or ""):
            dec_ok = False
            break
    check("Dec days: covered, refs right, purchase links resolve",
          dec_ok)

    # -- 2. migration re-runnable ------------------------------------
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("second migrate.py run exits 0 (no-op)", r.returncode == 0,
          (r.stderr + r.stdout)[-300:])
    n_days2 = conn.execute("SELECT COUNT(*) FROM work_days").fetchone()[0]
    check("second run changes nothing (still 10 work days)",
          n_days2 == 10, f"got {n_days2}")

    # -- 3. hours math (pure functions, no server) --------------------
    nov = app_mod.work_summary(conn, "2026-11")
    check("Nov summary: 4 days", nov["days"] == 4, str(nov["days"]))
    check("Nov summary: 30.0h work", nov["work_hours"] == 30.0,
          str(nov["work_hours"]))
    check("Nov summary: 4.0h break", nov["break_hours"] == 4.0,
          str(nov["break_hours"]))
    check("Nov summary: 34.0h on site", nov["onsite_hours"] == 34.0,
          str(nov["onsite_hours"]))
    check("Nov summary: one week (W48)", len(nov["weeks"]) == 1
          and nov["weeks"][0]["week_key"] == "2026-W48",
          str(nov["weeks"]))
    w48 = nov["weeks"][0]
    check("Nov week: 30.0h vs 37.5 contract = -7.5 short",
          w48["work_hours"] == 30.0 and w48["target_hours"] == 37.5
          and w48["difference"] == -7.5, str(w48))
    dec = app_mod.work_summary(conn, "2026-12")
    check("Dec summary: 6 days, 45.0h work, 6.0h break, 51.0h on site",
          dec["days"] == 6 and dec["work_hours"] == 45.0
          and dec["break_hours"] == 6.0 and dec["onsite_hours"] == 51.0,
          str(dec))
    weeks = {w["week_key"]: w for w in dec["weeks"]}
    check("1-5 Dec week (W49): 37.5h work, exactly the contract",
          weeks.get("2026-W49", {}).get("work_hours") == 37.5
          and weeks["2026-W49"]["difference"] == 0.0,
          str(weeks.get("2026-W49")))
    check("7 Dec week (W50): 7.5h work, -30.0 short",
          weeks.get("2026-W50", {}).get("work_hours") == 7.5
          and weeks["2026-W50"]["difference"] == -30.0,
          str(weeks.get("2026-W50")))
    check("needs_ticket: no covered day listed, nothing past listed",
          all(d["transport_status"] != "covered"
              and d["work_date"] >= TODAY.isoformat()
              for d in dec["needs_ticket"])
          and not any(d["work_date"] in [t for t, _ in TICKETS]
                      for d in dec["needs_ticket"]))
    conn.close()

    # -- 4. API + web, live server ------------------------------------
    srv = start_server(app_mod.app)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Api-Key": "test-key"}

    r = requests.get(base + "/api/work-days?month=2026-12", headers=hdr)
    check("GET /api/work-days without key -> 401",
          requests.get(base + "/api/work-days").status_code == 401)
    check("GET /api/work-days?month=2026-12 returns 6 days",
          r.status_code == 200 and len(r.json()) == 6,
          f"{r.status_code} {len(r.json()) if r.status_code == 200 else r.text[:100]}")

    # validation: duplicate / bad times / bad break
    r = requests.post(base + "/api/work-days", headers=hdr, json={
        "work_date": "2026-11-26"})
    check("POST duplicate date -> 400", r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/work-days", headers=hdr, json={
        "work_date": "2027-01-04", "start_time": "17:30",
        "end_time": "09:00"})
    check("POST end<=start -> 400", r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/work-days", headers=hdr, json={
        "work_date": "2027-01-04", "start_time": "09:00",
        "end_time": "10:00", "break_minutes": 60})
    check("POST break>=span -> 400", r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/work-days", headers=hdr, json={
        "work_date": "2027-01-04", "start_time": "09:00",
        "end_time": "09:00"})
    check("POST end==start -> 400", r.status_code == 400, r.text[:120])

    # defaults: future -> not_covered, past -> unknown
    r = requests.post(base + "/api/work-days", headers=hdr, json={
        "work_date": FUTURE.isoformat()})
    ok = (r.status_code == 201 and r.json()["transport_status"] == "not_covered"
          and r.json()["work_minutes"] == 450
          and r.json()["weekday"] == FUTURE.strftime("%A")
          and r.json()["start_time"] == "09:00"
          and r.json()["end_time"] == "17:30"
          and r.json()["break_minutes"] == 60)
    check("POST future date defaults to not_covered, 09:00-17:30/60",
          ok, r.text[:200])
    future_id = r.json().get("id")
    r = requests.post(base + "/api/work-days", headers=hdr, json={
        "work_date": PAST.isoformat()})
    check("POST past date defaults to unknown",
          r.status_code == 201
          and r.json()["transport_status"] == "unknown", r.text[:200])

    # patch: recompute work minutes, reject bad times, 404
    # (09:00-17:30 is a 510-min span, so break 30 -> 480 work minutes)
    r = requests.patch(base + f"/api/work-days/{future_id}", headers=hdr,
                       json={"break_minutes": 30})
    check("PATCH break 60->30 recomputes work_minutes 480",
          r.status_code == 200 and r.json()["work_minutes"] == 480
          and r.json()["work_hours"] == 8.0, r.text[:200])
    r = requests.patch(base + f"/api/work-days/{future_id}", headers=hdr,
                       json={"end_time": "08:00"})
    check("PATCH end<=start -> 400", r.status_code == 400, r.text[:120])
    r = requests.patch(base + "/api/work-days/999999", headers=hdr,
                       json={"break_minutes": 30})
    check("PATCH missing work day -> 404", r.status_code == 404)

    # summary endpoint (note: the future day posted above is 2026-12-30,
    # and it was patched to break 30 -> 8.0h work, so Dec now has 7 days
    # / 53.0h work; W49 itself is unchanged)
    r = requests.get(base + "/api/work-days/summary?month=2026-12",
                     headers=hdr)
    s = r.json()
    w49 = [w for w in s["weeks"] if w["week_key"] == "2026-W49"]
    check("summary endpoint: Dec 7 days, 53.0h work",
          r.status_code == 200 and s["days"] == 7
          and s["work_hours"] == 53.0, r.text[:200])
    check("summary endpoint: W49 37.5h vs 37.5 = 0.0 difference",
          len(w49) == 1 and w49[0]["work_hours"] == 37.5
          and w49[0]["difference"] == 0.0, str(w49))
    needs = [d["work_date"] for d in s["needs_ticket"]]
    check("summary endpoint: needs_ticket holds the future uncovered day",
          FUTURE.isoformat() in needs, str(needs))
    check("summary endpoint: covered Dec days are not in needs_ticket",
          not any(t in needs for t, _ in TICKETS), str(needs))

    # payslips
    r = requests.get(base + "/api/payslips", headers=hdr)
    check("GET /api/payslips starts empty",
          r.status_code == 200 and r.json() == [], r.text[:120])
    r = requests.post(base + "/api/payslips", headers=hdr, json={
        "pay_month": "2026-12", "pay_date": "2026-12-28",
        "gross_pay": 1500.0, "tax": 200.0, "national_insurance": 100.0,
        "pension": 75.0, "net_pay": 1125.0, "hours_paid": 150.0})
    check("POST payslip -> 201", r.status_code == 201, r.text[:200])
    slip_id = r.json().get("id")
    check("payslip fields stored",
          r.json()["gross_pay"] == 1500.0
          and r.json()["net_pay"] == 1125.0
          and r.json()["pay_month"] == "2026-12", r.text[:200])
    r = requests.post(base + "/api/payslips", headers=hdr,
                      json={"pay_month": "2026-12"})
    check("POST duplicate pay_month -> 400", r.status_code == 400,
          r.text[:120])
    r = requests.post(base + "/api/payslips", headers=hdr,
                      json={"gross_pay": 100.0})
    check("POST payslip without pay_month -> 400", r.status_code == 400)
    r = requests.patch(base + f"/api/payslips/{slip_id}", headers=hdr,
                       json={"net_pay": 1200.0})
    check("PATCH payslip updates net_pay",
          r.status_code == 200 and r.json()["net_pay"] == 1200.0,
          r.text[:200])
    r = requests.patch(base + "/api/payslips/999999", headers=hdr,
                       json={"net_pay": 1.0})
    check("PATCH missing payslip -> 404", r.status_code == 404)

    # -- 5. web UI -----------------------------------------------------
    s = requests.Session()
    r = s.get(base + "/dashboard", allow_redirects=False)
    check("dashboard without login redirects to /login",
          r.status_code == 302 and "/login" in r.headers.get("Location", ""))
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("correct password logs in", r.status_code == 302, str(r.status_code))
    r = s.get(base + "/dashboard?tab=work")
    body = r.text
    check("Work tab renders (200)", r.status_code == 200,
          str(r.status_code))
    check("Work tab shows summary cards + month",
          "This week" in body and "2026-11" in body, "")
    check("Work tab shows a seeded booking ref (CX5496LN)",
          "CX5496LN" in body)
    check("Work tab shows the 25 Nov unknown-transport row",
          "2026-11-25" in body and "Unknown" in body)
    check("Work tab needs-ticket panel present",
          "Needs a ticket" in body)
    check("Work tab payslip section shows the added payslip",
          "2026-12" in body and "1,200.00" in body)
    r = s.get(base + "/dashboard?tab=work&month=2026-12")
    body_dec = r.text
    check("Work tab Dec view: week table shows W49 at 37.5h",
          "2026-W49" in body_dec and "37.5h" in body_dec)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    day25 = conn.execute(
        "SELECT id FROM work_days WHERE work_date = '2026-11-25'"
    ).fetchone()
    conn.close()
    r = s.get(base + f"/work-days/{day25['id']}/edit")
    check("work-day edit page renders",
          r.status_code == 200 and "2026-11-25" in r.text,
          str(r.status_code))
    r = s.get(base + f"/payslips/{slip_id}/edit")
    check("payslip edit page renders",
          r.status_code == 200 and "2026-12" in r.text,
          str(r.status_code))
    # web add form: a fresh January day, defaults applied
    r = s.post(base + "/work-days/add",
               data={"work_date": "2027-01-11", "start_time": "09:00",
                     "end_time": "17:30", "break_minutes": "60",
                     "transport_status": "", "ticket_ref": "",
                     "purchase_id": "", "notes": "web form test"})
    check("web add-day form posts and redirects to the dashboard",
          r.status_code == 200 and "2027-01-11" in r.text,
          str(r.status_code))
    r = requests.get(base + "/api/work-days?month=2027-01", headers=hdr)
    check("web-added day exists via API, future default not_covered",
          r.status_code == 200 and len(r.json()) == 1
          and r.json()[0]["transport_status"] == "not_covered",
          r.text[:200])

    srv.shutdown()
    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for n in failed:
            print(" -", n)
        sys.exit(1)
    print("ALL WORK TESTS PASSED")


if __name__ == "__main__":
    main()
