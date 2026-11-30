#!/usr/bin/env python3
"""Dashboard — self-hosted calories + finance + groceries tracker.

One page, seven tabs (Overview / Calories / Finance / Groceries / Work /
Agents / Uploads), SQLite.
- Web UI: single-user login, password from DASHBOARD_PASSWORD, session cookie.
- JSON API for JARVIS: all /api/* routes need X-Api-Key == DASHBOARD_API_KEY,
  except POST /api/uploads, POST /api/agents/tasks and GET /api/hub,
  which use the logged-in session (browser forms / live poller).
- No secrets in code: everything sensitive comes from env vars.

Data model (v6):
- calorie_entries: food eaten, optionally linked to the purchase that
  bought it via purchase_id -> transactions(id) (buy a burger, eat it).
- transactions: money out (purchases, bills...). A transaction can be
  linked from calorie entries (food eaten from it) and grocery items
  (items bought on that shopping trip). account_id (nullable FK to
  accounts) records which account paid; creating a transaction with a
  known account_id deducts its amount from that account's balance.
  The TEXT account column is kept as the human label alongside it.
- accounts: one row per place money lives (Revolut Main, the savings
  pots, Lloyds Bank, PayPal, Aqua Credit Card...): name, type
  (main / savings / credit / linked / wallet), balance, currency.
- budgets: daily budgets against transaction categories: name,
  categories (comma-separated), daily_target, pot_account_id (the
  savings pot the money comes from), rollover_account_id (where
  unspent daily budget rolls over to), period_start / period_end.
  Budget periods are anchored to the salary date, the 28th
  (settings budget_anchor_day); the first period is
  2026-11-30 -> 2026-12-27, later ones run 28th -> 27th.
- transfers: money moved between accounts (pot -> main before paying
  by card): from_account_id, to_account_id, amount, transfer_date,
  note. Creating one updates both balances atomically.
- grocery_items: individual grocery items with expiry_date + status
  (fresh / used / expired), optionally linked to a shopping transaction.
- work_days: one row per day worked — date, start/end, break minutes,
  work minutes (end minus start minus break), transport status
  (covered / not_covered / unknown), ticket_ref, purchase_id (the
  finance row for that ticket). Contract 37.5 h/week lives in settings
  (contract_hours_per_week). 25 Nov 2026 is 'unknown': first day, no
  ticket record exists for it.
- payslips: one row per monthly payslip (pay_month, pay_date, gross,
  tax, NI, pension, other deductions, net, hours paid). Empty until
  the payslip arrives on the 28th of each month.
- agents: the personified-agent roster (JARVIS / EDITH / FRIDAY / DUM-E /
  U). Agents heartbeat their own row (status, current_task, last_seen).
- agent_events: the activity feed — every agent action is one plain line,
  plus FRIDAY's thought triple (reason = why, detail = what happened).
- agent_messages: the crew's conversation — real messages between agents.
- agent_tasks: the Ask FRIDAY inbox — requests from the Agents tab that
  FRIDAY claims and resolves with a reply.
- upload_queue: items waiting to be processed into the DB. FRIDAY claims
  one pending item at a time, analyses its photos with the local vision
  model (llava on Ollama), writes the resulting rows through the API and
  resolves the item (done / needs_review / failed). Photos live on disk
  under <data-dir>/uploads/<queue-id>/ — never in the git repo.

Run:  python app.py   (listens on 0.0.0.0:$PORT, default 8080)
"""
import hmac
import json
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta

from flask import (
    Flask, g, jsonify, redirect, render_template, request,
    send_from_directory, session, url_for,
)
from werkzeug.utils import secure_filename

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DASHBOARD_DB", os.path.join(HERE, "data", "dashboard.db"))
DATA_DIR = os.path.dirname(os.path.abspath(DB_PATH))
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
API_KEY = os.environ.get("DASHBOARD_API_KEY", "")
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
PORT = int(os.environ.get("PORT", "8080"))

app = Flask(__name__)
app.secret_key = os.environ.get("DASHBOARD_SECRET_KEY") or os.urandom(32).hex()
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32 MB per upload batch
if not os.environ.get("DASHBOARD_SECRET_KEY"):
    print("WARNING: DASHBOARD_SECRET_KEY not set — sessions reset on restart.",
          file=sys.stderr)
if not API_KEY:
    print("WARNING: DASHBOARD_API_KEY not set — API will reject every request.",
          file=sys.stderr)
if not PASSWORD:
    print("WARNING: DASHBOARD_PASSWORD not set — web login will reject everyone.",
          file=sys.stderr)

# ---------------------------------------------------------------- DB helpers

def connect_db(path):
    """Open a SQLite connection with WAL mode + foreign keys enabled."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def get_db():
    if "db" not in g:
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
        g.db = connect_db(DB_PATH)
    return g.db


@app.teardown_appcontext
def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    schema = os.path.join(HERE, "schema.sql")
    conn = connect_db(DB_PATH)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
        with open(schema, encoding="utf-8") as f:
            conn.executescript(f.read())
        # seed defaults if missing (bills + settings; entries come from seed.py)
        for name, payee, due_day, amount, notes in (
            ("Rent", "YPP Lettings", 1, None, "Monthly rent"),
            ("Council Tax", None, 17, None, "Monthly council tax"),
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
        try:
            for work_date, weekday, status, ref, notes in WORK_SEED:
                conn.execute(
                    "INSERT OR IGNORE INTO work_days "
                    "(work_date, weekday, start_time, end_time, break_minutes, "
                    " work_minutes, transport_status, ticket_ref, notes) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (work_date, weekday, "09:00", "17:30", 60, 450,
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
        try:
            for name, type_, balance, notes in ACCOUNT_SEED:
                conn.execute(
                    "INSERT OR IGNORE INTO accounts (name, type, balance, notes) "
                    "VALUES (?,?,?,?)", (name, type_, balance, notes))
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
                    "(name, categories, daily_target, pot_account_id, "
                    " rollover_account_id, period_start, period_end, notes) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (name, categories, daily, pot_id, roll_id, start, end,
                     notes))
            for key, value in BUDGET_SETTINGS:
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, value))
        except sqlite3.Error:
            pass  # pre-v6 DB: tables appear with the migration instead
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- small utils

CAL_FIELDS = [
    ("entry_date", "Date", "date"),
    ("time_eaten", "Time eaten", "time"),
    ("weekday", "Weekday", "text"),
    ("meal", "Meal / occasion", "text"),
    ("brand", "Brand", "text"),
    ("outlet", "Outlet / place", "text"),
    ("address", "Address", "text"),
    ("item", "Item", "text"),
    ("category", "Category", "text"),
    ("size_portion", "Size / portion", "text"),
    ("qty", "Qty", "number"),
    ("ingredients", "Ingredients (full list)", "textarea"),
    ("milk_base", "Milk / base choice", "text"),
    ("addons", "Add-ons / extras", "text"),
    ("other_customisations", "Other customisations", "text"),
    ("energy_kj", "Energy (kJ)", "number"),
    ("kcal", "Total kcal", "number"),
    ("protein_g", "Protein (g)", "number"),
    ("carbs_g", "Carbs (g)", "number"),
    ("sugars_g", "Sugars (g)", "number"),
    ("fat_g", "Fat (g)", "number"),
    ("saturated_fat_g", "Saturated fat (g)", "number"),
    ("fibre_g", "Fibre (g)", "number"),
    ("sodium_mg", "Sodium (mg)", "number"),
    ("salt_g", "Salt (g)", "number"),
    ("allergens", "Allergens", "text"),
    ("data_confidence", "Data confidence / source type", "text"),
    ("nutrition_basis", "Nutrition basis / source detail", "textarea"),
    ("price_listed", "Price listed (£)", "number"),
    ("discount", "Discount (£)", "number"),
    ("amount_paid", "Amount paid (£)", "number"),
    ("how_paid", "How paid / discount", "text"),
    ("points_shown", "Points shown", "number"),
    ("points_earned", "Points earned", "number"),
    ("entry_source", "Entry source", "text"),
    ("nutrition_source", "Nutrition source", "text"),
    ("notes", "Notes", "textarea"),
    ("purchase_id", "Linked purchase", "purchase"),
]
CAL_NUMERIC = {"qty", "energy_kj", "kcal", "protein_g", "carbs_g", "sugars_g",
               "fat_g", "saturated_fat_g", "fibre_g", "sodium_mg", "salt_g",
               "price_listed", "discount", "amount_paid", "points_shown",
               "points_earned"}
CAL_REQUIRED = ("entry_date", "item", "kcal")

GROCERY_STATUSES = ("fresh", "used", "expired")
GROCERY_STORAGE = ("fridge", "freezer", "cupboard", "pantry", "other")

# Work tracking (see docs — v5). Wenura's Boots job: 09:00-17:30 with a
# 1-hour break every work day = 7.5 h of actual work; contract
# 37.5 h/week. transport_status is one of covered / not_covered /
# unknown. 25 Nov 2026 is 'unknown': first day, no ticket record
# exists for it — never invented as covered. November rows have ticket
# refs but no finance rows, so they stay unlinked; December rows link
# to their transactions by booking ref.
WORK_STATUSES = ("covered", "not_covered", "unknown")
CONTRACT_HOURS_DEFAULT = 37.5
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

# Personified agents (see docs/agents-design.md). The roster is seeded by
# schema.sql / migrations/002_agents_queue.sql; these constants are the
# allowed values + the icon each agent gets on the Agents tab.
AGENT_STATUSES = ("online", "working", "standby", "warning", "off")
AGENT_LEVELS = ("info", "warn", "alert")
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
AGENT_ICONS = {"JARVIS": "bot", "EDITH": "phone", "FRIDAY": "server",
               "DUM-E": "wrench", "U": "inbox"}
# What each agent is wired to — shown as connector chips on the Agents hub.
AGENT_CONNECTORS = {
    "JARVIS": ["Chat", "Calendar", "Gmail"],
    "EDITH": ["Phone"],
    "FRIDAY": ["Docker", "SSH", "Ollama", "Dashboard API"],
    "DUM-E": ["Upload queue"],
    "U": [],
}
# Fixed node positions for the Agents hub graph (viewBox 0 0 760 260).
# JARVIS sits in the middle as orchestrator; the others orbit her.
HUB_NODE_POSITIONS = {
    "JARVIS": (380, 128),
    "FRIDAY": (118, 54),
    "EDITH": (642, 54),
    "DUM-E": (118, 210),
    "U": (642, 210),
}
# Edges between agents on the hub graph — a message between two agents
# lights up the edge between them.
HUB_EDGES = [
    ("JARVIS", "FRIDAY"), ("JARVIS", "EDITH"), ("JARVIS", "DUM-E"),
    ("JARVIS", "U"), ("FRIDAY", "DUM-E"), ("FRIDAY", "U"),
]
# Ask FRIDAY inbox + crew conversation (see docs/agents-design.md — phase 3).
TASK_STATUSES = ("pending", "working", "done", "declined")
# reply = FRIDAY answering a task; answer = answering a question.
MESSAGE_KINDS = ("handoff", "note", "question", "answer", "reply")

TX_CATEGORIES = ["Transport", "Groceries", "Eating out", "Takeaway",
                 "Work food", "Bills", "Shopping", "Other"]

# Budgets + balances (v6). Wenura's money system: he transfers from the
# relevant savings pot to his main account BEFORE paying by card, so
# every transaction records which account paid for it. Budget periods
# are anchored to the salary date (the 28th); the first period starts
# 2026-11-30 (the day he started budgeting) and runs to 2026-12-27.
# Seeded balances are as of 2026-11-30, after that day's spending —
# he consolidated everything into the one Savings pot that evening
# (2195.71 = 120.72 old pots + 2074.42 Lloyds + 0.28 main + 0.29
# joint), so every other account seeds at 0.00 except PayPal 1.54.
# Existing transactions are never deducted again, and the planned
# top-ups (£67.50 Savings -> Personal Budget, £135.00 Savings ->
# Combined Budget) are NOT pre-applied — he records them himself via
# the Transfers form once this is live.
ACCOUNT_TYPES = ("main", "savings", "credit", "linked", "wallet")
ACCOUNT_TYPE_LABELS = {
    "main": "Main accounts",
    "savings": "Savings pots",
    "credit": "Credit cards",
    "linked": "Linked bank accounts",
    "wallet": "Wallets",
}
ACCOUNT_SEED = [
    ("Revolut Main", "main", 0.00,
     "Main account — money is moved here from a pot before paying by card"),
    ("Revolut Credit Budget", "savings", 0.00,
     "Money set aside to pay back the credit card"),
    ("Revolut Personal Budget", "savings", 0.00,
     "Own food at work, £2.50/day"),
    ("Revolut Savings", "savings", 2195.71,
     "Council tax, rent and leftover shopping money — everything "
     "consolidated here 30 Nov 2026"),
    ("Revolut Combined Budget", "savings", 0.00,
     "Groceries, restaurants and online food orders, £5/day"),
    ("Revolut Combined Extra", "savings", 0.00,
     "Rollover of unspent Combined daily budget — guilt-free extra spending"),
    ("Revolut Joint", "main", 0.00,
     "Shared joint account — emptied into Revolut Savings 30 Nov 2026"),
    ("Lloyds Bank", "linked", 0.00,
     "Linked bank account — emptied into Revolut Savings 30 Nov 2026"),
    ("PayPal", "wallet", 1.54, "PayPal balance"),
    ("Aqua Credit Card", "credit", 0.00,
     "Credit card — balance cleared 30 Nov 2026"),
]
BUDGET_SEED = [
    ("Personal Budget", "Work food", 2.50, "Revolut Personal Budget", None,
     "2026-11-30", "2026-12-27", "Own food at work"),
    ("Combined Budget", "Groceries,Eating out,Takeaway", 5.00,
     "Revolut Combined Budget", "Revolut Combined Extra",
     "2026-11-30", "2026-12-27",
     "Groceries, restaurants and online food orders"),
]
BUDGET_SETTINGS = [
    ("budget_anchor_day", "28"),
    ("budget_period_start", "2026-11-30"),
    ("budget_period_end", "2026-12-27"),
]

# Upload queue (see docs/agents-design.md — phase 2). kind is what the
# uploader says the photos are; "auto" lets FRIDAY decide from the images.
UPLOAD_KINDS = ("food", "groceries", "receipt", "other", "auto")
UPLOAD_STATUSES = ("pending", "processing", "done", "needs_review", "failed")
ALLOWED_UPLOAD_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MAX_UPLOAD_FILES = 10


def num(value):
    """Parse a form/JSON value to float, or None when blank/invalid."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    value = str(value).strip()
    if value == "":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def as_int(value):
    """Parse a form/JSON value to int (for FK ids), or None when blank/invalid."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    value = str(value).strip()
    if value == "":
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def fmt_num(value):
    if value is None:
        return "—"
    if float(value) == int(float(value)):
        return str(int(float(value)))
    return f"{float(value):g}"


def fmt_money(value):
    if value is None:
        return "—"
    return f"£{float(value):,.2f}"


def valid_date(value):
    """Return the value if it is a YYYY-MM-DD date, else None."""
    if not value:
        return None
    value = str(value).strip()
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return value
    except ValueError:
        return None


def entry_from_input(data, get):
    """Build a calorie-entry dict from form data or a JSON dict."""
    entry = {}
    for key, _label, _kind in CAL_FIELDS:
        raw = get(data, key)
        if key == "purchase_id":
            entry[key] = as_int(raw)
        elif key in CAL_NUMERIC:
            entry[key] = num(raw)
        elif isinstance(raw, str):
            entry[key] = raw.strip() or None
        else:
            entry[key] = raw
    if entry.get("entry_date") and not entry.get("weekday"):
        try:
            entry["weekday"] = datetime.strptime(
                entry["entry_date"], "%Y-%m-%d").strftime("%A")
        except ValueError:
            pass
    if entry.get("kcal") is None:
        entry["kcal"] = 0
    return entry


def grocery_from_input(data, get):
    """Build a grocery-item dict from form data or a JSON dict."""
    status = str(get(data, "status") or "fresh").strip().lower()
    if status not in GROCERY_STATUSES:
        status = "fresh"
    storage = str(get(data, "storage") or "").strip().lower() or None
    if storage and storage not in GROCERY_STORAGE:
        storage = "other"
    return {
        "name": str(get(data, "name") or "").strip() or None,
        "quantity": num(get(data, "quantity")),
        "unit": str(get(data, "unit") or "").strip() or None,
        "purchase_id": as_int(get(data, "purchase_id")),
        "store": str(get(data, "store") or "").strip() or None,
        "price": num(get(data, "price")),
        "expiry_date": valid_date(get(data, "expiry_date")),
        "storage": storage,
        "status": status,
        "notes": str(get(data, "notes") or "").strip() or None,
    }


def purchase_exists(db, purchase_id):
    if purchase_id is None:
        return True
    return db.execute("SELECT 1 FROM transactions WHERE id = ?",
                      (purchase_id,)).fetchone() is not None


def get_setting(db, key, default=""):
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def day_summaries(db):
    rows = db.execute(
        "SELECT entry_date, COUNT(*) AS entries, "
        "COALESCE(SUM(kcal),0) AS kcal, "
        "COALESCE(SUM(protein_g),0) AS protein, "
        "COALESCE(SUM(carbs_g),0) AS carbs, "
        "COALESCE(SUM(fat_g),0) AS fat, "
        "COALESCE(SUM(sugars_g),0) AS sugars, "
        "COALESCE(SUM(sodium_mg),0) AS sodium, "
        "COALESCE(SUM(price_listed),0) AS listed, "
        "COALESCE(SUM(amount_paid),0) AS paid "
        "FROM calorie_entries GROUP BY entry_date ORDER BY entry_date DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def month_spend(db, year_month=None):
    if year_month is None:
        year_month = datetime.now().strftime("%Y-%m")
    row = db.execute(
        "SELECT COALESCE(SUM(amount),0) AS total, COUNT(*) AS n FROM transactions "
        "WHERE substr(tx_date,1,7) = ?", (year_month,)).fetchone()
    return {"month": year_month, "total": row["total"], "count": row["n"]}


# ---------------------------------------------------------------- budgets + balances (v6)

def account_exists(db, account_id):
    if account_id is None:
        return True
    return db.execute("SELECT 1 FROM accounts WHERE id = ?",
                      (account_id,)).fetchone() is not None


def budget_anchor_day(db):
    """Salary date the budget periods anchor to; 28 when missing/blank."""
    value = as_int(get_setting(db, "budget_anchor_day"))
    return value if value and 1 <= value <= 28 else 28


def _add_months(year, month, delta):
    """(year, month) shifted by delta months."""
    idx = (year * 12 + (month - 1)) + delta
    return idx // 12, idx % 12 + 1


def anchor_period(today, anchor_day=28):
    """The budget period containing today, anchored to the salary date:
    it runs from the anchor day of one month to the day before it next
    month (28th -> 27th)."""
    if today.day >= anchor_day:
        start = date(today.year, today.month, anchor_day)
        y, m = _add_months(today.year, today.month, 1)
        end = date(y, m, anchor_day) - timedelta(days=1)
    else:
        end = date(today.year, today.month, anchor_day) - timedelta(days=1)
        y, m = _add_months(today.year, today.month, -1)
        start = date(y, m, anchor_day)
    return start, end


def budget_period_for(row, today, anchor_day=28):
    """The effective period for one budget row on a given day: the
    row's stored period while today is inside it (the first period is
    a stub starting 2026-11-30, not the 28th), otherwise the
    anchor-day period containing today."""
    try:
        start = datetime.strptime(row["period_start"], "%Y-%m-%d").date()
        end = datetime.strptime(row["period_end"], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        start = end = None
    if start and end and start <= today <= end:
        return start, end
    return anchor_period(today, anchor_day)


def budget_summary(db, today=None):
    """Daily-budget state for the current period, per budget.

    Returns {"today", "anchor_day", "period_start", "period_end",
    "budgets": [...]} where each budget carries daily_target,
    spent_today / spent_period (by transaction category),
    remaining_today, days_left (full days after today until the period
    ends), and rollover_due — for completed days in the period
    (period start .. yesterday), the sum of max(0, daily_target -
    spent that day); None when the budget has no rollover account.
    On a DB without the v6 tables returns an empty summary instead
    of raising.
    """
    today = today or datetime.now().date()
    anchor = budget_anchor_day(db)
    empty = {"today": today.strftime("%Y-%m-%d"), "anchor_day": anchor,
             "period_start": None, "period_end": None, "budgets": []}
    try:
        rows = db.execute("SELECT * FROM budgets ORDER BY id").fetchall()
        accounts = {r["id"]: dict(r) for r in db.execute(
            "SELECT * FROM accounts").fetchall()}
    except sqlite3.Error:
        return empty
    out = []
    for row in rows:
        start, end = budget_period_for(row, today, anchor)
        categories = [c.strip() for c in
                      (row["categories"] or "").split(",") if c.strip()]
        daily = row["daily_target"]
        spent_today = spent_period = 0.0
        per_day = {}
        if categories:
            marks = ",".join("?" for _ in categories)
            spent_today = db.execute(
                "SELECT COALESCE(SUM(amount),0) AS s FROM transactions "
                f"WHERE tx_date = ? AND category IN ({marks})",
                [today.strftime("%Y-%m-%d")] + categories).fetchone()["s"]
            spent_period = db.execute(
                "SELECT COALESCE(SUM(amount),0) AS s FROM transactions "
                f"WHERE tx_date BETWEEN ? AND ? AND category IN ({marks})",
                [start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")]
                + categories).fetchone()["s"]
            for r in db.execute(
                    "SELECT tx_date, COALESCE(SUM(amount),0) AS s "
                    "FROM transactions "
                    f"WHERE tx_date >= ? AND tx_date < ? "
                    f"AND category IN ({marks}) GROUP BY tx_date",
                    [start.strftime("%Y-%m-%d"),
                     today.strftime("%Y-%m-%d")] + categories).fetchall():
                per_day[r["tx_date"]] = r["s"]
        rollover_due = None
        if row["rollover_account_id"] is not None and daily is not None:
            rollover_due = 0.0
            day = start
            while day < today:
                rollover_due += max(
                    0.0, daily - per_day.get(day.strftime("%Y-%m-%d"), 0.0))
                day += timedelta(days=1)
            rollover_due = round(rollover_due, 2)
        pot = accounts.get(row["pot_account_id"] or -1)
        roll = accounts.get(row["rollover_account_id"] or -1)
        out.append({
            "id": row["id"], "name": row["name"],
            "categories": categories,
            "daily_target": daily,
            "pot_account": pot["name"] if pot else None,
            "pot_balance": pot["balance"] if pot else None,
            "rollover_account": roll["name"] if roll else None,
            "rollover_balance": roll["balance"] if roll else None,
            "period_start": start.strftime("%Y-%m-%d"),
            "period_end": end.strftime("%Y-%m-%d"),
            "spent_today": round(spent_today, 2),
            "spent_period": round(spent_period, 2),
            "remaining_today": (round(daily - spent_today, 2)
                                if daily is not None else None),
            "days_left": (end - today).days,
            "rollover_due": rollover_due,
            "notes": row["notes"],
        })
    if out:
        empty["period_start"] = out[0]["period_start"]
        empty["period_end"] = out[0]["period_end"]
    else:
        start, end = anchor_period(today, anchor)
        empty["period_start"] = start.strftime("%Y-%m-%d")
        empty["period_end"] = end.strftime("%Y-%m-%d")
    empty["budgets"] = out
    return empty


def deduct_from_account(db, account_id, amount):
    """Deduct a transaction amount from an account's balance (spending
    reduces it; a negative amount adds). No-op for a NULL account_id."""
    if account_id is None:
        return
    db.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?",
               (amount, account_id))


def add_transaction(db, merchant, amount, tx_date, category, account,
                    account_id, note, default_account="Revolut Metal",
                    payment_method=None, payment_path=None,
                    reward_rate=None):
    """Insert a transaction, deducting from the named account when one
    is given (and filling the text account label from the account's
    name when none was supplied; default_account is the label when no
    account is named at all). Returns the new row.
    payment_method is the card tapped (e.g. "Zilch"), payment_path the
    full route (e.g. "Zilch → PayPal+ → Revolut Savings"), and
    reward_rate the cashback % that applied (e.g. 0.5 or 2.0) — all
    optional, all recorded only so a later effective-price-after-rewards
    calculation is possible. The funding account (account_id) is
    separate and unchanged.
    Raises ValueError on bad input."""
    if not merchant or amount is None:
        raise ValueError("merchant and amount are required")
    if reward_rate is not None and reward_rate < 0:
        raise ValueError("reward rate cannot be negative")
    if account_id is not None:
        account_row = db.execute("SELECT * FROM accounts WHERE id = ?",
                                 (account_id,)).fetchone()
        if account_row is None:
            raise ValueError("account not found")
        if not account:
            account = account_row["name"]
    if not account:
        account = default_account
    cur = db.execute(
        "INSERT INTO transactions (tx_date, merchant, amount, category, "
        "account, account_id, payment_method, payment_path, reward_rate, "
        "note) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (tx_date, merchant, amount, category, account, account_id,
         payment_method, payment_path, reward_rate, note))
    deduct_from_account(db, account_id, amount)
    db.commit()
    return db.execute("SELECT * FROM transactions WHERE id = ?",
                      (cur.lastrowid,)).fetchone()


def create_transfer(db, from_id, to_id, amount, transfer_date, note):
    """Validate + apply a transfer atomically: the INSERT and both
    balance updates commit together. Raises ValueError with a plain
    message on any bad input. Returns the new transfer row."""
    if from_id is None or to_id is None:
        raise ValueError("both accounts are required")
    if from_id == to_id:
        raise ValueError("from and to accounts must be different")
    if amount is None or amount <= 0:
        raise ValueError("amount must be greater than zero")
    if not valid_date(transfer_date):
        raise ValueError("transfer_date must be a YYYY-MM-DD date")
    from_row = db.execute("SELECT * FROM accounts WHERE id = ?",
                          (from_id,)).fetchone()
    to_row = db.execute("SELECT * FROM accounts WHERE id = ?",
                        (to_id,)).fetchone()
    if from_row is None or to_row is None:
        raise ValueError("account not found")
    if from_row["balance"] < amount:
        raise ValueError(
            f"insufficient balance in {from_row['name']} "
            f"(£{from_row['balance']:.2f} available)")
    cur = db.execute(
        "INSERT INTO transfers (from_account_id, to_account_id, amount, "
        "transfer_date, note) VALUES (?,?,?,?,?)",
        (from_id, to_id, amount, transfer_date, note))
    db.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?",
               (amount, from_id))
    db.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?",
               (amount, to_id))
    db.commit()
    return db.execute("SELECT * FROM transfers WHERE id = ?",
                      (cur.lastrowid,)).fetchone()


def transfer_dict(row, accounts):
    """A transfer row with the from/to account names attached."""
    d = dict(row)
    d["from_account"] = accounts.get(d["from_account_id"], {}).get("name")
    d["to_account"] = accounts.get(d["to_account_id"], {}).get("name")
    return d


# ---------------------------------------------------------------- work tracking

def parse_hhmm(value):
    """Parse an HH:MM time to minutes since midnight, or None."""
    if not value:
        return None
    value = str(value).strip()
    try:
        t = datetime.strptime(value, "%H:%M")
    except ValueError:
        return None
    return t.hour * 60 + t.minute


def work_minutes_for(start_time, end_time, break_minutes):
    """Work minutes = end minus start minus break. None when the times
    are invalid, the end is not after the start, or the break eats the
    whole shift (break must be < the on-site span)."""
    start = parse_hhmm(start_time)
    end = parse_hhmm(end_time)
    if start is None or end is None or end <= start:
        return None
    if break_minutes is None or break_minutes < 0:
        return None
    span = end - start
    if break_minutes >= span:
        return None
    return span - break_minutes


def contract_hours(db):
    """Weekly contract hours from settings; 37.5 when missing/blank."""
    value = num(get_setting(db, "contract_hours_per_week"))
    return value if value else CONTRACT_HOURS_DEFAULT


def work_day_from_input(data, get, today=None):
    """Build a work-day dict from form data or a JSON dict.

    Raises ValueError with a plain message when the date is missing or
    the times don't make a real shift — the caller turns it into a 400.
    Defaults: 09:00-17:30, 60 min break. transport_status defaults to
    'not_covered' for today/future dates (a day still to work needs a
    ticket bought) and 'unknown' for past dates (we don't know).
    """
    today = today or datetime.now().date()
    work_date = valid_date(get(data, "work_date") or get(data, "date"))
    if not work_date:
        raise ValueError("work_date is required (YYYY-MM-DD)")
    start = str(get(data, "start_time") or "09:00").strip() or "09:00"
    end = str(get(data, "end_time") or "17:30").strip() or "17:30"
    brk = num(get(data, "break_minutes"))
    break_minutes = int(brk) if brk is not None else 60
    minutes = work_minutes_for(start, end, break_minutes)
    if minutes is None:
        raise ValueError(
            "end time must be after start time and the break shorter than the shift")
    status = str(get(data, "transport_status") or "").strip().lower()
    if status and status not in WORK_STATUSES:
        raise ValueError(
            f"invalid transport_status (one of: {', '.join(WORK_STATUSES)})")
    if not status:
        status = ("not_covered" if work_date >= today.strftime("%Y-%m-%d")
                  else "unknown")
    weekday = datetime.strptime(work_date, "%Y-%m-%d").strftime("%A")
    return {
        "work_date": work_date,
        "weekday": weekday,
        "start_time": start,
        "end_time": end,
        "break_minutes": break_minutes,
        "work_minutes": minutes,
        "transport_status": status,
        "ticket_ref": str(get(data, "ticket_ref") or "").strip() or None,
        "purchase_id": as_int(get(data, "purchase_id")),
        "notes": str(get(data, "notes") or "").strip() or None,
    }


def work_day_dict(row):
    """A work-day row as a dict, with hours attached for the UI/API."""
    d = dict(row)
    d["onsite_minutes"] = (
        (parse_hhmm(d.get("end_time")) or 0)
        - (parse_hhmm(d.get("start_time")) or 0))
    d["work_hours"] = round((d.get("work_minutes") or 0) / 60, 2)
    d["break_hours"] = round((d.get("break_minutes") or 0) / 60, 2)
    d["onsite_hours"] = round(d["onsite_minutes"] / 60, 2)
    return d


def work_summary(db, month=None, today=None):
    """Hours for one month: day/week/month totals vs the contract.

    Returns days worked, on-site / break / work-only hours for the
    month, a per-ISO-week breakdown (each with the 37.5 h target and
    the short/over difference), and needs_ticket — work days dated
    today or later whose transport is not covered. On a DB without
    the v5 tables returns an empty summary instead of raising.
    """
    if month is None:
        month = datetime.now().strftime("%Y-%m")
    today = today or datetime.now().date()
    target = contract_hours(db)
    empty = {"month": month, "contract_hours": target, "days": 0,
             "onsite_minutes": 0, "break_minutes": 0, "work_minutes": 0,
             "onsite_hours": 0.0, "break_hours": 0.0, "work_hours": 0.0,
             "weeks": [], "needs_ticket": []}
    try:
        rows = [work_day_dict(r) for r in db.execute(
            "SELECT * FROM work_days WHERE substr(work_date,1,7) = ? "
            "ORDER BY work_date", (month,)).fetchall()]
        upcoming = [work_day_dict(r) for r in db.execute(
            "SELECT * FROM work_days WHERE work_date >= ? "
            "AND transport_status != 'covered' ORDER BY work_date",
            (today.strftime("%Y-%m-%d"),)).fetchall()]
    except sqlite3.Error:
        return empty
    weeks = {}
    for d in rows:
        dt = datetime.strptime(d["work_date"], "%Y-%m-%d").date()
        iso = dt.isocalendar()
        key = f"{iso[0]}-W{iso[1]:02d}"
        monday = dt.fromisocalendar(iso[0], iso[1], 1).strftime("%Y-%m-%d")
        w = weeks.setdefault(key, {"week_key": key, "week_start": monday,
                                   "days": 0, "onsite_minutes": 0,
                                   "break_minutes": 0, "work_minutes": 0})
        w["days"] += 1
        w["onsite_minutes"] += d["onsite_minutes"]
        w["break_minutes"] += d["break_minutes"]
        w["work_minutes"] += d["work_minutes"]
    week_list = []
    for key in sorted(weeks):
        w = weeks[key]
        work_h = round(w["work_minutes"] / 60, 2)
        week_list.append({
            "week_key": key, "week_start": w["week_start"], "days": w["days"],
            "onsite_hours": round(w["onsite_minutes"] / 60, 2),
            "break_hours": round(w["break_minutes"] / 60, 2),
            "work_hours": work_h,
            "target_hours": target,
            "difference": round(work_h - target, 2),
        })
    onsite = sum(d["onsite_minutes"] for d in rows)
    brk = sum(d["break_minutes"] for d in rows)
    work = sum(d["work_minutes"] for d in rows)
    return {
        "month": month, "contract_hours": target, "days": len(rows),
        "onsite_minutes": onsite, "break_minutes": brk, "work_minutes": work,
        "onsite_hours": round(onsite / 60, 2),
        "break_hours": round(brk / 60, 2),
        "work_hours": round(work / 60, 2),
        "weeks": week_list,
        "needs_ticket": upcoming,
    }


def payslip_from_input(data, get):
    """Build a payslip dict from form data or a JSON dict."""
    pay_month = str(get(data, "pay_month") or "").strip()
    if pay_month:
        try:
            datetime.strptime(pay_month, "%Y-%m")
        except ValueError:
            pay_month = ""
    return {
        "pay_month": pay_month or None,
        "pay_date": valid_date(get(data, "pay_date")),
        "gross_pay": num(get(data, "gross_pay")),
        "tax": num(get(data, "tax")),
        "national_insurance": num(get(data, "national_insurance")),
        "pension": num(get(data, "pension")),
        "other_deductions": num(get(data, "other_deductions")),
        "net_pay": num(get(data, "net_pay")),
        "hours_paid": num(get(data, "hours_paid")),
        "notes": str(get(data, "notes") or "").strip() or None,
    }


def expiring_groups(db, today=None):
    """Fresh grocery items with an expiry date, grouped by urgency.

    Returns {"expired": [...], "today": [...], "tomorrow": [...],
             "this_week": [...]} where each item dict carries days_left
    (negative = already expired). this_week = expiring in 2-7 days.
    Items marked used/expired, or with no expiry date, are excluded.
    """
    today = today or datetime.now().date()
    rows = db.execute(
        "SELECT * FROM grocery_items WHERE status = 'fresh' "
        "AND expiry_date IS NOT NULL ORDER BY expiry_date").fetchall()
    groups = {"expired": [], "today": [], "tomorrow": [], "this_week": []}
    for r in rows:
        d = dict(r)
        try:
            exp = datetime.strptime(d["expiry_date"], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            continue
        days_left = (exp - today).days
        d["days_left"] = days_left
        if days_left < 0:
            groups["expired"].append(d)
        elif days_left == 0:
            groups["today"].append(d)
        elif days_left == 1:
            groups["tomorrow"].append(d)
        elif days_left <= 7:
            groups["this_week"].append(d)
    return groups


def grocery_with_days(row, today=None):
    """Attach days_left to a grocery row dict (None when no expiry date)."""
    d = dict(row)
    today = today or datetime.now().date()
    exp = d.get("expiry_date")
    if exp:
        try:
            d["days_left"] = (
                datetime.strptime(exp, "%Y-%m-%d").date() - today).days
        except ValueError:
            d["days_left"] = None
    else:
        d["days_left"] = None
    return d


def queue_item_dict(row):
    """A queue row as a dict, with files parsed and file URLs attached.

    Tolerates a DB that hasn't had migration 003 applied yet (no
    description / files / result_summary columns) — those keys just
    come back as None / [] instead of breaking the page.
    """
    d = dict(row)
    try:
        files = json.loads(d.get("files") or "[]")
        if not isinstance(files, list):
            files = []
    except (ValueError, TypeError):
        files = []
    d["files"] = [str(f) for f in files]
    d["file_urls"] = ["/" + f.lstrip("/") for f in d["files"]]
    d.setdefault("description", None)
    d.setdefault("result_summary", None)
    return d


def valid_upload_kind(value):
    """Return the kind if it is a known upload kind, else None."""
    kind = str(value or "auto").strip().lower()
    return kind if kind in UPLOAD_KINDS else None


# ---------------------------------------------------------------- auth

def login_required(view):
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def api_auth():
    """Return a (status, payload) error, or None when the API key is valid."""
    if not API_KEY:
        return 401, {"error": "api key not configured"}
    supplied = request.headers.get("X-Api-Key", "")
    if not hmac.compare_digest(supplied, API_KEY):
        return 401, {"error": "unauthorised: missing or invalid X-Api-Key header"}
    return None


def api_error(status, payload):
    return jsonify(payload), status


# ---------------------------------------------------------------- web UI

@app.route("/")
def index():
    if session.get("logged_in"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        supplied = request.form.get("password", "")
        if PASSWORD and hmac.compare_digest(supplied, PASSWORD):
            session.permanent = True
            session["logged_in"] = True
            return redirect(request.args.get("next") or url_for("dashboard"))
        error = "Wrong password."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()
    days = day_summaries(db)
    latest = days[0] if days else None
    entries = db.execute(
        "SELECT * FROM calorie_entries ORDER BY entry_date DESC, time_eaten DESC, id DESC"
    ).fetchall()
    grouped = {}
    for e in entries:
        grouped.setdefault(e["entry_date"], []).append(e)
    txs = db.execute(
        "SELECT * FROM transactions ORDER BY tx_date DESC, id DESC LIMIT 100"
    ).fetchall()
    tx_by_id = {t["id"]: dict(t) for t in txs}
    # dicts (not Rows) so the template can safely read account_id even
    # on a pre-v6 DB where the column does not exist yet.
    tx_list = []
    for t in txs:
        d = dict(t)
        d.setdefault("account_id", None)
        d.setdefault("payment_method", None)
        d.setdefault("payment_path", None)
        d.setdefault("reward_rate", None)
        tx_list.append(d)
    # cards used before, for the Add-record datalist — a pre-v7 DB has
    # no payment_method column, so degrade to an empty list.
    try:
        payment_methods = [r[0] for r in db.execute(
            "SELECT DISTINCT payment_method FROM transactions "
            "WHERE payment_method IS NOT NULL AND payment_method != '' "
            "ORDER BY payment_method").fetchall()]
    except sqlite3.Error:
        payment_methods = []
    # food eaten from each purchase (for the Finance tab link-back)
    linked = {}
    for e in db.execute(
            "SELECT id, item, kcal, entry_date, purchase_id "
            "FROM calorie_entries WHERE purchase_id IS NOT NULL "
            "ORDER BY entry_date DESC").fetchall():
        linked.setdefault(e["purchase_id"], []).append(dict(e))
    # grocery items bought on each shopping trip
    groceries_by_purchase = {}
    for gr in db.execute(
            "SELECT id, name, purchase_id FROM grocery_items "
            "WHERE purchase_id IS NOT NULL").fetchall():
        groceries_by_purchase.setdefault(gr["purchase_id"], []).append(dict(gr))
    groceries = [grocery_with_days(r) for r in db.execute(
        "SELECT * FROM grocery_items ORDER BY "
        "CASE WHEN status = 'fresh' THEN 0 ELSE 1 END, "
        "expiry_date IS NULL, expiry_date ASC, created_at DESC").fetchall()]
    expiring = expiring_groups(db)
    spend = month_spend(db)
    target = num(get_setting(db, "daily_calorie_target"))
    budget = num(get_setting(db, "monthly_budget"))
    try:
        cat_budgets = json.loads(get_setting(db, "category_budgets") or "{}")
    except json.JSONDecodeError:
        cat_budgets = {}
    cat_spend = db.execute(
        "SELECT COALESCE(category,'Other') AS category, COALESCE(SUM(amount),0) AS spent "
        "FROM transactions WHERE substr(tx_date,1,7) = ? GROUP BY category "
        "ORDER BY spent DESC",
        (spend["month"],)).fetchall()
    bills = db.execute("SELECT * FROM bills ORDER BY due_day").fetchall()
    # Agents roster + activity feed + crew conversation + task inbox +
    # gauges. A DB that hasn't had migration 002/004 applied yet has no
    # agent tables — degrade to empty lists / zero stats instead of
    # breaking the whole page (the API endpoints still need the tables).
    hub = _hub_data(db)
    agents = hub["agents"]
    agent_events = hub["agent_events"]
    agent_messages = hub["agent_messages"]
    agent_tasks = hub["agent_tasks"]
    agent_stats = hub["agent_stats"]
    agent_positions = hub["agent_positions"]
    agent_edges = hub["agent_edges"]
    # Upload queue (newest first, latest 50). Same degrade rule: a DB
    # without the table (pre-migration-002) shows an empty queue.
    try:
        queue_items = [queue_item_dict(r) for r in db.execute(
            "SELECT * FROM upload_queue ORDER BY created_at DESC, id DESC "
            "LIMIT 50").fetchall()]
    except sqlite3.Error:
        queue_items = []
    # Work tracking (v5). A DB without the tables (pre-migration-005)
    # shows an empty Work tab instead of breaking the page.
    today_str = datetime.now().strftime("%Y-%m-%d")
    work_month = request.args.get("month") or today_str[:7]
    try:
        datetime.strptime(work_month, "%Y-%m")
    except ValueError:
        work_month = today_str[:7]
    try:
        work_days = [work_day_dict(r) for r in db.execute(
            "SELECT * FROM work_days ORDER BY work_date DESC").fetchall()]
        payslips = [dict(r) for r in db.execute(
            "SELECT * FROM payslips ORDER BY pay_month DESC").fetchall()]
    except sqlite3.Error:
        work_days, payslips = [], []
    work_sum = work_summary(db, work_month)
    contract = contract_hours(db)
    today_date = datetime.now().date()
    this_week = {"days": 0, "work_hours": 0.0, "target_hours": contract,
                 "difference": round(0.0 - contract, 2)}
    for d in work_days:
        dt = datetime.strptime(d["work_date"], "%Y-%m-%d").date()
        if dt.isocalendar()[:2] == today_date.isocalendar()[:2]:
            this_week["days"] += 1
            this_week["work_hours"] = round(
                this_week["work_hours"] + d["work_hours"], 2)
    this_week["difference"] = round(this_week["work_hours"] - contract, 2)
    upcoming_days = [d for d in work_days if d["work_date"] >= today_str]
    upcoming_covered = [d for d in upcoming_days
                        if d["transport_status"] == "covered"]
    # Budgets + balances (v6). A DB without the tables (pre-migration-006)
    # shows empty balances/budgets instead of breaking the page.
    try:
        accounts = [dict(r) for r in db.execute(
            "SELECT * FROM accounts ORDER BY "
            "CASE type WHEN 'main' THEN 0 WHEN 'savings' THEN 1 "
            "WHEN 'credit' THEN 2 WHEN 'linked' THEN 3 ELSE 4 END, "
            "name").fetchall()]
    except sqlite3.Error:
        accounts = []
    account_by_id = {a["id"]: a for a in accounts}
    accounts_total = round(sum(a["balance"] or 0 for a in accounts), 2)
    budgets_sum = budget_summary(db)
    # period label, e.g. "30 Nov – 27 Dec 2026 (salary 28th)"
    try:
        _ps = datetime.strptime(budgets_sum["period_start"], "%Y-%m-%d")
        _pe = datetime.strptime(budgets_sum["period_end"], "%Y-%m-%d")
        period_label = (f"{_ps.strftime('%d %b')} – "
                        f"{_pe.strftime('%d %b %Y')} "
                        f"(salary {budgets_sum['anchor_day']}th)")
    except (TypeError, ValueError):
        period_label = ""
    try:
        transfers = [transfer_dict(r, account_by_id) for r in db.execute(
            "SELECT * FROM transfers ORDER BY transfer_date DESC, id DESC "
            "LIMIT 20").fetchall()]
    except sqlite3.Error:
        transfers = []
    return render_template(
        "dashboard.html",
        tab=request.args.get("tab", "overview"),
        days=days, latest=latest, grouped=grouped,
        entries=[dict(e) for e in entries],
        transactions=tx_list, tx_by_id=tx_by_id, linked=linked,
        payment_methods=payment_methods,
        groceries_by_purchase=groceries_by_purchase,
        groceries=groceries, expiring=expiring,
        work_days=work_days, payslips=payslips, work_summary=work_sum,
        work_month=work_month, contract_hours=contract,
        this_week=this_week, upcoming_days=upcoming_days,
        upcoming_covered=upcoming_covered, work_statuses=WORK_STATUSES,
        agents=agents, agent_events=agent_events, agent_icons=AGENT_ICONS,
        agent_connectors=AGENT_CONNECTORS,
        agent_messages=agent_messages, agent_tasks=agent_tasks,
        agent_stats=agent_stats,
        agent_positions=agent_positions, agent_edges=agent_edges,
        queue_items=queue_items, upload_kinds=UPLOAD_KINDS,
        queue_statuses=UPLOAD_STATUSES,
        today=datetime.now().strftime("%Y-%m-%d"),
        spend=spend, target=target, budget=budget,
        cat_budgets=cat_budgets, cat_spend=cat_spend, bills=bills,
        cal_fields=CAL_FIELDS, tx_categories=TX_CATEGORIES,
        grocery_statuses=GROCERY_STATUSES,
        grocery_storage=GROCERY_STORAGE,
        accounts=accounts, account_by_id=account_by_id,
        accounts_total=accounts_total, budgets_sum=budgets_sum,
        period_label=period_label, transfers=transfers,
        account_types=ACCOUNT_TYPES,
        account_type_labels=ACCOUNT_TYPE_LABELS,
        fmt_num=fmt_num, fmt_money=fmt_money,
    )


@app.route("/calories/add", methods=["POST"])
@login_required
def calories_add():
    db = get_db()
    entry = entry_from_input(request.form, lambda d, k: d.get(k))
    missing = [f for f in CAL_REQUIRED if not entry.get(f)]
    if missing:
        return f"Missing required fields: {', '.join(missing)}", 400
    if not purchase_exists(db, entry.get("purchase_id")):
        return "Linked purchase not found.", 400
    cols = [k for k, _l, _t in CAL_FIELDS]
    db.execute(
        f"INSERT INTO calorie_entries ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [entry[c] for c in cols],
    )
    db.commit()
    return redirect(url_for("dashboard", tab="calories"))


@app.route("/calories/<int:entry_id>/edit", methods=["GET", "POST"])
@login_required
def calories_edit(entry_id):
    db = get_db()
    row = db.execute("SELECT * FROM calorie_entries WHERE id = ?",
                     (entry_id,)).fetchone()
    if row is None:
        return "Entry not found", 404
    txs = db.execute(
        "SELECT * FROM transactions ORDER BY tx_date DESC, id DESC LIMIT 100"
    ).fetchall()
    if request.method == "POST":
        entry = entry_from_input(request.form, lambda d, k: d.get(k))
        missing = [f for f in CAL_REQUIRED if not entry.get(f)]
        if missing:
            return f"Missing required fields: {', '.join(missing)}", 400
        if not purchase_exists(db, entry.get("purchase_id")):
            return "Linked purchase not found.", 400
        cols = [k for k, _l, _t in CAL_FIELDS]
        db.execute(
            f"UPDATE calorie_entries SET {', '.join(c + ' = ?' for c in cols)} "
            f"WHERE id = ?",
            [entry[c] for c in cols] + [entry_id],
        )
        db.commit()
        return redirect(url_for("dashboard", tab="calories"))
    return render_template("edit_entry.html", entry=dict(row),
                           cal_fields=CAL_FIELDS, fmt_num=fmt_num,
                           fmt_money=fmt_money,
                           purchase_options=txs)


@app.route("/calories/<int:entry_id>/delete", methods=["POST"])
@login_required
def calories_delete(entry_id):
    db = get_db()
    db.execute("DELETE FROM calorie_entries WHERE id = ?", (entry_id,))
    db.commit()
    return redirect(url_for("dashboard", tab="calories"))


@app.route("/transactions/add", methods=["POST"])
@login_required
def transactions_add():
    db = get_db()
    merchant = (request.form.get("merchant") or "").strip()
    amount = num(request.form.get("amount"))
    tx_date = (request.form.get("tx_date") or "").strip() or datetime.now().strftime("%Y-%m-%d")
    try:
        add_transaction(db, merchant, amount, tx_date,
                        (request.form.get("category") or "Other").strip(),
                        (request.form.get("account") or "").strip() or None,
                        as_int(request.form.get("account_id")),
                        (request.form.get("note") or "").strip() or None,
                        default_account="Other",
                        payment_method=(request.form.get("payment_method")
                                        or "").strip() or None,
                        payment_path=(request.form.get("payment_path")
                                      or "").strip() or None,
                        reward_rate=num(request.form.get("reward_rate")))
    except ValueError as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/transactions/<int:tx_id>/delete", methods=["POST"])
@login_required
def transactions_delete(tx_id):
    db = get_db()
    try:
        row = db.execute("SELECT * FROM transactions WHERE id = ?",
                         (tx_id,)).fetchone()
        if row is not None and row["account_id"] is not None:
            # give the money back to the account that paid
            db.execute("UPDATE accounts SET balance = balance + ? "
                       "WHERE id = ?",
                       (row["amount"], row["account_id"]))
    except sqlite3.Error:
        pass  # pre-v6 DB: no account_id column — plain delete below
    db.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
    db.commit()
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/transfers/add", methods=["POST"])
@login_required
def transfers_add():
    db = get_db()
    try:
        create_transfer(db,
                        as_int(request.form.get("from_account_id")),
                        as_int(request.form.get("to_account_id")),
                        num(request.form.get("amount")),
                        (request.form.get("transfer_date") or "").strip()
                        or datetime.now().strftime("%Y-%m-%d"),
                        (request.form.get("note") or "").strip() or None)
    except ValueError as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/groceries/add", methods=["POST"])
@login_required
def groceries_add():
    db = get_db()
    item = grocery_from_input(request.form, lambda d, k: d.get(k))
    if not item.get("name"):
        return "Item name is required.", 400
    if not purchase_exists(db, item.get("purchase_id")):
        return "Linked purchase not found.", 400
    cols = ["name", "quantity", "unit", "purchase_id", "store", "price",
            "expiry_date", "storage", "status", "notes"]
    db.execute(
        f"INSERT INTO grocery_items ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [item[c] for c in cols],
    )
    db.commit()
    return redirect(url_for("dashboard", tab="groceries"))


@app.route("/groceries/<int:item_id>/status", methods=["POST"])
@login_required
def groceries_set_status(item_id):
    db = get_db()
    status = (request.form.get("status") or "").strip().lower()
    if status not in GROCERY_STATUSES:
        return "Invalid status.", 400
    cur = db.execute("UPDATE grocery_items SET status = ? WHERE id = ?",
                     (status, item_id))
    if cur.rowcount == 0:
        return "Item not found", 404
    db.commit()
    return redirect(url_for("dashboard", tab="groceries"))


@app.route("/groceries/<int:item_id>/delete", methods=["POST"])
@login_required
def groceries_delete(item_id):
    db = get_db()
    db.execute("DELETE FROM grocery_items WHERE id = ?", (item_id,))
    db.commit()
    return redirect(url_for("dashboard", tab="groceries"))


@app.route("/work-days/add", methods=["POST"])
@login_required
def work_days_add():
    db = get_db()
    try:
        day = work_day_from_input(request.form, lambda d, k: d.get(k))
    except ValueError as e:
        return str(e), 400
    if not purchase_exists(db, day.get("purchase_id")):
        return "Linked purchase not found.", 400
    cols = ["work_date", "weekday", "start_time", "end_time",
            "break_minutes", "work_minutes", "transport_status",
            "ticket_ref", "purchase_id", "notes"]
    try:
        db.execute(
            f"INSERT INTO work_days ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [day[c] for c in cols],
        )
    except sqlite3.IntegrityError:
        return "A work day already exists for that date.", 400
    db.commit()
    return redirect(url_for("dashboard", tab="work"))


@app.route("/work-days/<int:day_id>", methods=["POST"])
@login_required
def work_days_save(day_id):
    """Edit one work day (the row's own inline form posts every field;
    the date itself is fixed — it is the day's identity)."""
    db = get_db()
    row = db.execute("SELECT * FROM work_days WHERE id = ?",
                     (day_id,)).fetchone()
    if row is None:
        return "Work day not found", 404
    merged = dict(row)
    for key in ("start_time", "end_time", "break_minutes",
                "transport_status", "ticket_ref", "purchase_id", "notes"):
        if key in request.form:
            merged[key] = request.form.get(key)
    try:
        day = work_day_from_input(merged, lambda d, k: d.get(k))
    except ValueError as e:
        return str(e), 400
    if not purchase_exists(db, day.get("purchase_id")):
        return "Linked purchase not found.", 400
    db.execute(
        "UPDATE work_days SET start_time = ?, end_time = ?, "
        "break_minutes = ?, work_minutes = ?, transport_status = ?, "
        "ticket_ref = ?, purchase_id = ?, notes = ? WHERE id = ?",
        (day["start_time"], day["end_time"], day["break_minutes"],
         day["work_minutes"], day["transport_status"], day["ticket_ref"],
         day["purchase_id"], day["notes"], day_id),
    )
    db.commit()
    return redirect(url_for("dashboard", tab="work"))


@app.route("/work-days/<int:day_id>/edit")
@login_required
def work_days_edit(day_id):
    db = get_db()
    row = db.execute("SELECT * FROM work_days WHERE id = ?",
                     (day_id,)).fetchone()
    if row is None:
        return "Work day not found", 404
    txs = db.execute(
        "SELECT * FROM transactions ORDER BY tx_date DESC, id DESC LIMIT 100"
    ).fetchall()
    return render_template("edit_workday.html", day=work_day_dict(row),
                           transactions=txs, work_statuses=WORK_STATUSES,
                           fmt_money=fmt_money)


@app.route("/work-days/<int:day_id>/delete", methods=["POST"])
@login_required
def work_days_delete(day_id):
    db = get_db()
    db.execute("DELETE FROM work_days WHERE id = ?", (day_id,))
    db.commit()
    return redirect(url_for("dashboard", tab="work"))


@app.route("/payslips/add", methods=["POST"])
@login_required
def payslips_add():
    db = get_db()
    slip = payslip_from_input(request.form, lambda d, k: d.get(k))
    if not slip.get("pay_month"):
        return "Pay month is required (YYYY-MM).", 400
    cols = ["pay_month", "pay_date", "gross_pay", "tax",
            "national_insurance", "pension", "other_deductions",
            "net_pay", "hours_paid", "notes"]
    try:
        db.execute(
            f"INSERT INTO payslips ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [slip[c] for c in cols],
        )
    except sqlite3.IntegrityError:
        return "A payslip already exists for that month.", 400
    db.commit()
    return redirect(url_for("dashboard", tab="work"))


@app.route("/payslips/<int:slip_id>", methods=["POST"])
@login_required
def payslips_save(slip_id):
    db = get_db()
    row = db.execute("SELECT * FROM payslips WHERE id = ?",
                     (slip_id,)).fetchone()
    if row is None:
        return "Payslip not found", 404
    merged = dict(row)
    for key in ("pay_month", "pay_date", "gross_pay", "tax",
                "national_insurance", "pension", "other_deductions",
                "net_pay", "hours_paid", "notes"):
        if key in request.form:
            merged[key] = request.form.get(key)
    slip = payslip_from_input(merged, lambda d, k: d.get(k))
    if not slip.get("pay_month"):
        return "Pay month is required (YYYY-MM).", 400
    dup = db.execute(
        "SELECT 1 FROM payslips WHERE pay_month = ? AND id != ?",
        (slip["pay_month"], slip_id)).fetchone()
    if dup:
        return "A payslip already exists for that month.", 400
    db.execute(
        "UPDATE payslips SET pay_month = ?, pay_date = ?, gross_pay = ?, "
        "tax = ?, national_insurance = ?, pension = ?, "
        "other_deductions = ?, net_pay = ?, hours_paid = ?, notes = ? "
        "WHERE id = ?",
        (slip["pay_month"], slip["pay_date"], slip["gross_pay"],
         slip["tax"], slip["national_insurance"], slip["pension"],
         slip["other_deductions"], slip["net_pay"], slip["hours_paid"],
         slip["notes"], slip_id),
    )
    db.commit()
    return redirect(url_for("dashboard", tab="work"))


@app.route("/payslips/<int:slip_id>/edit")
@login_required
def payslips_edit(slip_id):
    db = get_db()
    row = db.execute("SELECT * FROM payslips WHERE id = ?",
                     (slip_id,)).fetchone()
    if row is None:
        return "Payslip not found", 404
    return render_template("edit_payslip.html", slip=dict(row),
                           fmt_money=fmt_money)


@app.route("/payslips/<int:slip_id>/delete", methods=["POST"])
@login_required
def payslips_delete(slip_id):
    db = get_db()
    db.execute("DELETE FROM payslips WHERE id = ?", (slip_id,))
    db.commit()
    return redirect(url_for("dashboard", tab="work"))


@app.route("/settings", methods=["POST"])
@login_required
def settings_save():
    db = get_db()
    target = (request.form.get("daily_calorie_target") or "").strip()
    budget = (request.form.get("monthly_budget") or "").strip()
    cat_budgets = {}
    for cat in TX_CATEGORIES:
        v = num(request.form.get(f"budget_{cat}"))
        if v is not None:
            cat_budgets[cat] = v
    db.execute("INSERT INTO settings (key, value) VALUES ('daily_calorie_target', ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (target,))
    db.execute("INSERT INTO settings (key, value) VALUES ('monthly_budget', ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (budget,))
    db.execute("INSERT INTO settings (key, value) VALUES ('category_budgets', ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
               (json.dumps(cat_budgets),))
    # Extra settings from the settings pop-up (only written when given,
    # so an empty field never wipes the stored value).
    contract = (request.form.get("contract_hours_per_week") or "").strip()
    if contract:
        db.execute("INSERT INTO settings (key, value) VALUES ('contract_hours_per_week', ?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                   (contract,))
    anchor = (request.form.get("budget_anchor_day") or "").strip()
    if anchor:
        db.execute("INSERT INTO settings (key, value) VALUES ('budget_anchor_day', ?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                   (anchor,))
    db.commit()
    tab = (request.form.get("tab") or request.args.get("tab") or "finance")
    return redirect(url_for("dashboard", tab=tab))


@app.route("/budgets/<int:budget_id>", methods=["POST"])
@login_required
def budgets_save(budget_id):
    """Edit a daily budget's target + notes (edit panel on the Finance
    tab). Only the daily target and notes change here — the pot, the
    categories and the period are managed by the budget itself."""
    db = get_db()
    row = db.execute("SELECT * FROM budgets WHERE id = ?",
                     (budget_id,)).fetchone()
    if row is None:
        return "Budget not found", 404
    merged = dict(row)
    for key in ("daily_target", "notes"):
        if key in request.form:
            merged[key] = request.form.get(key)
    budget = budget_from_input(merged, lambda d, k: d.get(k))
    if not budget.get("name"):
        return "Budget name is required.", 400
    db.execute("UPDATE budgets SET daily_target = ?, notes = ? WHERE id = ?",
               (budget["daily_target"], budget["notes"], budget_id))
    db.commit()
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/bills/<int:bill_id>", methods=["POST"])
@login_required
def bills_save(bill_id):
    db = get_db()
    amount = num(request.form.get("amount"))
    db.execute("UPDATE bills SET amount = ? WHERE id = ?", (amount, bill_id))
    db.commit()
    return redirect(url_for("dashboard", tab=request.args.get("tab", "finance")))


@app.route("/uploads/<int:queue_id>/<path:filename>")
@login_required
def serve_upload(queue_id, filename):
    """Serve one uploaded photo (thumbnails on the Uploads tab).

    Only files inside this queue item's own directory are served —
    send_from_directory refuses anything outside it, so a crafted
    filename cannot escape to the rest of the data dir.
    """
    return send_from_directory(os.path.join(UPLOAD_DIR, str(queue_id)),
                               filename)


# ---------------------------------------------------------------- JSON API

@app.route("/api/calories", methods=["GET"])
def api_calories_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    q = "SELECT * FROM calorie_entries"
    params = []
    if request.args.get("date"):
        q += " WHERE entry_date = ?"
        params.append(request.args["date"])
    q += " ORDER BY entry_date DESC, time_eaten DESC, id DESC"
    return jsonify([dict(r) for r in db.execute(q, params).fetchall()])


@app.route("/api/calories", methods=["POST"])
def api_calories_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    entry = entry_from_input(data, lambda d, k: d.get(k))
    missing = [f for f in CAL_REQUIRED if not entry.get(f)]
    if missing:
        return api_error(400, {"error": f"missing required fields: {', '.join(missing)}"})
    db = get_db()
    if not purchase_exists(db, entry.get("purchase_id")):
        return api_error(400, {"error": "linked purchase not found"})
    cols = [k for k, _l, _t in CAL_FIELDS]
    cur = db.execute(
        f"INSERT INTO calorie_entries ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [entry[c] for c in cols],
    )
    db.commit()
    row = db.execute("SELECT * FROM calorie_entries WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/transactions", methods=["GET"])
def api_transactions_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    q = "SELECT * FROM transactions"
    params = []
    if request.args.get("month"):
        q += " WHERE substr(tx_date,1,7) = ?"
        params.append(request.args["month"])
    q += " ORDER BY tx_date DESC, id DESC"
    return jsonify([dict(r) for r in db.execute(q, params).fetchall()])


@app.route("/api/transactions", methods=["POST"])
def api_transactions_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        row = add_transaction(
            db,
            str(data.get("merchant") or "").strip(),
            num(data.get("amount")),
            str(data.get("date") or data.get("tx_date") or "").strip()
            or datetime.now().strftime("%Y-%m-%d"),
            str(data.get("category") or "Other").strip(),
            str(data.get("account") or "").strip() or None,
            as_int(data.get("account_id")),
            str(data.get("note") or "").strip() or None,
            payment_method=str(data.get("payment_method") or "").strip()
            or None,
            payment_path=str(data.get("payment_path") or "").strip()
            or None,
            reward_rate=num(data.get("reward_rate")))
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(dict(row)), 201


# ---------------------------------------------------------------- accounts / budgets / transfers API (v6)

def budget_from_input(data, get):
    """Build a budget dict from form data or a JSON dict. categories
    accepts a comma-separated string or a list of strings."""
    categories = get(data, "categories")
    if isinstance(categories, list):
        categories = ",".join(str(c).strip() for c in categories
                              if str(c).strip())
    elif categories is not None:
        categories = ",".join(c.strip() for c in str(categories).split(",")
                              if c.strip())
    return {
        "name": str(get(data, "name") or "").strip() or None,
        "categories": categories or None,
        "daily_target": num(get(data, "daily_target")),
        "pot_account_id": as_int(get(data, "pot_account_id")),
        "rollover_account_id": as_int(get(data, "rollover_account_id")),
        "period_start": valid_date(get(data, "period_start")),
        "period_end": valid_date(get(data, "period_end")),
        "notes": str(get(data, "notes") or "").strip() or None,
    }


@app.route("/api/accounts", methods=["GET"])
def api_accounts_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        rows = db.execute("SELECT * FROM accounts ORDER BY id").fetchall()
    except sqlite3.Error:
        return jsonify([])
    return jsonify([dict(r) for r in rows])


@app.route("/api/accounts", methods=["POST"])
def api_accounts_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return api_error(400, {"error": "name is required"})
    type_ = str(data.get("type") or "main").strip().lower()
    if type_ not in ACCOUNT_TYPES:
        return api_error(400, {"error": "invalid type"})
    balance = num(data.get("balance"))
    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO accounts (name, type, balance, currency, notes) "
            "VALUES (?,?,?,?,?)",
            (name, type_, balance if balance is not None else 0,
             str(data.get("currency") or "GBP").strip() or "GBP",
             str(data.get("notes") or "").strip() or None))
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "an account with that name already exists"})
    db.commit()
    row = db.execute("SELECT * FROM accounts WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/accounts/<int:account_id>", methods=["PATCH"])
def api_accounts_update(account_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM accounts WHERE id = ?",
                     (account_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": "account not found"})
    updates = {}
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            return api_error(400, {"error": "name is required"})
        updates["name"] = name
    if "type" in data:
        type_ = str(data.get("type") or "").strip().lower()
        if type_ not in ACCOUNT_TYPES:
            return api_error(400, {"error": "invalid type"})
        updates["type"] = type_
    if "balance" in data:
        balance = num(data.get("balance"))
        if balance is None:
            return api_error(400, {"error": "balance must be a number"})
        updates["balance"] = balance
    if "currency" in data:
        updates["currency"] = str(data.get("currency") or "GBP").strip() or "GBP"
    if "notes" in data:
        updates["notes"] = str(data.get("notes") or "").strip() or None
    if not updates:
        return api_error(400, {"error": "nothing to update"})
    try:
        db.execute(
            f"UPDATE accounts SET {', '.join(k + ' = ?' for k in updates)} "
            f"WHERE id = ?",
            list(updates.values()) + [account_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "an account with that name already exists"})
    db.commit()
    row = db.execute("SELECT * FROM accounts WHERE id = ?",
                     (account_id,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/accounts/<int:account_id>", methods=["DELETE"])
def api_accounts_delete(account_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM accounts WHERE id = ?",
                     (account_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": "account not found"})
    refs = db.execute(
        "SELECT COUNT(*) c FROM transactions WHERE account_id = ?",
        (account_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM transfers WHERE from_account_id = ? "
        "OR to_account_id = ?", (account_id, account_id)).fetchone()["c"]
    if refs:
        return api_error(400, {"error": "account is referenced by "
                          "transactions or transfers"})
    db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    db.commit()
    return jsonify({"deleted": account_id})


@app.route("/api/budgets", methods=["GET"])
def api_budgets_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        rows = db.execute("SELECT * FROM budgets ORDER BY id").fetchall()
    except sqlite3.Error:
        return jsonify([])
    return jsonify([dict(r) for r in rows])


@app.route("/api/budgets", methods=["POST"])
def api_budgets_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    budget = budget_from_input(data, lambda d, k: d.get(k))
    if not budget.get("name"):
        return api_error(400, {"error": "name is required"})
    db = get_db()
    if not account_exists(db, budget.get("pot_account_id")):
        return api_error(400, {"error": "pot account not found"})
    if not account_exists(db, budget.get("rollover_account_id")):
        return api_error(400, {"error": "rollover account not found"})
    if (budget.get("period_start") and budget.get("period_end")
            and budget["period_end"] < budget["period_start"]):
        return api_error(400, {"error": "period_end is before period_start"})
    cols = ["name", "categories", "daily_target", "pot_account_id",
            "rollover_account_id", "period_start", "period_end", "notes"]
    try:
        cur = db.execute(
            f"INSERT INTO budgets ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [budget[c] for c in cols])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a budget with that name already exists"})
    db.commit()
    row = db.execute("SELECT * FROM budgets WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/budgets/<int:budget_id>", methods=["PATCH"])
def api_budgets_update(budget_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM budgets WHERE id = ?",
                     (budget_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": "budget not found"})
    merged = dict(row)
    for key in ("name", "categories", "daily_target", "pot_account_id",
                "rollover_account_id", "period_start", "period_end", "notes"):
        if key in data:
            merged[key] = data.get(key)
    budget = budget_from_input(merged, lambda d, k: d.get(k))
    if not budget.get("name"):
        return api_error(400, {"error": "name is required"})
    if not account_exists(db, budget.get("pot_account_id")):
        return api_error(400, {"error": "pot account not found"})
    if not account_exists(db, budget.get("rollover_account_id")):
        return api_error(400, {"error": "rollover account not found"})
    if (budget.get("period_start") and budget.get("period_end")
            and budget["period_end"] < budget["period_start"]):
        return api_error(400, {"error": "period_end is before period_start"})
    cols = ["name", "categories", "daily_target", "pot_account_id",
            "rollover_account_id", "period_start", "period_end", "notes"]
    try:
        db.execute(
            f"UPDATE budgets SET {', '.join(c + ' = ?' for c in cols)} "
            f"WHERE id = ?",
            [budget[c] for c in cols] + [budget_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a budget with that name already exists"})
    db.commit()
    row = db.execute("SELECT * FROM budgets WHERE id = ?",
                     (budget_id,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/budgets/summary", methods=["GET"])
def api_budgets_summary():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    today = None
    if request.args.get("today"):
        today = valid_date(request.args.get("today"))
        if today:
            today = datetime.strptime(today, "%Y-%m-%d").date()
    return jsonify(budget_summary(db, today))


@app.route("/api/transfers", methods=["GET"])
def api_transfers_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        accounts = {r["id"]: dict(r) for r in db.execute(
            "SELECT * FROM accounts").fetchall()}
        rows = db.execute(
            "SELECT * FROM transfers ORDER BY transfer_date DESC, id DESC"
            ).fetchall()
    except sqlite3.Error:
        return jsonify([])
    return jsonify([transfer_dict(r, accounts) for r in rows])


@app.route("/api/transfers", methods=["POST"])
def api_transfers_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        row = create_transfer(
            db,
            as_int(data.get("from_account_id")),
            as_int(data.get("to_account_id")),
            num(data.get("amount")),
            str(data.get("transfer_date") or "").strip()
            or datetime.now().strftime("%Y-%m-%d"),
            str(data.get("note") or "").strip() or None)
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    accounts = {r["id"]: dict(r) for r in db.execute(
        "SELECT * FROM accounts").fetchall()}
    return jsonify(transfer_dict(row, accounts)), 201


@app.route("/api/groceries", methods=["GET"])
def api_groceries_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    q = "SELECT * FROM grocery_items"
    params = []
    status = (request.args.get("status") or "").strip().lower()
    if status:
        if status not in GROCERY_STATUSES:
            return api_error(400, {"error": "invalid status"})
        q += " WHERE status = ?"
        params.append(status)
    q += (" ORDER BY CASE WHEN status = 'fresh' THEN 0 ELSE 1 END, "
          "expiry_date IS NULL, expiry_date ASC, created_at DESC")
    today = datetime.now().date()
    return jsonify([grocery_with_days(r, today)
                    for r in db.execute(q, params).fetchall()])


@app.route("/api/groceries", methods=["POST"])
def api_groceries_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    item = grocery_from_input(data, lambda d, k: d.get(k))
    if not item.get("name"):
        return api_error(400, {"error": "name is required"})
    db = get_db()
    if not purchase_exists(db, item.get("purchase_id")):
        return api_error(400, {"error": "linked purchase not found"})
    cols = ["name", "quantity", "unit", "purchase_id", "store", "price",
            "expiry_date", "storage", "status", "notes"]
    cur = db.execute(
        f"INSERT INTO grocery_items ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [item[c] for c in cols],
    )
    db.commit()
    row = db.execute("SELECT * FROM grocery_items WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(grocery_with_days(row)), 201


@app.route("/api/groceries/expiring", methods=["GET"])
def api_groceries_expiring():
    """Fresh items grouped by expiry urgency — for the Overview panel and
    the scheduled daily reminder. Groups: expired, today, tomorrow,
    this_week (in 2-7 days). Each item carries days_left."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    groups = expiring_groups(db)
    return jsonify({
        "today": datetime.now().strftime("%Y-%m-%d"),
        "groups": groups,
        "counts": {k: len(v) for k, v in groups.items()},
    })


@app.route("/api/groceries/<int:item_id>", methods=["PATCH"])
def api_groceries_update(item_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM grocery_items WHERE id = ?",
                     (item_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": "item not found"})
    updates = {}
    if "status" in data:
        status = str(data.get("status") or "").strip().lower()
        if status not in GROCERY_STATUSES:
            return api_error(400, {"error": "invalid status"})
        updates["status"] = status
    for key in ("name", "unit", "store", "storage", "notes"):
        if key in data:
            v = str(data.get(key) or "").strip() or None
            if key == "storage" and v and v.lower() not in GROCERY_STORAGE:
                v = "other"
            updates[key] = v.lower() if key == "storage" and v else v
    for key in ("quantity", "price"):
        if key in data:
            updates[key] = num(data.get(key))
    if "purchase_id" in data:
        pid = as_int(data.get("purchase_id"))
        if not purchase_exists(db, pid):
            return api_error(400, {"error": "linked purchase not found"})
        updates["purchase_id"] = pid
    if "expiry_date" in data:
        updates["expiry_date"] = valid_date(data.get("expiry_date"))
    if not updates:
        return api_error(400, {"error": "nothing to update"})
    db.execute(
        f"UPDATE grocery_items SET {', '.join(k + ' = ?' for k in updates)} "
        f"WHERE id = ?",
        list(updates.values()) + [item_id],
    )
    db.commit()
    row = db.execute("SELECT * FROM grocery_items WHERE id = ?",
                     (item_id,)).fetchone()
    return jsonify(grocery_with_days(row))


@app.route("/api/groceries/<int:item_id>/status", methods=["POST"])
def api_groceries_set_status(item_id):
    """Shortcut: POST {"status": "used"} to mark an item used/expired/fresh."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    status = str(data.get("status") or "").strip().lower()
    if status not in GROCERY_STATUSES:
        return api_error(400, {"error": "invalid status"})
    db = get_db()
    cur = db.execute("UPDATE grocery_items SET status = ? WHERE id = ?",
                     (status, item_id))
    if cur.rowcount == 0:
        return api_error(404, {"error": "item not found"})
    db.commit()
    row = db.execute("SELECT * FROM grocery_items WHERE id = ?",
                     (item_id,)).fetchone()
    return jsonify(grocery_with_days(row))


@app.route("/api/groceries/<int:item_id>", methods=["DELETE"])
def api_groceries_delete(item_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    cur = db.execute("DELETE FROM grocery_items WHERE id = ?", (item_id,))
    if cur.rowcount == 0:
        return api_error(404, {"error": "item not found"})
    db.commit()
    return jsonify({"deleted": item_id})


# ---------------------------------------------------------------- work API

@app.route("/api/work-days", methods=["GET"])
def api_work_days_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    q = "SELECT * FROM work_days"
    params = []
    if request.args.get("month"):
        q += " WHERE substr(work_date,1,7) = ?"
        params.append(request.args["month"])
    q += " ORDER BY work_date DESC, id DESC"
    return jsonify([work_day_dict(r)
                    for r in db.execute(q, params).fetchall()])


@app.route("/api/work-days", methods=["POST"])
def api_work_days_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    try:
        day = work_day_from_input(data, lambda d, k: d.get(k))
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    db = get_db()
    if not purchase_exists(db, day.get("purchase_id")):
        return api_error(400, {"error": "linked purchase not found"})
    cols = ["work_date", "weekday", "start_time", "end_time",
            "break_minutes", "work_minutes", "transport_status",
            "ticket_ref", "purchase_id", "notes"]
    try:
        cur = db.execute(
            f"INSERT INTO work_days ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [day[c] for c in cols],
        )
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a work day already exists for that date"})
    db.commit()
    row = db.execute("SELECT * FROM work_days WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(work_day_dict(row)), 201


@app.route("/api/work-days/<int:day_id>", methods=["PATCH"])
def api_work_days_update(day_id):
    """Edit one work day. The date itself is fixed (it is the day's
    identity) — a work_date in the payload is ignored."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM work_days WHERE id = ?",
                     (day_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": "work day not found"})
    merged = dict(row)
    for key in ("start_time", "end_time", "break_minutes",
                "transport_status", "ticket_ref", "purchase_id", "notes"):
        if key in data:
            merged[key] = data.get(key)
    try:
        day = work_day_from_input(merged, lambda d, k: d.get(k))
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    if not purchase_exists(db, day.get("purchase_id")):
        return api_error(400, {"error": "linked purchase not found"})
    db.execute(
        "UPDATE work_days SET start_time = ?, end_time = ?, "
        "break_minutes = ?, work_minutes = ?, transport_status = ?, "
        "ticket_ref = ?, purchase_id = ?, notes = ? WHERE id = ?",
        (day["start_time"], day["end_time"], day["break_minutes"],
         day["work_minutes"], day["transport_status"], day["ticket_ref"],
         day["purchase_id"], day["notes"], day_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM work_days WHERE id = ?",
                     (day_id,)).fetchone()
    return jsonify(work_day_dict(row))


@app.route("/api/work-days/summary", methods=["GET"])
def api_work_days_summary():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    month = request.args.get("month") or datetime.now().strftime("%Y-%m")
    return jsonify(work_summary(db, month))


@app.route("/api/payslips", methods=["GET"])
def api_payslips_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    rows = db.execute(
        "SELECT * FROM payslips ORDER BY pay_month DESC").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/payslips", methods=["POST"])
def api_payslips_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    slip = payslip_from_input(data, lambda d, k: d.get(k))
    if not slip.get("pay_month"):
        return api_error(400, {"error": "pay_month is required (YYYY-MM)"})
    db = get_db()
    cols = ["pay_month", "pay_date", "gross_pay", "tax",
            "national_insurance", "pension", "other_deductions",
            "net_pay", "hours_paid", "notes"]
    try:
        cur = db.execute(
            f"INSERT INTO payslips ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [slip[c] for c in cols],
        )
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a payslip already exists for that month"})
    db.commit()
    row = db.execute("SELECT * FROM payslips WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/payslips/<int:slip_id>", methods=["PATCH"])
def api_payslips_update(slip_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM payslips WHERE id = ?",
                     (slip_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": "payslip not found"})
    merged = dict(row)
    for key in ("pay_month", "pay_date", "gross_pay", "tax",
                "national_insurance", "pension", "other_deductions",
                "net_pay", "hours_paid", "notes"):
        if key in data:
            merged[key] = data.get(key)
    slip = payslip_from_input(merged, lambda d, k: d.get(k))
    if not slip.get("pay_month"):
        return api_error(400, {"error": "pay_month is required (YYYY-MM)"})
    dup = db.execute(
        "SELECT 1 FROM payslips WHERE pay_month = ? AND id != ?",
        (slip["pay_month"], slip_id)).fetchone()
    if dup:
        return api_error(400, {"error": "a payslip already exists for that month"})
    db.execute(
        "UPDATE payslips SET pay_month = ?, pay_date = ?, gross_pay = ?, "
        "tax = ?, national_insurance = ?, pension = ?, "
        "other_deductions = ?, net_pay = ?, hours_paid = ?, notes = ? "
        "WHERE id = ?",
        (slip["pay_month"], slip["pay_date"], slip["gross_pay"],
         slip["tax"], slip["national_insurance"], slip["pension"],
         slip["other_deductions"], slip["net_pay"], slip["hours_paid"],
         slip["notes"], slip_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM payslips WHERE id = ?",
                     (slip_id,)).fetchone()
    return jsonify(dict(row))


# ---------------------------------------------------------------- agents API

def _hub_data(db):
    """Agents hub bundle: roster, events, messages, tasks, gauges.

    On a DB without the agent tables (pre-migration 002/004) returns
    empty lists / zero stats instead of raising — the dashboard route
    degrades to an empty hub and the API endpoints still need the tables.
    """
    try:
        agents = [dict(r) for r in db.execute(
            "SELECT * FROM agents ORDER BY id").fetchall()]
        agent_events = [dict(r) for r in db.execute(
            "SELECT * FROM agent_events ORDER BY created_at DESC, id DESC "
            "LIMIT 20").fetchall()]
        agent_messages = [dict(r) for r in db.execute(
            "SELECT * FROM agent_messages ORDER BY created_at DESC, id DESC "
            "LIMIT 30").fetchall()]
        agent_tasks = [dict(r) for r in db.execute(
            "SELECT * FROM agent_tasks ORDER BY created_at DESC, id DESC "
            "LIMIT 20").fetchall()]
        agent_stats = {
            # FRIDAY's calm "Health check: ..." line is logged once per
            # healthy check round — counting those is counting check runs.
            "checks": db.execute(
                "SELECT COUNT(*) c FROM agent_events WHERE agent = 'FRIDAY' "
                "AND event LIKE 'Health check:%'").fetchone()["c"],
            "restarts": db.execute(
                "SELECT COUNT(*) c FROM agent_events WHERE agent = 'FRIDAY' "
                "AND event LIKE '%restarted%'").fetchone()["c"],
            "queue_done": db.execute(
                "SELECT COUNT(*) c FROM upload_queue WHERE status IN "
                "('done', 'needs_review', 'failed')").fetchone()["c"],
            "warnings": db.execute(
                "SELECT COUNT(*) c FROM agent_events WHERE level IN "
                "('warn', 'alert')").fetchone()["c"],
            "messages": db.execute(
                "SELECT COUNT(*) c FROM agent_messages").fetchone()["c"],
        }
    except sqlite3.Error:
        return {"agents": [], "agent_events": [], "agent_messages": [],
                "agent_tasks": [],
                "agent_stats": {"checks": 0, "restarts": 0, "queue_done": 0,
                                "warnings": 0, "messages": 0},
                "agent_positions": HUB_NODE_POSITIONS,
                "agent_edges": HUB_EDGES}
    return {"agents": agents, "agent_events": agent_events,
            "agent_messages": agent_messages, "agent_tasks": agent_tasks,
            "agent_stats": agent_stats,
            "agent_positions": HUB_NODE_POSITIONS,
            "agent_edges": HUB_EDGES}


@app.route("/api/agents", methods=["GET"])
def api_agents_list():
    """The agent roster, seed order (JARVIS / EDITH / FRIDAY / DUM-E / U)."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    return jsonify([dict(r) for r in db.execute(
        "SELECT * FROM agents ORDER BY id").fetchall()])


@app.route("/api/agents/events", methods=["GET"])
def api_agents_events():
    """Latest 20 agent events, newest first."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    return jsonify([dict(r) for r in db.execute(
        "SELECT * FROM agent_events ORDER BY created_at DESC, id DESC "
        "LIMIT 20").fetchall()])


@app.route("/api/agents/heartbeat", methods=["POST"])
def api_agents_heartbeat():
    """An agent checks in: {"name", "status", "current_task"[, "last_action"]}.

    Updates that agent's row + last_seen. The agent must already exist in
    the roster — unknown names get 404, so nobody can invent an agent.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    status = str(data.get("status") or "").strip().lower()
    task = str(data.get("current_task") or "").strip() or None
    action = str(data.get("last_action") or "").strip() or None
    if not name:
        return api_error(400, {"error": "name is required"})
    if status not in AGENT_STATUSES:
        return api_error(400, {"error": f"invalid status (one of: {', '.join(AGENT_STATUSES)})"})
    db = get_db()
    row = db.execute("SELECT id FROM agents WHERE name = ?", (name,)).fetchone()
    if row is None:
        return api_error(404, {"error": "unknown agent"})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if action is not None:
        db.execute(
            "UPDATE agents SET status = ?, current_task = ?, last_action = ?, "
            "last_seen = ? WHERE name = ?", (status, task, action, now, name))
    else:
        db.execute(
            "UPDATE agents SET status = ?, current_task = ?, last_seen = ? "
            "WHERE name = ?", (status, task, now, name))
    db.commit()
    row = db.execute("SELECT * FROM agents WHERE name = ?", (name,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/agents/event", methods=["POST"])
def api_agents_event():
    """Log one activity line: {"agent", "level", "event"
    [, "reason", "detail"]}.

    reason/detail are FRIDAY's thought triple (why she did it / what
    happened) — both optional, stored when the DB has migration 004.
    Also updates that agent's last_action so the Agents tab card shows it.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    agent = str(data.get("agent") or "").strip()
    level = str(data.get("level") or "info").strip().lower()
    event = str(data.get("event") or "").strip()
    reason = str(data.get("reason") or "").strip() or None
    detail = str(data.get("detail") or "").strip() or None
    if not agent or not event:
        return api_error(400, {"error": "agent and event are required"})
    if level not in AGENT_LEVELS:
        return api_error(400, {"error": f"invalid level (one of: {', '.join(AGENT_LEVELS)})"})
    db = get_db()
    row = db.execute("SELECT id FROM agents WHERE name = ?", (agent,)).fetchone()
    if row is None:
        return api_error(404, {"error": "unknown agent"})
    try:
        cur = db.execute(
            "INSERT INTO agent_events (agent, level, event, reason, detail) "
            "VALUES (?,?,?,?,?)", (agent, level, event, reason, detail))
    except sqlite3.Error:
        # Pre-migration-004 DB has no reason/detail columns — the
        # headline still lands.
        cur = db.execute(
            "INSERT INTO agent_events (agent, level, event) VALUES (?,?,?)",
            (agent, level, event))
    db.execute("UPDATE agents SET last_action = ? WHERE name = ?",
               (event, agent))
    db.commit()
    row = db.execute("SELECT * FROM agent_events WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/agents/messages", methods=["GET"])
def api_agents_messages():
    """Latest 30 crew messages, newest first."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    return jsonify([dict(r) for r in db.execute(
        "SELECT * FROM agent_messages ORDER BY created_at DESC, id DESC "
        "LIMIT 30").fetchall()])


@app.route("/api/agents/message", methods=["POST"])
def api_agents_message():
    """Post one crew message: {"from_agent", "to_agent", "kind", "message"}.

    kind is one of: handoff / note / question / answer / reply (default
    note). Both agents must exist in the roster — unknown names get 400,
    so nobody can invent a conversation partner. Only real messages are
    stored; nothing is seeded.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    from_agent = str(data.get("from_agent") or "").strip()
    to_agent = str(data.get("to_agent") or "").strip()
    kind = str(data.get("kind") or "note").strip().lower()
    message = str(data.get("message") or "").strip()
    if not from_agent or not to_agent or not message:
        return api_error(400, {"error": "from_agent, to_agent and message are required"})
    if kind not in MESSAGE_KINDS:
        return api_error(400, {"error": f"invalid kind (one of: {', '.join(MESSAGE_KINDS)})"})
    db = get_db()
    for name in (from_agent, to_agent):
        row = db.execute("SELECT id FROM agents WHERE name = ?",
                         (name,)).fetchone()
        if row is None:
            return api_error(400, {"error": f"unknown agent: {name}"})
    cur = db.execute(
        "INSERT INTO agent_messages (from_agent, to_agent, kind, message) "
        "VALUES (?,?,?,?)", (from_agent, to_agent, kind, message))
    db.commit()
    row = db.execute("SELECT * FROM agent_messages WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/agents/tasks", methods=["GET"])
def api_agents_tasks():
    """List Ask FRIDAY tasks, newest first (optional ?status= filter)."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    status = (request.args.get("status") or "").strip().lower()
    q = "SELECT * FROM agent_tasks"
    params = []
    if status:
        if status not in TASK_STATUSES:
            return api_error(400, {"error": f"invalid status (one of: {', '.join(TASK_STATUSES)})"})
        q += " WHERE status = ?"
        params.append(status)
    q += " ORDER BY created_at DESC, id DESC LIMIT 50"
    return jsonify([dict(r) for r in db.execute(q, params).fetchall()])


@app.route("/api/agents/tasks", methods=["POST"])
@login_required
def api_agents_tasks_add():
    """Ask FRIDAY something (Agents tab form — session auth, not key).

    JSON or form: {"agent" (default FRIDAY), "request"}. The requester
    is Wenura — the only person who can log into the dashboard.
    The task starts pending; FRIDAY claims it from her inbox poll.
    """
    data = request.get_json(silent=True) or {}
    agent = str(data.get("agent") or request.form.get("agent") or "FRIDAY").strip()
    req = str(data.get("request") or request.form.get("request") or "").strip()
    if not req:
        return api_error(400, {"error": "request is required"})
    db = get_db()
    row = db.execute("SELECT id FROM agents WHERE name = ?",
                     (agent,)).fetchone()
    if row is None:
        return api_error(404, {"error": "unknown agent"})
    cur = db.execute(
        "INSERT INTO agent_tasks (agent, request, requested_by) "
        "VALUES (?,?,?)", (agent, req, "Wenura"))
    db.commit()
    row = db.execute("SELECT * FROM agent_tasks WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/agents/tasks/<int:task_id>/claim", methods=["POST"])
def api_agents_tasks_claim(task_id):
    """Claim one pending task: pending -> working (atomic).

    Body: {"agent": "FRIDAY"}. A second claim on the same task gets 409
    — two agents can never work the same request.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    agent = str(data.get("agent") or "").strip() or None
    db = get_db()
    if agent:
        row = db.execute("SELECT id FROM agents WHERE name = ?",
                         (agent,)).fetchone()
        if row is None:
            return api_error(400, {"error": "unknown agent"})
    cur = db.execute(
        "UPDATE agent_tasks SET status = 'working', "
        "updated_at = datetime('now') WHERE id = ? AND status = 'pending'",
        (task_id,))
    if cur.rowcount == 0:
        row = db.execute("SELECT * FROM agent_tasks WHERE id = ?",
                         (task_id,)).fetchone()
        if row is None:
            return api_error(404, {"error": "task not found"})
        return api_error(409, {"error": f"task is {row['status']}, not pending"})
    db.commit()
    row = db.execute("SELECT * FROM agent_tasks WHERE id = ?",
                     (task_id,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/agents/tasks/<int:task_id>/resolve", methods=["POST"])
def api_agents_tasks_resolve(task_id):
    """Resolve a claimed task: working -> done | declined.

    Body: {"status": "done", "reply": "..."}. Only a task in 'working'
    can be resolved — anything else gets 409, so a reply can never be
    recorded twice or for a task nobody claimed.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    status = str(data.get("status") or "").strip().lower()
    reply = str(data.get("reply") or "").strip() or None
    if status not in ("done", "declined"):
        return api_error(400, {"error": "status must be one of: done, declined"})
    db = get_db()
    cur = db.execute(
        "UPDATE agent_tasks SET status = ?, reply = ?, "
        "updated_at = datetime('now') WHERE id = ? AND status = 'working'",
        (status, reply, task_id))
    if cur.rowcount == 0:
        row = db.execute("SELECT * FROM agent_tasks WHERE id = ?",
                         (task_id,)).fetchone()
        if row is None:
            return api_error(404, {"error": "task not found"})
        return api_error(409, {"error": f"task is {row['status']}, not working"})
    db.commit()
    row = db.execute("SELECT * FROM agent_tasks WHERE id = ?",
                     (task_id,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/hub", methods=["GET"])
@login_required
def api_hub():
    """One bundle for the Agents tab live poller (session auth, not key).

    The browser has no API key, so the tab polls this single endpoint
    every 10 seconds and re-renders in place: roster, messages, events,
    tasks and gauges.
    """
    return jsonify(_hub_data(get_db()))


@app.route("/api/queue/pending", methods=["GET"])
def api_queue_pending():
    """How many upload-queue items are waiting: {"pending": N}."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    n = db.execute(
        "SELECT COUNT(*) c FROM upload_queue WHERE status = 'pending'"
    ).fetchone()["c"]
    return jsonify({"pending": n})


@app.route("/api/uploads", methods=["POST"])
@login_required
def api_uploads_add():
    """Upload photos for the queue (browser form — session auth, not key).

    Multipart: images (multiple files), description (text), kind
    (food / groceries / receipt / other / auto, default auto).
    Creates a pending upload_queue row and stores the files under
    <data-dir>/uploads/<queue-id>/. Returns the created row (201).
    """
    kind = valid_upload_kind(request.form.get("kind"))
    if kind is None:
        return api_error(400, {"error": f"invalid kind (one of: {', '.join(UPLOAD_KINDS)})"})
    description = (request.form.get("description") or "").strip() or None
    files = [f for f in request.files.getlist("images") if f and f.filename]
    if not files:
        return api_error(400, {"error": "at least one image is required"})
    if len(files) > MAX_UPLOAD_FILES:
        return api_error(400, {"error": f"at most {MAX_UPLOAD_FILES} images per upload"})
    for f in files:
        _root, ext = os.path.splitext(f.filename or "")
        if ext.lower() not in ALLOWED_UPLOAD_EXTS:
            return api_error(400, {"error": f"unsupported file type: {f.filename} "
                             f"(images only: {', '.join(sorted(ALLOWED_UPLOAD_EXTS))})"})
    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO upload_queue (kind, source, payload, description, "
            "files, status) VALUES (?,?,?,?,?, 'pending')",
            (kind, "site upload",
             json.dumps({"filenames": [f.filename for f in files]}),
             description, json.dumps([])),
        )
    except sqlite3.Error:
        return api_error(503, {"error": "upload queue needs migration 003 — "
                          "run migrations/migrate.py"})
    queue_id = cur.lastrowid
    item_dir = os.path.join(UPLOAD_DIR, str(queue_id))
    os.makedirs(item_dir, exist_ok=True)
    saved = []
    try:
        for i, f in enumerate(files):
            _root, ext = os.path.splitext(f.filename or "")
            stem = secure_filename(os.path.splitext(f.filename)[0]) or "photo"
            name = f"{i + 1:02d}-{stem}{ext.lower()}"
            f.save(os.path.join(item_dir, name))
            saved.append(f"uploads/{queue_id}/{name}")
    except Exception:  # noqa: BLE001 — don't leave a half-saved item behind
        for p in saved:
            try:
                os.unlink(os.path.join(DATA_DIR, p))
            except OSError:
                pass
        db.execute("DELETE FROM upload_queue WHERE id = ?", (queue_id,))
        db.commit()
        return api_error(500, {"error": "could not save uploaded files"})
    db.execute("UPDATE upload_queue SET files = ? WHERE id = ?",
               (json.dumps(saved), queue_id))
    db.commit()
    row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                     (queue_id,)).fetchone()
    return jsonify(queue_item_dict(row)), 201


@app.route("/api/queue", methods=["GET"])
def api_queue_list():
    """List upload-queue items, newest first (optional ?status= filter)."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    status = (request.args.get("status") or "").strip().lower()
    q = "SELECT * FROM upload_queue"
    params = []
    if status:
        if status not in UPLOAD_STATUSES:
            return api_error(400, {"error": f"invalid status (one of: {', '.join(UPLOAD_STATUSES)})"})
        q += " WHERE status = ?"
        params.append(status)
    q += " ORDER BY created_at DESC, id DESC"
    return jsonify([queue_item_dict(r)
                    for r in db.execute(q, params).fetchall()])


@app.route("/api/queue/<int:item_id>/claim", methods=["POST"])
def api_queue_claim(item_id):
    """Claim one pending item: pending -> processing (atomic).

    Body: {"agent": "FRIDAY"}. The agent must exist in the roster.
    A second claim on the same item gets 409 — two agents can never
    process the same item.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    agent = str(data.get("agent") or "").strip() or None
    db = get_db()
    if agent:
        row = db.execute("SELECT id FROM agents WHERE name = ?",
                         (agent,)).fetchone()
        if row is None:
            return api_error(400, {"error": "unknown agent"})
    cur = db.execute(
        "UPDATE upload_queue SET status = 'processing', processed_by = ? "
        "WHERE id = ? AND status = 'pending'", (agent, item_id))
    if cur.rowcount == 0:
        row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                         (item_id,)).fetchone()
        if row is None:
            return api_error(404, {"error": "queue item not found"})
        return api_error(409, {"error": f"queue item is {row['status']}, not pending"})
    db.commit()
    row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                     (item_id,)).fetchone()
    return jsonify(queue_item_dict(row))


@app.route("/api/queue/<int:item_id>/resolve", methods=["POST"])
def api_queue_resolve(item_id):
    """Resolve a claimed item: processing -> done | needs_review | failed.

    Body: {"status": "done", "result_summary": "..."}. Only an item in
    'processing' can be resolved — anything else gets 409, so a result
    can never be recorded twice or for an item nobody claimed.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    status = str(data.get("status") or "").strip().lower()
    summary = str(data.get("result_summary") or "").strip() or None
    if status not in ("done", "needs_review", "failed"):
        return api_error(400, {"error": "status must be one of: done, needs_review, failed"})
    db = get_db()
    cur = db.execute(
        "UPDATE upload_queue SET status = ?, result_summary = ? "
        "WHERE id = ? AND status = 'processing'",
        (status, summary, item_id))
    if cur.rowcount == 0:
        row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                         (item_id,)).fetchone()
        if row is None:
            return api_error(404, {"error": "queue item not found"})
        return api_error(409, {"error": f"queue item is {row['status']}, not processing"})
    db.commit()
    row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                     (item_id,)).fetchone()
    return jsonify(queue_item_dict(row))


@app.route("/api/summary", methods=["GET"])
def api_summary():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    days = day_summaries(db)
    spend = month_spend(db)
    bills = [dict(r) for r in db.execute(
        "SELECT * FROM bills ORDER BY due_day").fetchall()]
    expiring = expiring_groups(db)
    fresh_groceries = db.execute(
        "SELECT COUNT(*) c FROM grocery_items WHERE status = 'fresh'").fetchone()["c"]
    try:
        accounts = [dict(r) for r in db.execute(
            "SELECT * FROM accounts ORDER BY id").fetchall()]
    except sqlite3.Error:
        accounts = []
    return jsonify({
        "days": days,
        "latest_day": days[0] if days else None,
        "spend_this_month": spend,
        "daily_calorie_target": num(get_setting(db, "daily_calorie_target")),
        "monthly_budget": num(get_setting(db, "monthly_budget")),
        "bills": bills,
        "accounts": {
            "accounts": accounts,
            "total": round(sum(a["balance"] or 0 for a in accounts), 2),
        },
        "budgets": budget_summary(db),
        "groceries": {
            "fresh": fresh_groceries,
            "expiring": {k: len(v) for k, v in expiring.items()},
        },
        "totals": {
            "entries": db.execute("SELECT COUNT(*) c FROM calorie_entries").fetchone()["c"],
            "total_kcal": db.execute("SELECT COALESCE(SUM(kcal),0) s FROM calorie_entries").fetchone()["s"],
            "transactions": db.execute("SELECT COUNT(*) c FROM transactions").fetchone()["c"],
            "grocery_items": db.execute("SELECT COUNT(*) c FROM grocery_items").fetchone()["c"],
        },
    })


if __name__ == "__main__":
    init_db()
    print(f"Dashboard starting — DB: {DB_PATH}  port: {PORT}")
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=PORT)
    except ImportError:
        print("waitress not installed, falling back to Flask dev server", file=sys.stderr)
        app.run(host="0.0.0.0", port=PORT)
