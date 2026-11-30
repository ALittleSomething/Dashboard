#!/usr/bin/env python3
"""Dashboard — self-hosted calories + finance + groceries tracker.

One page, six tabs (Overview / Calories / Finance / Groceries / Agents /
Uploads), SQLite.
- Web UI: single-user login, password from DASHBOARD_PASSWORD, session cookie.
- JSON API for JARVIS: all /api/* routes need X-Api-Key == DASHBOARD_API_KEY,
  except POST /api/uploads, POST /api/agents/tasks and GET /api/hub,
  which use the logged-in session (browser forms / live poller).
- No secrets in code: everything sensitive comes from env vars.

Data model (v4):
- calorie_entries: food eaten, optionally linked to the purchase that
  bought it via purchase_id -> transactions(id) (buy a burger, eat it).
- transactions: money out (purchases, bills...). A transaction can be
  linked from calorie entries (food eaten from it) and grocery items
  (items bought on that shopping trip).
- grocery_items: individual grocery items with expiry_date + status
  (fresh / used / expired), optionally linked to a shopping transaction.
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
from datetime import datetime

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
                           ("category_budgets", "{}")):
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                         (key, value))
        # seed the agent roster if missing (never overwrites live rows —
        # a heartbeat may already have changed FRIDAY to online).
        for name, role, host, status, task in AGENT_SEED:
            conn.execute(
                "INSERT OR IGNORE INTO agents (name, role, host, status, current_task) "
                "VALUES (?,?,?,?,?)", (name, role, host, status, task))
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

TX_CATEGORIES = ["Food & Drink", "Takeaway", "Groceries", "Transport",
                 "Shopping", "Entertainment", "Bills", "Rent", "Council Tax",
                 "Other"]
TX_ACCOUNTS = ["Revolut Metal", "Uber Money", "Other"]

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
    return render_template(
        "dashboard.html",
        tab=request.args.get("tab", "overview"),
        days=days, latest=latest, grouped=grouped,
        entries=[dict(e) for e in entries],
        transactions=txs, tx_by_id=tx_by_id, linked=linked,
        groceries_by_purchase=groceries_by_purchase,
        groceries=groceries, expiring=expiring,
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
        tx_accounts=TX_ACCOUNTS, grocery_statuses=GROCERY_STATUSES,
        grocery_storage=GROCERY_STORAGE,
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
    if not merchant or amount is None:
        return "Merchant and amount are required.", 400
    db.execute(
        "INSERT INTO transactions (tx_date, merchant, amount, category, account, note) "
        "VALUES (?,?,?,?,?,?)",
        (tx_date, merchant, amount,
         (request.form.get("category") or "Other").strip(),
         (request.form.get("account") or "Other").strip(),
         (request.form.get("note") or "").strip() or None),
    )
    db.commit()
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/transactions/<int:tx_id>/delete", methods=["POST"])
@login_required
def transactions_delete(tx_id):
    db = get_db()
    db.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
    db.commit()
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
    merchant = str(data.get("merchant") or "").strip()
    amount = num(data.get("amount"))
    tx_date = str(data.get("date") or data.get("tx_date") or "").strip() \
        or datetime.now().strftime("%Y-%m-%d")
    if not merchant or amount is None:
        return api_error(400, {"error": "merchant and amount are required"})
    db = get_db()
    cur = db.execute(
        "INSERT INTO transactions (tx_date, merchant, amount, category, account, note) "
        "VALUES (?,?,?,?,?,?)",
        (tx_date, merchant, amount,
         str(data.get("category") or "Other").strip(),
         str(data.get("account") or "Revolut Metal").strip(),
         str(data.get("note") or "").strip() or None),
    )
    db.commit()
    row = db.execute("SELECT * FROM transactions WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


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
    return jsonify({
        "days": days,
        "latest_day": days[0] if days else None,
        "spend_this_month": spend,
        "daily_calorie_target": num(get_setting(db, "daily_calorie_target")),
        "monthly_budget": num(get_setting(db, "monthly_budget")),
        "bills": bills,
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
