#!/usr/bin/env python3
"""Web UI routes: login, the dashboard page, and the form posts.

Every route here is session-authenticated (login_required). The JSON API
lives in routes/api.py. Error/validation strings come from copy.py.
"""
import hmac
import json
import os
import sqlite3
from datetime import datetime, timedelta

from flask import (
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)

from .. import config, copy
from ..auth import (
    clear_login_failures,
    csrf_request_is_valid,
    login_rate_limited,
    login_required,
    record_login_failure,
)
from ..db import get_db, get_setting, purchase_exists
from ..copy import ACCOUNT_TYPE_LABELS, CAL_FIELDS
from ..flask_app import app
from ..seeds import AGENT_CONNECTORS, AGENT_ICONS
from ..services.agents import hub_data, queue_item_dict
from ..services.bills import bill_dict, bill_from_input
from ..services.calories import (
    day_summaries,
    entry_from_input,
    month_spend,
    nutrition_overview,
    salt_from_sodium,
)
from ..services.configs import (
    config_dict,
    log_from_config,
    log_from_recipe,
    recipe_dict,
    suggest_deduction,
    validate_entry_kcal,
)
from ..services.foods import food_dict
from ..services.groceries import (
    CATEGORY_KINDS,
    SHOP_KINDS,
    batch_events,
    batch_stock,
    create_batch,
    expiring_groups,
    grocery_counts,
    grocery_from_input,
    grocery_with_days,
    mark_all_used,
    product_batches_grouped,
    product_dict,
    throw_away,
    use_some,
    waste_summary,
)
from ..services.reporting import monthly_report
from ..services.finance import (
    add_transaction,
    allocation_total,
    budget_from_input,
    budget_summary,
    create_transfer,
    delete_transaction,
    transfer_dict,
    update_transaction,
)
from ..services.work import (
    contract_hours,
    payslip_from_input,
    work_day_dict,
    work_day_from_input,
    work_summary,
)
from ..util import as_int, fmt_money, fmt_num, num


# Rows shown in the Finance transactions list and the purchase-link
# dropdowns. 500 keeps a year's worth of auto-logged rows visible
# without the page slowing down; the totals never depended on it
# (they are computed from the whole table), so nothing else changes.
TX_LIST_LIMIT = 500


@app.before_request
def _csrf_check():
    """CSRF gate for browser POSTs to web routes (see auth.py for the
    rule). The JSON API (/api/*, X-Api-Key) is not in scope."""
    if request.method == "POST" and not request.path.startswith("/api/"):
        if not csrf_request_is_valid():
            return "Invalid or missing CSRF token.", 403


@app.route("/")
def index():
    if session.get("logged_in"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if login_rate_limited(ip):
            return ("Too many failed sign-in attempts. "
                    "Try again in a few minutes."), 429
        supplied = request.form.get("password", "")
        if config.PASSWORD and hmac.compare_digest(supplied, config.PASSWORD):
            clear_login_failures(ip)
            session.permanent = True
            session["logged_in"] = True
            return redirect(request.args.get("next") or url_for("dashboard"))
        record_login_failure(ip)
        error = copy.ERR_WRONG_PASSWORD
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ ask

_MONTH_WORDS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
}


def _ask_month(question, current_month):
    """The month a question asks about: a month name ("in November"),
    "last month", or the current month by default."""
    q = (question or "").lower()
    now = datetime.now()
    if "last month" in q:
        y, m = now.year, now.month - 1
        if m == 0:
            y, m = y - 1, 12
        return f"{y:04d}-{m:02d}"
    for name, m in _MONTH_WORDS.items():
        if name in q:
            y = now.year
            if (y, m) > (now.year, now.month):
                y -= 1
            return f"{y:04d}-{m:02d}"
    return current_month


def _answer_question(db, question, current_month):
    """Ask-for-a-view (design §12b part c): component picking, not
    freeform generation. The question is matched on the server
    against a small fixed set of intents — waste, spend-by-shop,
    spend-by-category, calories, stock/expiry — each backed by the
    monthly/reporting endpoints, and rendered with the existing
    table/card/chart components. A question that matches no intent
    says so plainly and offers the closest intent."""
    q = (question or "").strip().lower()
    if not q:
        return None
    month = _ask_month(q, current_month)
    report = monthly_report(db, month)
    intents = {
        "waste": ("waste", "wasted", "thrown", "expired", "bin"),
        "spend_shop": ("spend", "spent", "shop", "tesco", "spicemarke",
                       "store", "where"),
        "spend_category": ("category", "categories", "groceries",
                           "eating out", "takeaway", "work food",
                           "bills", "shopping", "transport"),
        "calories": ("calor", "kcal", "ate", "eaten", "food", "macros",
                     "protein"),
        "stock": ("stock", "fridge", "expir", "left", "have", "cupboard"),
    }
    scores = {k: sum(1 for w in words if w in q)
              for k, words in intents.items()}
    # A shop name in the question is a spend-by-shop question even
    # without the word "spend".
    shop_hit = None
    try:
        for s in db.execute(
                "SELECT id, name FROM shops").fetchall():
            if s["name"].lower() in q:
                shop_hit = dict(s)
                break
    except sqlite3.Error:
        shop_hit = None
    if shop_hit:
        scores["spend_shop"] += 2
    best = max(scores, key=lambda k: scores[k])
    if scores[best] == 0:
        return {"question": question, "intent": None, "month": month,
                "title": None, "rows": [], "chart": None,
                "note": copy.TEMPLATE["ask_no_match"],
                "suggestion": None}
    money = report["money"]
    if best == "waste":
        rows = []
        try:
            for r in db.execute(
                    "SELECT e.event_type, e.qty, e.unit, e.event_date, "
                    "p.name AS product, b.price_per_unit, b.unit AS bu, "
                    "w.label AS reason FROM grocery_events e "
                    "JOIN grocery_batches b ON b.id = e.batch_id "
                    "JOIN products p ON p.id = b.product_id "
                    "LEFT JOIN waste_reasons w ON w.id = e.reason_id "
                    "WHERE e.event_type IN ('expired', 'wasted') "
                    "AND substr(e.event_date,1,7) = ? "
                    "ORDER BY e.event_date DESC, e.id DESC",
                    (month,)).fetchall():
                d = dict(r)
                d["value"] = (round(d["qty"] * d["price_per_unit"], 2)
                              if d["price_per_unit"] is not None
                              and d["unit"] == d["bu"] else None)
                rows.append(d)
        except sqlite3.Error:
            rows = []
        return {"question": question, "intent": "waste", "month": month,
                "title": copy.TEMPLATE["ask_waste_title"].format(month=month),
                "rows": rows, "chart": None,
                "note": report["groceries"]["waste_display"],
                "suggestion": None}
    if best == "spend_shop":
        rows = money["spend_per_shop"]
        if shop_hit:
            rows = [r for r in rows
                    if r["shop"] == shop_hit["name"]]
            title = copy.TEMPLATE["ask_shop_title"].format(
                shop=shop_hit["name"], month=month)
        else:
            title = copy.TEMPLATE["ask_shop_title_all"].format(month=month)
        chart = {"labels": [r["shop"] for r in rows],
                 "values": [r["total"] for r in rows]} if rows else None
        return {"question": question, "intent": "spend_shop",
                "month": month, "title": title, "rows": rows,
                "chart": chart, "note": None, "suggestion": None}
    if best == "spend_category":
        rows = money["spend_per_category"]
        chart = {"labels": [r["category"] for r in rows],
                 "values": [r["total"] for r in rows]} if rows else None
        return {"question": question, "intent": "spend_category",
                "month": month,
                "title": copy.TEMPLATE["ask_category_title"].format(month=month),
                "rows": rows, "chart": chart, "note": None,
                "suggestion": None}
    if best == "calories":
        ov = nutrition_overview(db)
        return {"question": question, "intent": "calories",
                "month": month,
                "title": copy.TEMPLATE["ask_calories_title"],
                "rows": ov["days"], "chart": {
                    "labels": [d["label"] for d in ov["days"]],
                    "values": [d["kcal"] for d in ov["days"]]},
                "note": copy.TEMPLATE["ask_calories_note"].format(
                    kcal=fmt_num(report["food"]["total_kcal"]),
                    days=report["food"]["days_logged"],
                    avg=fmt_num(report["food"]["avg_kcal_per_logged_day"])),
                "suggestion": None}
    # stock / expiry
    groups = expiring_groups(db)
    rows = []
    for key, label in (("expired", "Expired"), ("today", "Today"),
                       ("tomorrow", "Tomorrow"),
                       ("this_week", "This week")):
        for b in groups[key]:
            d = dict(b)
            d["when"] = label
            rows.append(d)
    return {"question": question, "intent": "stock", "month": month,
            "title": copy.TEMPLATE["ask_stock_title"], "rows": rows, "chart": None,
            "note": (copy.TEMPLATE["ask_stock_empty"] if not rows else None),
            "suggestion": None}


@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()
    days = day_summaries(db)
    latest = days[0] if days else None
    _today = datetime.now().strftime("%Y-%m-%d")
    cal_today = next((d for d in days if d["entry_date"] == _today), None)
    # Nutrition overview (charts + today macros + week stats + streak)
    # — computed live from calorie_entries by the service, never inline.
    cal_overview = nutrition_overview(db)
    cal_month_days = [d for d in days if d["entry_date"][:7] == _today[:7]]
    cal_month = {"kcal": round(sum(d["kcal"] for d in cal_month_days), 2),
                 "entries": sum(d["entries"] for d in cal_month_days)}
    entries = db.execute(
        "SELECT * FROM calorie_entries ORDER BY entry_date DESC, time_eaten DESC, id DESC"
    ).fetchall()
    grouped = {}
    for e in entries:
        # weekday is the date spelled out (audit R6) — computed here,
        # never stored on the entry.
        d = dict(e)
        try:
            d["weekday"] = datetime.strptime(
                d["entry_date"], "%Y-%m-%d").strftime("%A")
        except (ValueError, TypeError):
            d["weekday"] = None
        grouped.setdefault(d["entry_date"], []).append(d)
    txs = db.execute(
        f"SELECT * FROM transactions ORDER BY tx_date DESC, id DESC LIMIT {TX_LIST_LIMIT}"
    ).fetchall()
    tx_by_id = {t["id"]: dict(t) for t in txs}
    # Accounts first: the transaction list derives its "Paid from"
    # label from account_id (the legacy TEXT account column is gone,
    # audit R7 — the name is derived, never stored on the row).
    # Same for the category / shop names (v11: category_id, shop_id).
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
    try:
        _cats = {r["id"]: r["name"] for r in db.execute(
            "SELECT id, name FROM categories").fetchall()}
    except sqlite3.Error:
        _cats = {}
    try:
        _shops = {r["id"]: r["name"] for r in db.execute(
            "SELECT id, name FROM shops").fetchall()}
    except sqlite3.Error:
        _shops = {}
    # dicts (not Rows) so the template can safely read account_id even
    # on a pre-v6 DB where the column does not exist yet.
    tx_list = []
    for t in txs:
        d = dict(t)
        d.setdefault("account_id", None)
        d.setdefault("payment_method", None)
        d.setdefault("payment_path", None)
        d.setdefault("reward_rate", None)
        d.setdefault("kind", "spend")
        d.setdefault("shop_id", None)
        d.setdefault("category_id", None)
        # Display labels, derived from the FKs — never stored.
        _acct = account_by_id.get(d["account_id"]) if d["account_id"] else None
        d["account"] = _acct["name"] if _acct else None
        d["category"] = _cats.get(d["category_id"]) or "Other"
        d["category_name"] = d["category"]
        d["shop_name"] = _shops.get(d["shop_id"])
        tx_list.append(d)
    tx_by_id = {t["id"]: t for t in tx_list}
    # Spending per day for the last 14 days (Overview area chart) —
    # computed from the transactions already fetched above; days with
    # no spending show £0, so the chart is honest, never invented.
    _spend_by_day = {}
    for _t in tx_list:
        _spend_by_day[_t["tx_date"]] = round(
            _spend_by_day.get(_t["tx_date"], 0) + (_t["amount"] or 0), 2)
    spend_days = []
    for _i in range(13, -1, -1):
        _d = (datetime.now() - timedelta(days=_i)).strftime("%Y-%m-%d")
        spend_days.append({"date": _d, "label": _d[5:],
                           "amount": _spend_by_day.get(_d, 0.0)})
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
    # grocery batches bought on each shopping trip (v11: batches +
    # products, not the flat grocery_items table)
    groceries_by_purchase = {}
    try:
        for gr in db.execute(
                "SELECT b.id, p.name, b.purchase_id FROM grocery_batches b "
                "JOIN products p ON p.id = b.product_id "
                "WHERE b.purchase_id IS NOT NULL").fetchall():
            groceries_by_purchase.setdefault(
                gr["purchase_id"], []).append(dict(gr))
    except sqlite3.Error:
        groceries_by_purchase = {}
    # All batches with computed stock (qty remaining, contents
    # remaining, status — never stored, audit O1), soonest expiry
    # first; batches with no expiry date sort last, never most
    # urgent (audit B4: ORDER BY expiry_date IS NULL, expiry_date).
    try:
        _batch_ids = [r["id"] for r in db.execute(
            "SELECT id FROM grocery_batches ORDER BY "
            "expiry_date IS NULL, expiry_date ASC, created_at DESC"
        ).fetchall()]
        groceries = [b for b in
                     (batch_stock(db, bid) for bid in _batch_ids) if b]
    except sqlite3.Error:
        groceries = []
    # Recently added batches (newest first) — the Groceries tab's
    # "recently added" strip. Expired batches drop out of the main
    # list 30 days after expiry (design §14 decision 8) but stay in
    # history and in the monthly waste counts.
    _thirty_days_ago = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    grocery_recent = [b for b in sorted(
        groceries, key=lambda b: (b.get("created_at") or "", b["id"]),
        reverse=True)
        if b.get("qty_remaining", 0) > 0
        or not b.get("expiry_date")
        or b["expiry_date"] >= _thirty_days_ago][:8]
    # Category / shop cards for the Groceries tab (level 1).
    try:
        grocery_cats = grocery_counts(db)
    except sqlite3.Error:
        grocery_cats = {"categories": [], "shops": []}
    # Nearest-expiry urgency per category, in days (London) — the
    # red/amber dot on the level-1 cards.
    for _cat in grocery_cats.get("categories", []):
        _exp = _cat.get("nearest_expiry")
        _cat["nearest_days_left"] = (
            (datetime.strptime(_exp, "%Y-%m-%d").date()
             - datetime.now().date()).days
            if _exp else None)
    expiring = expiring_groups(db)
    spend = month_spend(db)
    # Waste this month (Overview strip + Groceries tab): "£X + N
    # items with no price" — a missing price never reads as £0 (B17).
    try:
        waste_month = waste_summary(db)
    except sqlite3.Error:
        waste_month = {"month": _today[:7], "events": 0, "value": 0.0,
                       "no_price_count": 0, "display": "£0.00"}
    # Spend by category this month — grouped by category_id joined
    # to the categories table (the free-text category column is gone).
    try:
        cat_spend = [dict(r) for r in db.execute(
            "SELECT COALESCE(c.name, 'Other') AS category, "
            "COALESCE(SUM(t.amount),0) AS spent "
            "FROM transactions t LEFT JOIN categories c "
            "ON c.id = t.category_id "
            "WHERE substr(t.tx_date,1,7) = ? GROUP BY t.category_id "
            "ORDER BY spent DESC",
            (spend["month"],)).fetchall()]
    except sqlite3.Error:
        cat_spend = []
    # The daily calorie target stays BLANK unless Wenura sets one
    # (design §14 decision 1) — it is read here, never invented.
    target = num(get_setting(db, "daily_calorie_target"))
    budget = num(get_setting(db, "monthly_budget"))
    try:
        cat_budgets = json.loads(get_setting(db, "category_budgets") or "{}")
    except json.JSONDecodeError:
        cat_budgets = {}
    bills = [bill_dict(r) for r in db.execute(
        "SELECT * FROM bills ORDER BY due_day").fetchall()]
    # Agents roster + activity feed + crew conversation + task inbox +
    # gauges. A DB that hasn't had migration 002/004 applied yet has no
    # agent tables — degrade to empty lists / zero stats instead of
    # breaking the whole page (the API endpoints still need the tables).
    hub = hub_data(db)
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
    # Denominator for the balances allocation bar — the sum of the
    # absolute values, so a negative account does not skew the slices.
    # (accounts / account_by_id / accounts_total were loaded above,
    # before the transaction list, so the "Paid from" labels derive
    # from account_id.)
    alloc_total = allocation_total(accounts)
    budgets_sum = budget_summary(db)
    # period label, e.g. "30 Nov – 27 Dec 2026 (salary 28th)"
    try:
        _ps = datetime.strptime(budgets_sum["period_start"], "%Y-%m-%d")
        _pe = datetime.strptime(budgets_sum["period_end"], "%Y-%m-%d")
        # The first period actually started when the budgets were
        # created (30 Nov 2026), not on the anchor day (28 Nov) — the
        # budgets did not exist on 28–29 Nov. The seed stores that
        # true creation date in budgets.created_at, so the label's
        # start is the later of the anchor start and the earliest
        # budget creation date; later periods start on the anchor day.
        try:
            _created = db.execute(
                "SELECT MIN(DATE(created_at)) FROM budgets"
            ).fetchone()[0]
        except sqlite3.Error:
            _created = None
        if _created:
            _first = datetime.strptime(_created, "%Y-%m-%d")
            if _first > _ps:
                _ps = _first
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
    # ---- v11 context: groceries levels, foods library, monthly ----
    # Groceries tab levels (design §7): ?gcat=<category id> is level
    # 2 (products in one category), ?gprod=<product id> is level 3
    # (one product: batches grouped by expiry + events + prices).
    groc_cat_id = as_int(request.args.get("gcat"))
    groc_prod_id = as_int(request.args.get("gprod"))
    groc_category = None
    groc_products = []
    groc_product = None
    groc_batch_groups = []
    groc_batch_events = {}
    waste_reasons = []
    try:
        waste_reasons = [dict(r) for r in db.execute(
            "SELECT * FROM waste_reasons WHERE is_active = 1 "
            "ORDER BY id").fetchall()]
    except sqlite3.Error:
        waste_reasons = []
    try:
        if groc_prod_id:
            _prow = db.execute(
                "SELECT * FROM products WHERE id = ?",
                (groc_prod_id,)).fetchone()
            if _prow is not None:
                groc_product = product_dict(db, _prow)
                if groc_product.get("category_id"):
                    _crow = db.execute(
                        "SELECT * FROM categories WHERE id = ?",
                        (groc_product["category_id"],)).fetchone()
                    if _crow is not None:
                        groc_category = dict(_crow)
                groc_batch_groups = product_batches_grouped(
                    db, groc_prod_id)
                for _grp in groc_batch_groups:
                    for _b in _grp["batches"]:
                        groc_batch_events[_b["id"]] = batch_events(
                            db, _b["id"])
        elif groc_cat_id:
            _crow = db.execute(
                "SELECT * FROM categories WHERE id = ?",
                (groc_cat_id,)).fetchone()
            if _crow is not None:
                groc_category = dict(_crow)
                for _prow in db.execute(
                        "SELECT * FROM products WHERE category_id = ? "
                        "ORDER BY name", (groc_cat_id,)).fetchall():
                    _pd = product_dict(db, _prow)
                    _exp = _pd.get("nearest_expiry")
                    _pd["nearest_days_left"] = (
                        (datetime.strptime(_exp, "%Y-%m-%d").date()
                         - datetime.now().date()).days
                        if _exp else None)
                    groc_products.append(_pd)
    except sqlite3.Error:
        groc_category, groc_products = None, []
        groc_product, groc_batch_groups = None, []
    # Calories tab: one-tap starting points (saved configs, recipes,
    # foods) + the Foods library section.
    try:
        foods = [food_dict(db, r) for r in db.execute(
            "SELECT * FROM foods WHERE is_active = 1 "
            "ORDER BY name").fetchall()]
    except sqlite3.Error:
        foods = []
    try:
        saved_configs = [config_dict(db, r) for r in db.execute(
            "SELECT * FROM saved_configs WHERE is_active = 1 "
            "ORDER BY name").fetchall()]
    except sqlite3.Error:
        saved_configs = []
    try:
        recipes = [recipe_dict(db, r) for r in db.execute(
            "SELECT * FROM recipes ORDER BY name").fetchall()]
    except sqlite3.Error:
        recipes = []
    # Shops / categories for tap-through links on the Finance tab.
    try:
        shops_list = [dict(r) for r in db.execute(
            "SELECT * FROM shops ORDER BY name").fetchall()]
    except sqlite3.Error:
        shops_list = []
    try:
        products_list = [dict(r) for r in db.execute(
            "SELECT * FROM products ORDER BY name").fetchall()]
    except sqlite3.Error:
        products_list = []
    try:
        categories_list = [dict(r) for r in db.execute(
            "SELECT * FROM categories ORDER BY kind, name").fetchall()]
    except sqlite3.Error:
        categories_list = []
    # Monthly page (design §2/§13): all four sections computed live
    # from GET /api/monthly's service — no stored aggregates.
    try:
        monthly = monthly_report(db, work_month)
    except sqlite3.Error:
        monthly = None
    # Ask-for-a-view (design §12b part c): a question in ?ask= is
    # answered with a built component, server-side.
    ask_q = (request.args.get("ask") or "").strip()
    ask_result = _answer_question(db, ask_q, work_month) if ask_q else None
    # Duplicate-log / deduction banners after a one-tap log.
    dup_config = as_int(request.args.get("dup_config"))
    dup_recipe = as_int(request.args.get("dup_recipe"))
    dup_time = request.args.get("dup_time") or ""
    logged_recipe = as_int(request.args.get("logged_recipe"))
    deduction_offer = []
    if logged_recipe:
        try:
            deduction_offer = suggest_deduction(db, logged_recipe, 1)
        except sqlite3.Error:
            deduction_offer = []
    # Adaptive Overview ordering (design §12b part b): what needs
    # acting on first. Expiring/expired stock outranks everything;
    # then today's food, then money, then bills.
    _urgent = (len(expiring.get("expired", []))
               + len(expiring.get("today", []))
               + len(expiring.get("tomorrow", [])))
    ov_order = {"expiring": 1 if _urgent else 4,
                "calories": 2 if cal_today else 5,
                "money": 3,
                "bills": 6}
    return render_template(
        "dashboard.html",
        tab=request.args.get("tab", "overview"),
        days=days, latest=latest, grouped=grouped,
        cal_today=cal_today, cal_month=cal_month,
        cal_overview=cal_overview,
        entries=[dict(e) for e in entries],
        transactions=tx_list, tx_by_id=tx_by_id, linked=linked,
        payment_methods=payment_methods,
        groceries_by_purchase=groceries_by_purchase,
        groceries=groceries, expiring=expiring,
        grocery_cats=grocery_cats, grocery_recent=grocery_recent,
        groc_category=groc_category, groc_products=groc_products,
        groc_product=groc_product, groc_batch_groups=groc_batch_groups,
        groc_batch_events=groc_batch_events,
        waste_reasons=waste_reasons, waste_month=waste_month,
        foods=foods, saved_configs=saved_configs, recipes=recipes,
        shops_list=shops_list, categories_list=categories_list,
        products_list=products_list,
        monthly=monthly, ask_result=ask_result, ask_q=ask_q,
        dup_config=dup_config, dup_recipe=dup_recipe, dup_time=dup_time,
        deduction_offer=deduction_offer, ov_order=ov_order,
        work_days=work_days, payslips=payslips, work_summary=work_sum,
        work_month=work_month, contract_hours=contract,
        this_week=this_week, upcoming_days=upcoming_days,
        upcoming_covered=upcoming_covered, work_statuses=config.WORK_STATUSES,
        agents=agents, agent_events=agent_events, agent_icons=AGENT_ICONS,
        agent_connectors=AGENT_CONNECTORS,
        agent_messages=agent_messages, agent_tasks=agent_tasks,
        agent_stats=agent_stats,
        agent_positions=agent_positions, agent_edges=agent_edges,
        queue_items=queue_items, upload_kinds=config.UPLOAD_KINDS,
        queue_statuses=config.UPLOAD_STATUSES,
        today=datetime.now().strftime("%Y-%m-%d"),
        spend=spend, target=target, budget=budget, spend_days=spend_days,
        cat_budgets=cat_budgets, cat_spend=cat_spend, bills=bills,
        cal_fields=CAL_FIELDS, tx_categories=config.TX_CATEGORIES,
        grocery_statuses=config.GROCERY_STATUSES,
        grocery_storage=config.GROCERY_STORAGE,
        accounts=accounts, account_by_id=account_by_id,
        accounts_total=accounts_total, alloc_total=alloc_total,
        budgets_sum=budgets_sum,
        period_label=period_label, transfers=transfers,
        account_types=config.ACCOUNT_TYPES,
        account_type_labels=ACCOUNT_TYPE_LABELS,
        fmt_num=fmt_num, fmt_money=fmt_money,
    )


@app.route("/hub-fragment")
@login_required
def hub_fragment():
    """Agents hub as a server-rendered HTML fragment (roadmap item 6).

    HTMX proof surface: the Agents tab polls this every 10s
    (hx-trigger="every 10s" on #hub-live) instead of the hand-rolled
    JS poller that fetched /api/hub. It renders the SAME partial the
    dashboard page includes (tabs/_hub_live.html) from the SAME
    hub_data() bundle, so the fragment can never drift from the page.
    The JSON /api/hub endpoint is untouched — other clients keep
    using it. Session auth only (login_required), GET only.
    """
    db = get_db()
    hub = hub_data(db)
    return render_template(
        "tabs/_hub_live.html",
        agents=hub["agents"], agent_events=hub["agent_events"],
        agent_messages=hub["agent_messages"],
        agent_stats=hub["agent_stats"],
        agent_positions=hub["agent_positions"],
        agent_edges=hub["agent_edges"],
        agent_icons=AGENT_ICONS, agent_connectors=AGENT_CONNECTORS,
    )


@app.route("/calories/add", methods=["POST"])
@login_required
def calories_add():
    db = get_db()
    entry = entry_from_input(request.form, lambda d, k: d.get(k))
    missing = [f for f in config.CAL_REQUIRED if not entry.get(f)]
    if missing:
        return copy.ERR_MISSING_FIELDS.format(fields=", ".join(missing)), 400
    if not purchase_exists(db, entry.get("purchase_id")):
        return copy.ERR_LINKED_PURCHASE_NOT_FOUND, 400
    # Library links (v11): validated the same way as the API — a
    # link to a row that does not exist is a 400, not a silent NULL.
    links = {}
    for key, table, err in (
            ("food_id", "foods", copy.ERR_FOOD_NOT_FOUND),
            ("config_id", "saved_configs", copy.ERR_CONFIG_NOT_FOUND),
            ("recipe_id", "recipes", copy.ERR_RECIPE_NOT_FOUND)):
        value = as_int(request.form.get(key))
        if value is not None:
            if db.execute(f"SELECT 1 FROM {table} WHERE id = ?",
                          (value,)).fetchone() is None:
                return err + ".", 400
            links[key] = value
    cols = [k for k, _l, _t in CAL_FIELDS] + list(links)
    db.execute(
        f"INSERT INTO calorie_entries ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [entry[c] for c in cols[:len(CAL_FIELDS)]] + [links[c] for c in links],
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
        return copy.ERR_ENTRY_NOT_FOUND, 404
    txs = db.execute(
        f"SELECT * FROM transactions ORDER BY tx_date DESC, id DESC LIMIT {TX_LIST_LIMIT}"
    ).fetchall()
    if request.method == "POST":
        entry = entry_from_input(request.form, lambda d, k: d.get(k))
        missing = [f for f in config.CAL_REQUIRED if not entry.get(f)]
        if missing:
            return copy.ERR_MISSING_FIELDS.format(fields=", ".join(missing)), 400
        if not purchase_exists(db, entry.get("purchase_id")):
            return copy.ERR_LINKED_PURCHASE_NOT_FOUND, 400
        links = {}
        for key, table, err in (
                ("food_id", "foods", copy.ERR_FOOD_NOT_FOUND),
                ("config_id", "saved_configs", copy.ERR_CONFIG_NOT_FOUND),
                ("recipe_id", "recipes", copy.ERR_RECIPE_NOT_FOUND)):
            value = as_int(request.form.get(key))
            if value is not None:
                if db.execute(f"SELECT 1 FROM {table} WHERE id = ?",
                              (value,)).fetchone() is None:
                    return err + ".", 400
                links[key] = value
        cols = [k for k, _l, _t in CAL_FIELDS] + list(links)
        db.execute(
            f"UPDATE calorie_entries SET {', '.join(c + ' = ?' for c in cols)} "
            f"WHERE id = ?",
            [entry[c] for c in cols[:len(CAL_FIELDS)]]
            + [links[c] for c in links] + [entry_id],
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


@app.route("/calories/log-config/<int:config_id>", methods=["POST"])
@login_required
def calories_log_config(config_id):
    """One-tap re-log from a saved config: pick it, set the time,
    done. The numbers are snapshotted from the config; money stays
    separate — no transaction is created. A config already logged
    today asks first (confirm, don't block)."""
    db = get_db()
    entry_date = ((request.form.get("entry_date") or "").strip()
                  or datetime.now().strftime("%Y-%m-%d"))
    time_eaten = (request.form.get("time_eaten") or "").strip() or None
    qty = num(request.form.get("qty")) or 1
    confirm = request.form.get("confirm") == "1"
    try:
        out = log_from_config(db, config_id, entry_date,
                              time_eaten=time_eaten, qty=qty,
                              confirm_duplicate=confirm)
    except LookupError:
        return copy.ERR_CONFIG_NOT_FOUND, 404
    except ValueError as e:
        return str(e) + ".", 400
    if not out["created"]:
        return redirect(url_for(
            "dashboard", tab="calories", dup_config=config_id,
            dup_time=out["already_logged"]["time"] or ""))
    return redirect(url_for("dashboard", tab="calories"))


@app.route("/calories/log-recipe/<int:recipe_id>", methods=["POST"])
@login_required
def calories_log_recipe(recipe_id):
    """One-tap log from a recipe (estimated numbers, qty x
    per-serving). Stock is never touched here — the redirect shows
    the deduction offer (suggest, don't apply) for Wenura to confirm
    or ignore."""
    db = get_db()
    entry_date = ((request.form.get("entry_date") or "").strip()
                  or datetime.now().strftime("%Y-%m-%d"))
    time_eaten = (request.form.get("time_eaten") or "").strip() or None
    qty = num(request.form.get("qty")) or 1
    confirm = request.form.get("confirm") == "1"
    try:
        out = log_from_recipe(db, recipe_id, entry_date,
                              time_eaten=time_eaten, qty=qty,
                              confirm_duplicate=confirm)
    except LookupError:
        return copy.ERR_RECIPE_NOT_FOUND, 404
    except ValueError as e:
        return str(e) + ".", 400
    if not out["created"]:
        return redirect(url_for(
            "dashboard", tab="calories", dup_recipe=recipe_id,
            dup_time=out["already_logged"]["time"] or ""))
    return redirect(url_for("dashboard", tab="calories",
                            logged_recipe=recipe_id))


@app.route("/calories/log-food/<int:food_id>", methods=["POST"])
@login_required
def calories_log_food(food_id):
    """Log from the Foods library: per-serving numbers x qty when the
    food publishes them, else per-100 g x grams. The entry keeps its
    own snapshot; the library is never rewritten by a log."""
    db = get_db()
    row = db.execute("SELECT * FROM foods WHERE id = ?",
                     (food_id,)).fetchone()
    if row is None:
        return copy.ERR_FOOD_NOT_FOUND, 404
    food = food_dict(db, row)
    entry_date = ((request.form.get("entry_date") or "").strip()
                  or datetime.now().strftime("%Y-%m-%d"))
    time_eaten = (request.form.get("time_eaten") or "").strip() or None
    qty = num(request.form.get("qty")) or 1
    grams = num(request.form.get("grams"))
    per = food.get("kcal_per_serving")
    kcal = None
    macros = {}
    if per is not None:
        kcal = per * qty
        for key, col in (("protein_g", "protein_per_serving"),
                         ("carbs_g", "carbs_per_serving"),
                         ("sugars_g", "sugars_per_serving"),
                         ("fat_g", "fat_per_serving"),
                         ("saturated_fat_g", "saturated_fat_per_serving"),
                         ("fibre_g", "fibre_per_serving"),
                         ("sodium_mg", "sodium_per_serving")):
            v = food.get(col)
            macros[key] = v * qty if v is not None else None
    elif food.get("kcal_per_100g") is not None and grams:
        factor = grams / 100.0
        kcal = food["kcal_per_100g"] * factor
        for key, col in (("protein_g", "protein_per_100g"),
                         ("carbs_g", "carbs_per_100g"),
                         ("sugars_g", "sugars_per_100g"),
                         ("fat_g", "fat_per_100g"),
                         ("saturated_fat_g", "saturated_fat_per_100g"),
                         ("fibre_g", "fibre_per_100g"),
                         ("sodium_mg", "sodium_per_100g")):
            v = food.get(col)
            macros[key] = v * factor if v is not None else None
    entry = {
        "entry_date": entry_date, "time_eaten": time_eaten,
        "item": food["name"], "qty": qty, "kcal": kcal,
        "brand": food.get("brand"),
        "food_id": food_id, "entry_source": "food",
        "data_confidence": food.get("confidence"),
        "nutrition_source": food.get("nutrition_source"),
        "allergens": food.get("allergens"),
    }
    entry.update(macros)
    # B21 floor: warn (in the redirect) when kcal differs from the
    # linked per-serving x qty — the log still goes in; the warning
    # is the question, not a block.
    warn = validate_entry_kcal(kcal, per, qty) if per is not None else None
    cols = [k for k, _l, _t in CAL_FIELDS] + ["food_id"]
    full = entry_from_input(entry, lambda d, k: d.get(k))
    db.execute(
        f"INSERT INTO calorie_entries ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [full[c] for c in cols[:-1]] + [food_id],
    )
    db.commit()
    if warn:
        return redirect(url_for("dashboard", tab="calories",
                                kcal_warn="1"))
    return redirect(url_for("dashboard", tab="calories"))


@app.route("/transactions/add", methods=["POST"])
@login_required
def transactions_add():
    """Add a payment. The category is the name from the form, resolved
    to a transaction-kind category_id by add_transaction (the
    free-text category column is gone); the shop is resolved the same
    way from a shop name when one is given. The legacy TEXT account
    label is accepted and ignored — the paying account is account_id
    only (audit R7). A money-moving row with no account is a 400 from
    add_transaction, not a silent £0."""
    db = get_db()
    merchant = (request.form.get("merchant") or "").strip()
    amount = num(request.form.get("amount"))
    tx_date = (request.form.get("tx_date") or "").strip() or datetime.now().strftime("%Y-%m-%d")
    shop_id = as_int(request.form.get("shop_id"))
    shop_name = (request.form.get("shop") or "").strip() or None
    if shop_id is None and shop_name:
        from ..services.groceries import resolve_shop
        shop_id, _m, _s = resolve_shop(db, shop_name)
    kind = (request.form.get("kind") or "").strip().lower() or None
    try:
        add_transaction(db, merchant, amount, tx_date,
                        (request.form.get("category") or "Other").strip(),
                        None,
                        as_int(request.form.get("account_id")),
                        (request.form.get("note") or "").strip() or None,
                        payment_method=(request.form.get("payment_method")
                                        or "").strip() or None,
                        payment_path=(request.form.get("payment_path")
                                      or "").strip() or None,
                        reward_rate=num(request.form.get("reward_rate")),
                        shop_id=shop_id, kind=kind)
    except ValueError as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/transactions/<int:tx_id>/delete", methods=["POST"])
@login_required
def transactions_delete(tx_id):
    # One implementation of the refund rule: delete_transaction gives
    # the money back to the account that paid, or plain-deletes an
    # account-less / £0 row. Do not inline the UPDATE again here.
    db = get_db()
    try:
        delete_transaction(db, tx_id)
    except LookupError:
        return copy.ERR_TRANSACTION_NOT_FOUND, 404
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/transactions/<int:tx_id>", methods=["POST"])
@login_required
def transactions_save(tx_id):
    """Edit one transaction (per-row edit panel on the Finance tab).

    Amount / account changes go through update_transaction, which
    refunds the old deduction and applies the new one, so balances
    stay in step.
    """
    db = get_db()
    fields = {
        "merchant": (request.form.get("merchant") or "").strip(),
        "amount": num(request.form.get("amount")),
        "account_id": as_int(request.form.get("account_id")),
        "payment_method": (request.form.get("payment_method") or "").strip() or None,
        "payment_path": (request.form.get("payment_path") or "").strip() or None,
        "reward_rate": num(request.form.get("reward_rate")),
        "note": (request.form.get("note") or "").strip() or None,
    }
    tx_date = (request.form.get("tx_date") or "").strip()
    if tx_date:
        fields["tx_date"] = tx_date
    category = (request.form.get("category") or "").strip()
    if category:
        fields["category"] = category
    shop_id = as_int(request.form.get("shop_id"))
    if shop_id is not None:
        fields["shop_id"] = shop_id
    kind = (request.form.get("kind") or "").strip().lower()
    if kind in ("spend", "refund"):
        fields["kind"] = kind
    try:
        update_transaction(db, tx_id, fields)
    except LookupError:
        return copy.ERR_TRANSACTION_NOT_FOUND, 404
    except ValueError as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/transfers/add", methods=["POST"])
@login_required
def transfers_add():
    db = get_db()
    try:
        # create_transfer returns (row, warning); the warning says
        # when the transfer took an account below zero. The web form
        # has no flash channel, so it is not shown here — the API
        # returns it, and the negative balance is visible on the tab.
        _row, _warning = create_transfer(db,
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
    """Add a batch (v11): the product is resolved search-then-create
    by name, the shop through aliases or created on an exact typed
    name. Accepts the new shape (product_id / product_name, shop_id /
    shop_name, qty_bought, price_per_unit) and the legacy shape
    FRIDAY/the old form posts (name, quantity, store, price) — both
    resolve to the same batch. A past expiry date warns, it does not
    block (audit B22)."""
    db = get_db()
    item = grocery_from_input(request.form, lambda d, k: d.get(k))
    if not item.get("product_id") and not item.get("product_name"):
        return copy.ERR_ITEM_NAME_REQUIRED, 400
    if not purchase_exists(db, item.get("purchase_id")):
        return copy.ERR_LINKED_PURCHASE_NOT_FOUND, 400
    try:
        batch, _warning, _info = create_batch(db, item)
    except (ValueError, LookupError) as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="groceries",
                            gprod=batch["product_id"]))


@app.route("/groceries/<int:batch_id>/use", methods=["POST"])
@login_required
def groceries_use(batch_id):
    """Use some of a batch (audit B5/B16): the unit is part of the
    input label, the form defaults to the contents unit, qty is
    validated against what is left (a plain error, never a silent
    clamp), and the redirect lands on the product with the resulting
    remaining visible."""
    db = get_db()
    qty = num(request.form.get("qty"))
    unit = (request.form.get("unit") or "").strip() or None
    try:
        _event, after = use_some(
            db, batch_id, qty, unit,
            event_date=(request.form.get("event_date") or "").strip()
            or None)
    except LookupError:
        return copy.ERR_ITEM_NOT_FOUND, 404
    except ValueError as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="groceries",
                            gprod=after["product_id"]))


@app.route("/groceries/<int:batch_id>/use-all", methods=["POST"])
@login_required
def groceries_use_all(batch_id):
    """Mark all used: one event for everything left, in the batch unit."""
    db = get_db()
    try:
        _event, after = mark_all_used(db, batch_id)
    except LookupError:
        return copy.ERR_ITEM_NOT_FOUND, 404
    except ValueError as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="groceries",
                            gprod=after["product_id"]))


@app.route("/groceries/<int:batch_id>/throw-away", methods=["POST"])
@login_required
def groceries_throw_away(batch_id):
    """Expired / throw away: asks WHY (waste_reasons list) with an
    optional note, then writes one `wasted` event for everything
    left. The money link stays; the waste shows up in the monthly
    waste total."""
    db = get_db()
    reason_id = as_int(request.form.get("reason_id"))
    reason_note = (request.form.get("reason_note") or "").strip() or None
    try:
        _event, after = throw_away(db, batch_id, reason_id=reason_id,
                                   reason_note=reason_note)
    except LookupError:
        return copy.ERR_ITEM_NOT_FOUND, 404
    except ValueError as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="groceries",
                            gprod=after["product_id"]))


@app.route("/groceries/<int:batch_id>/status", methods=["POST"])
@login_required
def groceries_set_status(batch_id):
    """Compatibility shim for the old status form: used -> mark all
    used, expired -> throw away with the default reason. New UI posts
    to /use, /use-all and /throw-away directly."""
    db = get_db()
    status = (request.form.get("status") or "").strip().lower()
    if status not in config.GROCERY_STATUSES:
        return copy.ERR_INVALID_STATUS, 400
    try:
        if status == "used":
            _event, after = mark_all_used(db, batch_id)
        elif status == "expired":
            _event, after = throw_away(db, batch_id)
        else:
            return copy.ERR_INVALID_STATUS, 400
    except LookupError:
        return copy.ERR_ITEM_NOT_FOUND, 404
    except ValueError as e:
        return str(e) + ".", 400
    return redirect(url_for("dashboard", tab="groceries",
                            gprod=after["product_id"]))


@app.route("/groceries/<int:batch_id>/delete", methods=["POST"])
@login_required
def groceries_delete(batch_id):
    """Delete a batch — only when it has no stock events (deleting
    one would erase its history). Use "throw away" for a batch that
    was used or wasted."""
    db = get_db()
    row = db.execute("SELECT * FROM grocery_batches WHERE id = ?",
                     (batch_id,)).fetchone()
    if row is None:
        return copy.ERR_ITEM_NOT_FOUND, 404
    events = db.execute(
        "SELECT COUNT(*) c FROM grocery_events WHERE batch_id = ?",
        (batch_id,)).fetchone()["c"]
    if events:
        return copy.ERR_BATCH_HAS_EVENTS + ".", 400
    db.execute("DELETE FROM grocery_batches WHERE id = ?", (batch_id,))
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
        return copy.ERR_LINKED_PURCHASE_NOT_FOUND, 400
    # weekday is computed from the date (audit R6) — it is never
    # stored, so it is not in the INSERT.
    cols = ["work_date", "start_time", "end_time",
            "break_minutes", "work_minutes", "transport_status",
            "ticket_ref", "purchase_id", "notes"]
    try:
        db.execute(
            f"INSERT INTO work_days ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [day[c] for c in cols],
        )
    except sqlite3.IntegrityError:
        return copy.ERR_WORK_DAY_EXISTS, 400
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
        return copy.ERR_WORK_DAY_NOT_FOUND, 404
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
        return copy.ERR_LINKED_PURCHASE_NOT_FOUND, 400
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
        return copy.ERR_WORK_DAY_NOT_FOUND, 404
    txs = db.execute(
        f"SELECT * FROM transactions ORDER BY tx_date DESC, id DESC LIMIT {TX_LIST_LIMIT}"
    ).fetchall()
    return render_template("edit_workday.html", day=work_day_dict(row),
                           transactions=txs, work_statuses=config.WORK_STATUSES,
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
        return copy.ERR_PAY_MONTH_REQUIRED, 400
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
        return copy.ERR_PAYSLIP_EXISTS, 400
    db.commit()
    return redirect(url_for("dashboard", tab="work"))


@app.route("/payslips/<int:slip_id>", methods=["POST"])
@login_required
def payslips_save(slip_id):
    db = get_db()
    row = db.execute("SELECT * FROM payslips WHERE id = ?",
                     (slip_id,)).fetchone()
    if row is None:
        return copy.ERR_PAYSLIP_NOT_FOUND, 404
    merged = dict(row)
    for key in ("pay_month", "pay_date", "gross_pay", "tax",
                "national_insurance", "pension", "other_deductions",
                "net_pay", "hours_paid", "notes"):
        if key in request.form:
            merged[key] = request.form.get(key)
    slip = payslip_from_input(merged, lambda d, k: d.get(k))
    if not slip.get("pay_month"):
        return copy.ERR_PAY_MONTH_REQUIRED, 400
    dup = db.execute(
        "SELECT 1 FROM payslips WHERE pay_month = ? AND id != ?",
        (slip["pay_month"], slip_id)).fetchone()
    if dup:
        return copy.ERR_PAYSLIP_EXISTS, 400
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
        return copy.ERR_PAYSLIP_NOT_FOUND, 404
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
    for cat in config.TX_CATEGORIES:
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
    """Edit a daily budget's target + notes (edit panel in the Finance
    settings). Only the daily target and notes change here — the pot, the
    categories and the period are managed by the budget itself."""
    db = get_db()
    row = db.execute("SELECT * FROM budgets WHERE id = ?",
                     (budget_id,)).fetchone()
    if row is None:
        return copy.ERR_BUDGET_NOT_FOUND, 404
    merged = dict(row)
    for key in ("daily_target", "notes"):
        if key in request.form:
            merged[key] = request.form.get(key)
    budget = budget_from_input(merged, lambda d, k: d.get(k))
    if not budget.get("name"):
        return copy.ERR_BUDGET_NAME_REQUIRED, 400
    db.execute("UPDATE budgets SET daily_target = ?, notes = ? WHERE id = ?",
               (budget["daily_target"], budget["notes"], budget_id))
    db.commit()
    return redirect(url_for("dashboard", tab="finance"))


@app.route("/bills/add", methods=["POST"])
@login_required
def bills_add():
    """Add a bill from the Bills section (same validation as the API —
    name required, due_day 1-31, duplicate name rejected)."""
    db = get_db()
    try:
        bill = bill_from_input(request.form, lambda d, k: d.get(k))
    except ValueError as e:
        return str(e) + ".", 400
    if not bill.get("name"):
        return copy.ERR_NAME_REQUIRED + ".", 400
    dup = db.execute("SELECT 1 FROM bills WHERE name = ?",
                     (bill["name"],)).fetchone()
    if dup:
        return copy.ERR_BILL_NAME_EXISTS + ".", 400
    cols = ["name", "payee", "due_day", "amount", "payment_method",
            "notes"]
    try:
        db.execute(
            f"INSERT INTO bills ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [bill[c] for c in cols])
    except sqlite3.Error:
        # Pre-migration-008 DB has no payment_method column.
        db.execute(
            "INSERT INTO bills (name, payee, due_day, amount, notes) "
            "VALUES (?,?,?,?,?)",
            (bill["name"], bill["payee"], bill["due_day"],
             bill["amount"], bill["notes"]))
    db.commit()
    return redirect(url_for("dashboard", tab=request.args.get("tab", "finance")))


@app.route("/bills/<int:bill_id>", methods=["POST"])
@login_required
def bills_save(bill_id):
    """Edit a bill from its card (all fields — name, payee, due day,
    amount, how paid, notes). Same validation as the API."""
    db = get_db()
    row = db.execute("SELECT * FROM bills WHERE id = ?",
                     (bill_id,)).fetchone()
    if row is None:
        return copy.ERR_BILL_NOT_FOUND, 404
    merged = bill_dict(row)
    for key in ("name", "payee", "due_day", "amount", "payment_method",
                "notes"):
        if key in request.form:
            merged[key] = request.form.get(key)
    try:
        bill = bill_from_input(merged, lambda d, k: d.get(k))
    except ValueError as e:
        return str(e) + ".", 400
    if not bill.get("name"):
        return copy.ERR_NAME_REQUIRED + ".", 400
    dup = db.execute("SELECT 1 FROM bills WHERE name = ? AND id != ?",
                     (bill["name"], bill_id)).fetchone()
    if dup:
        return copy.ERR_BILL_NAME_EXISTS + ".", 400
    cols = ["name", "payee", "due_day", "amount", "payment_method",
            "notes"]
    try:
        db.execute(
            f"UPDATE bills SET {', '.join(c + ' = ?' for c in cols)} "
            f"WHERE id = ?",
            [bill[c] for c in cols] + [bill_id])
    except sqlite3.Error:
        db.execute(
            "UPDATE bills SET name = ?, payee = ?, due_day = ?, "
            "amount = ?, notes = ? WHERE id = ?",
            (bill["name"], bill["payee"], bill["due_day"],
             bill["amount"], bill["notes"], bill_id))
    db.commit()
    return redirect(url_for("dashboard", tab=request.args.get("tab", "finance")))


@app.route("/bills/<int:bill_id>/delete", methods=["POST"])
@login_required
def bills_delete(bill_id):
    db = get_db()
    cur = db.execute("DELETE FROM bills WHERE id = ?", (bill_id,))
    if cur.rowcount == 0:
        return copy.ERR_BILL_NOT_FOUND, 404
    db.commit()
    return redirect(url_for("dashboard", tab=request.args.get("tab", "finance")))


# ------------------------------------------------------------------ library
# Schema-driven generic screens (design §12b part a): ONE renderer
# builds list/detail/edit screens from a table definition (columns,
# labels, FK display names, enums), so a new table gets working
# screens with no new UI code. The renderer reuses the existing
# theme and copy.py strings. The hand-made tabs are NOT rebuilt with
# it — these screens are for the lookup/reference tables only.
# Column kinds: text, number, textarea, select (options), checkbox,
# fk (a select over another table's rows, with an optional kind filter).

from ..services.configs import create_config, create_recipe, update_config, update_recipe  # noqa: E402
from ..services.foods import create_food, delete_food  # noqa: E402
from ..services.groceries import (  # noqa: E402
    create_product,
    delete_category,
    delete_shop,
)

LIBRARY_TABLES = {
    "shops": {
        "title": "Shops", "singular": "Shop",
        "columns": [
            ("name", "Name", "text", {"required": True}),
            ("kind", "Kind", "select",
             {"options": SHOP_KINDS}),
            ("notes", "Notes", "textarea", {}),
            ("is_active", "Active", "checkbox", {}),
        ],
        "list_columns": ["name", "kind", "notes"],
        "create": "sql", "update": "sql", "delete": "shop",
    },
    "categories": {
        "title": "Categories", "singular": "Category",
        "columns": [
            ("name", "Name", "text", {"required": True}),
            ("kind", "Kind", "select",
             {"options": CATEGORY_KINDS}),
            ("colour", "Colour", "text", {}),
            ("is_active", "Active", "checkbox", {}),
        ],
        "list_columns": ["name", "kind", "colour"],
        "create": "sql", "update": "sql", "delete": "category",
    },
    "products": {
        "title": "Products", "singular": "Product",
        "columns": [
            ("name", "Name", "text", {"required": True}),
            ("brand", "Brand", "text", {}),
            ("category_id", "Category", "fk",
             {"table": "categories", "kind": "grocery"}),
            ("food_id", "Food", "fk", {"table": "foods"}),
            ("barcode", "Barcode", "text", {}),
            ("default_unit", "Default unit", "select",
             {"options": list(config.UNITS)}),
            ("pack_contents_qty", "Pack contents qty", "number", {}),
            ("pack_contents_unit", "Pack contents unit", "text", {}),
            ("notes", "Notes", "textarea", {}),
        ],
        "list_columns": ["name", "brand", "category_id", "barcode"],
        "create": "product", "update": "sql", "delete": "product",
    },
    "waste_reasons": {
        "title": "Waste reasons", "singular": "Waste reason",
        "columns": [
            ("label", "Reason", "text", {"required": True}),
            ("is_active", "Active", "checkbox", {}),
        ],
        "list_columns": ["label"],
        "create": "sql", "update": "sql", "delete": "sql",
    },
    "foods": {
        "title": "Foods", "singular": "Food",
        "columns": [
            ("name", "Name", "text", {"required": True}),
            ("brand", "Brand", "text", {}),
            ("category_id", "Category", "fk",
             {"table": "categories", "kind": "food"}),
            ("barcode", "Barcode", "text", {}),
            ("serving_qty", "Serving qty", "number", {}),
            ("serving_unit", "Serving unit", "text", {}),
            ("kcal_per_100g", "kcal / 100 g", "number", {}),
            ("protein_per_100g", "Protein / 100 g", "number", {}),
            ("carbs_per_100g", "Carbs / 100 g", "number", {}),
            ("sugars_per_100g", "Sugars / 100 g", "number", {}),
            ("fat_per_100g", "Fat / 100 g", "number", {}),
            ("saturated_fat_per_100g", "Sat. fat / 100 g", "number", {}),
            ("fibre_per_100g", "Fibre / 100 g", "number", {}),
            ("sodium_per_100g", "Sodium / 100 g (mg)", "number", {}),
            ("kcal_per_serving", "kcal / serving", "number", {}),
            ("protein_per_serving", "Protein / serving", "number", {}),
            ("carbs_per_serving", "Carbs / serving", "number", {}),
            ("sugars_per_serving", "Sugars / serving", "number", {}),
            ("fat_per_serving", "Fat / serving", "number", {}),
            ("saturated_fat_per_serving", "Sat. fat / serving",
             "number", {}),
            ("fibre_per_serving", "Fibre / serving", "number", {}),
            ("sodium_per_serving", "Sodium / serving (mg)", "number", {}),
            ("allergens", "Allergens", "text", {}),
            ("confidence", "Confidence", "select",
             {"options": ("verified", "published", "estimated",
                          "unknown")}),
            ("nutrition_source", "Nutrition source", "text", {}),
            ("notes", "Notes", "textarea", {}),
            ("is_active", "Active", "checkbox", {}),
        ],
        "list_columns": ["name", "brand", "kcal_per_serving",
                         "kcal_per_100g", "confidence"],
        "create": "food", "update": "sql", "delete": "food",
    },
    "saved_configs": {
        "title": "Saved configs", "singular": "Saved config",
        "columns": [
            ("name", "Name", "text", {"required": True}),
            ("food_id", "Food", "fk", {"table": "foods"}),
            ("brand", "Brand", "text", {}),
            ("outlet", "Outlet", "text", {}),
            ("size_portion", "Size / portion", "text", {}),
            ("kcal", "Total kcal", "number", {"required": True}),
            ("protein_g", "Protein (g)", "number", {}),
            ("carbs_g", "Carbs (g)", "number", {}),
            ("sugars_g", "Sugars (g)", "number", {}),
            ("fat_g", "Fat (g)", "number", {}),
            ("saturated_fat_g", "Saturated fat (g)", "number", {}),
            ("fibre_g", "Fibre (g)", "number", {}),
            ("sodium_mg", "Sodium (mg)", "number", {}),
            ("allergens", "Allergens", "text", {}),
            ("price_listed", "Price listed (£)", "number", {}),
            ("confidence", "Confidence", "select",
             {"options": ("verified", "published", "estimated")}),
            ("nutrition_source", "Nutrition source", "text", {}),
            ("addons", "Add-ons (one per line)", "textarea", {}),
            ("is_active", "Active", "checkbox", {}),
        ],
        "list_columns": ["name", "outlet", "kcal", "price_listed"],
        "create": "config", "update": "config", "delete": "config",
    },
    "recipes": {
        "title": "Recipes", "singular": "Recipe",
        "columns": [
            ("name", "Name", "text", {"required": True}),
            ("servings", "Servings", "number", {}),
            ("kcal_per_serving", "kcal / serving", "number", {}),
            ("protein_per_serving", "Protein / serving", "number", {}),
            ("carbs_per_serving", "Carbs / serving", "number", {}),
            ("fat_per_serving", "Fat / serving", "number", {}),
            ("confidence", "Confidence", "select",
             {"options": ("verified", "published", "estimated")}),
            ("estimation_note", "How the estimate was reached",
             "textarea", {}),
            ("notes", "Notes", "textarea", {}),
        ],
        "list_columns": ["name", "servings", "kcal_per_serving",
                         "confidence"],
        "create": "recipe", "update": "recipe", "delete": "recipe",
    },
}


def _library_fk_options(db, coldef):
    """(id, label) pairs for an fk column, honouring a kind filter."""
    table = coldef[3]["table"]
    q = f"SELECT id, name FROM {table}"
    params = []
    if coldef[3].get("kind"):
        q += " WHERE kind = ?"
        params.append(coldef[3]["kind"])
    q += " ORDER BY name"
    try:
        return [(r["id"], r["name"]) for r in
                db.execute(q, params).fetchall()]
    except sqlite3.Error:
        return []


def _library_label(db, table, row_id):
    """The display name of one FK row (its `name`, or #id)."""
    if row_id is None:
        return None
    try:
        row = db.execute(f"SELECT name FROM {table} WHERE id = ?",
                         (row_id,)).fetchone()
    except sqlite3.Error:
        return None
    return row["name"] if row else f"#{row_id}"


def _library_rows(db, table):
    """All rows of a library table, with FK display names attached
    as <column>_label (e.g. category_id_label)."""
    table_def = LIBRARY_TABLES[table]
    try:
        rows = [dict(r) for r in db.execute(
            f"SELECT * FROM {table} ORDER BY id").fetchall()]
    except sqlite3.Error:
        return []
    fk_cols = {k: v for k, _l, kind, v in table_def["columns"]
               if kind == "fk"}
    for row in rows:
        for key, coldef in fk_cols.items():
            if row.get(key) is not None:
                row[key + "_label"] = _library_label(
                    db, coldef["table"], row[key])
    return rows


def _library_row(db, table, row_id):
    rows = [r for r in _library_rows(db, table) if r["id"] == row_id]
    if not rows:
        return None
    row = rows[0]
    if table == "saved_configs":
        row["addons"] = "\n".join(
            r["addon_name"] for r in db.execute(
                "SELECT addon_name FROM config_addons WHERE config_id = ? "
                "ORDER BY id", (row_id,)).fetchall())
    return row


def _library_form_values(table_def, form):
    """A submitted generic form -> {column: value}, typed by kind."""
    values = {}
    for key, _label, kind, opts in table_def["columns"]:
        raw = form.get(key)
        if kind == "checkbox":
            values[key] = 1 if raw else 0
        elif kind == "number":
            values[key] = num(raw)
        elif kind == "fk":
            values[key] = as_int(raw)
        elif kind == "select":
            v = (raw or "").strip() or None
            if v is not None and opts.get("options") \
                    and v not in opts["options"]:
                raise ValueError(copy.ERR_INVALID_ENUM.format(
                    what=key, options=", ".join(opts["options"])))
            values[key] = v
        else:
            values[key] = (raw or "").strip() or None
    return values


def _library_create(db, table, form):
    """Create one row through the table's service (or plain SQL for
    the simple tables). Returns the new row id."""
    table_def = LIBRARY_TABLES[table]
    values = _library_form_values(table_def, form)
    mode = table_def["create"]
    if mode == "product":
        product, _created, _c = create_product(db, values)
        return product["id"]
    if mode == "food":
        food, _created = create_food(db, values)
        return food["id"]
    if mode == "config":
        values["addons"] = [a.strip() for a in
                            (values.get("addons") or "").splitlines()
                            if a.strip()] if values.get("addons") else []
        cfg = create_config(db, values)
        return cfg["id"]
    if mode == "recipe":
        recipe = create_recipe(db, values)
        return recipe["id"]
    # Simple tables: name (or label) is required; the rest is a
    # straight INSERT of the whitelisted columns.
    name_key = "name" if "name" in values else "label"
    if not values.get(name_key):
        raise ValueError(copy.ERR_NAME_REQUIRED)
    cols = [k for k, _l, _k, _o in table_def["columns"]]
    cur = db.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [values[c] for c in cols])
    db.commit()
    return cur.lastrowid


def _library_update(db, table, row_id, form):
    """Update one row: service-backed tables go through their
    service (same validation as the API); simple tables get a
    whitelisted UPDATE."""
    table_def = LIBRARY_TABLES[table]
    values = _library_form_values(table_def, form)
    mode = table_def["update"]
    if mode == "config":
        addons = [a.strip() for a in
                  (values.get("addons") or "").splitlines()
                  if a.strip()] if values.get("addons") else []
        fields = dict(values)
        fields["addons"] = addons
        update_config(db, row_id, fields)
        return
    if mode == "recipe":
        update_recipe(db, row_id, values)
        return
    # Plain-SQL tables (shops, categories, products, waste_reasons,
    # foods): validate FKs the same way the API does, then UPDATE.
    for key, _label, kind, opts in table_def["columns"]:
        if kind == "fk" and values.get(key) is not None:
            ftable = opts["table"]
            if opts.get("kind"):
                # Kind-filtered FKs are always categories: check the
                # row exists and is the right kind.
                frow = db.execute(
                    "SELECT kind FROM categories WHERE id = ?",
                    (values[key],)).fetchone()
                if frow is None:
                    raise ValueError(copy.ERR_CATEGORY_NOT_FOUND)
                if frow["kind"] != opts["kind"]:
                    raise ValueError(copy.ERR_CATEGORY_WRONG_KIND.format(
                        kind=opts["kind"]))
            elif db.execute(
                    f"SELECT 1 FROM {ftable} WHERE id = ?",
                    (values[key],)).fetchone() is None:
                raise ValueError(copy.ERR_ITEM_NOT_FOUND)
    if table_def["update"] == "sql":
        name_key = "name" if "name" in values else "label"
        if name_key in values and not values.get(name_key):
            raise ValueError(copy.ERR_NAME_REQUIRED)
        cols = [k for k, _l, _k, _o in table_def["columns"]]
        cur = db.execute(
            f"UPDATE {table} SET {', '.join(c + ' = ?' for c in cols)} "
            f"WHERE id = ?",
            [values[c] for c in cols] + [row_id])
        if cur.rowcount == 0:
            raise LookupError(copy.ERR_ITEM_NOT_FOUND)
        db.commit()


def _library_delete(db, table, row_id):
    """Delete (or retire) one row, with the same guards as the API:
    referenced shops/categories/products/foods/recipes are refused;
    configs are retired, never hard-deleted."""
    mode = LIBRARY_TABLES[table]["delete"]
    if mode == "shop":
        delete_shop(db, row_id)
    elif mode == "category":
        delete_category(db, row_id)
    elif mode == "product":
        refs = db.execute(
            "SELECT COUNT(*) c FROM grocery_batches WHERE product_id = ?",
            (row_id,)).fetchone()["c"]
        refs += db.execute(
            "SELECT COUNT(*) c FROM recipe_ingredients "
            "WHERE product_id = ?", (row_id,)).fetchone()["c"]
        if refs:
            raise ValueError(copy.ERR_PRODUCT_REFERENCED)
        db.execute("DELETE FROM product_barcodes WHERE product_id = ?",
                   (row_id,))
        db.execute("DELETE FROM products WHERE id = ?", (row_id,))
        db.commit()
    elif mode == "food":
        delete_food(db, row_id)
    elif mode == "config":
        db.execute("UPDATE saved_configs SET is_active = 0 WHERE id = ?",
                   (row_id,))
        db.commit()
    elif mode == "recipe":
        refs = db.execute(
            "SELECT COUNT(*) c FROM calorie_entries WHERE recipe_id = ?",
            (row_id,)).fetchone()["c"]
        if refs:
            raise ValueError("recipe is referenced by calorie entries")
        db.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?",
                   (row_id,))
        db.execute("DELETE FROM recipes WHERE id = ?", (row_id,))
        db.commit()
    else:
        cur = db.execute(f"DELETE FROM {table} WHERE id = ?",
                         (row_id,))
        if cur.rowcount == 0:
            raise LookupError(copy.ERR_ITEM_NOT_FOUND)
        db.commit()


@app.route("/library")
@login_required
def library_index():
    db = get_db()
    tables = []
    for key, table_def in LIBRARY_TABLES.items():
        try:
            n = db.execute(
                f"SELECT COUNT(*) c FROM {key}").fetchone()["c"]
        except sqlite3.Error:
            n = 0
        tables.append({"key": key, "title": table_def["title"],
                       "count": n})
    return render_template("library.html", mode="index", tables=tables,
                           table=None, rows=None, row=None,
                           fmt_num=fmt_num, fmt_money=fmt_money)


@app.route("/library/<table>")
@login_required
def library_list(table):
    if table not in LIBRARY_TABLES:
        return copy.ERR_ITEM_NOT_FOUND, 404
    db = get_db()
    table_def = LIBRARY_TABLES[table]
    return render_template(
        "library.html", mode="list", table=table, table_def=table_def,
        rows=_library_rows(db, table), row=None,
        fmt_num=fmt_num, fmt_money=fmt_money)


@app.route("/library/<table>/new")
@login_required
def library_new(table):
    if table not in LIBRARY_TABLES:
        return copy.ERR_ITEM_NOT_FOUND, 404
    db = get_db()
    table_def = LIBRARY_TABLES[table]
    fk_options = {k: _library_fk_options(db, (k, l, kind, opts))
                  for k, l, kind, opts in table_def["columns"]
                  if kind == "fk"}
    return render_template(
        "library.html", mode="new", table=table, table_def=table_def,
        rows=None, row={}, fk_options=fk_options,
        fmt_num=fmt_num, fmt_money=fmt_money)


@app.route("/library/<table>/add", methods=["POST"])
@login_required
def library_add(table):
    if table not in LIBRARY_TABLES:
        return copy.ERR_ITEM_NOT_FOUND, 404
    db = get_db()
    try:
        row_id = _library_create(db, table, request.form)
    except (ValueError, LookupError) as e:
        return str(e) + ".", 400
    return redirect(url_for("library_detail", table=table, row_id=row_id))


@app.route("/library/<table>/<int:row_id>")
@login_required
def library_detail(table, row_id):
    if table not in LIBRARY_TABLES:
        return copy.ERR_ITEM_NOT_FOUND, 404
    db = get_db()
    table_def = LIBRARY_TABLES[table]
    row = _library_row(db, table, row_id)
    if row is None:
        return copy.ERR_ITEM_NOT_FOUND, 404
    fk_options = {k: _library_fk_options(db, (k, l, kind, opts))
                  for k, l, kind, opts in table_def["columns"]
                  if kind == "fk"}
    return render_template(
        "library.html", mode="detail", table=table,
        table_def=table_def, rows=None, row=row, fk_options=fk_options,
        fmt_num=fmt_num, fmt_money=fmt_money)


@app.route("/library/<table>/<int:row_id>/save", methods=["POST"])
@login_required
def library_save(table, row_id):
    if table not in LIBRARY_TABLES:
        return copy.ERR_ITEM_NOT_FOUND, 404
    db = get_db()
    if _library_row(db, table, row_id) is None:
        return copy.ERR_ITEM_NOT_FOUND, 404
    try:
        _library_update(db, table, row_id, request.form)
    except (ValueError, LookupError) as e:
        return str(e) + ".", 400
    return redirect(url_for("library_detail", table=table, row_id=row_id))


@app.route("/library/<table>/<int:row_id>/delete", methods=["POST"])
@login_required
def library_delete(table, row_id):
    if table not in LIBRARY_TABLES:
        return copy.ERR_ITEM_NOT_FOUND, 404
    db = get_db()
    if _library_row(db, table, row_id) is None:
        return copy.ERR_ITEM_NOT_FOUND, 404
    try:
        _library_delete(db, table, row_id)
    except (ValueError, LookupError) as e:
        return str(e) + ".", 400
    return redirect(url_for("library_list", table=table))


@app.route("/uploads/<int:queue_id>/<path:filename>")
@login_required
def serve_upload(queue_id, filename):
    """Serve one uploaded photo (thumbnails on the Uploads tab).

    Only files inside this queue item's own directory are served —
    send_from_directory refuses anything outside it, so a crafted
    filename cannot escape to the rest of the data dir.
    """
    return send_from_directory(os.path.join(config.UPLOAD_DIR, str(queue_id)),
                               filename)


