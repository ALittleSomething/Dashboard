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
)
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
from ..services.groceries import (
    expiring_groups,
    grocery_from_input,
    grocery_with_days,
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
        grouped.setdefault(e["entry_date"], []).append(e)
    txs = db.execute(
        f"SELECT * FROM transactions ORDER BY tx_date DESC, id DESC LIMIT {TX_LIST_LIMIT}"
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
    cat_spend = [dict(r) for r in db.execute(
        "SELECT COALESCE(category,'Other') AS category, COALESCE(SUM(amount),0) AS spent "
        "FROM transactions WHERE substr(tx_date,1,7) = ? GROUP BY category "
        "ORDER BY spent DESC",
        (spend["month"],)).fetchall()]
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
    # Denominator for the balances allocation bar — the sum of the
    # absolute values, so a negative account does not skew the slices.
    alloc_total = allocation_total(accounts)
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
        cal_today=cal_today, cal_month=cal_month,
        cal_overview=cal_overview,
        entries=[dict(e) for e in entries],
        transactions=tx_list, tx_by_id=tx_by_id, linked=linked,
        payment_methods=payment_methods,
        groceries_by_purchase=groceries_by_purchase,
        groceries=groceries, expiring=expiring,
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
    db = get_db()
    item = grocery_from_input(request.form, lambda d, k: d.get(k))
    if not item.get("name"):
        return copy.ERR_ITEM_NAME_REQUIRED, 400
    if not purchase_exists(db, item.get("purchase_id")):
        return copy.ERR_LINKED_PURCHASE_NOT_FOUND, 400
    cols = ["name", "quantity", "unit", "purchase_id", "store", "price",
            "expiry_date", "pack_date", "storage", "status", "notes"]
    try:
        db.execute(
            f"INSERT INTO grocery_items ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [item[c] for c in cols],
        )
    except sqlite3.Error:
        # Pre-migration-009 DB has no pack_date column — insert
        # without it (same fallback shape as the API route).
        cols = [c for c in cols if c != "pack_date"]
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
    if status not in config.GROCERY_STATUSES:
        return copy.ERR_INVALID_STATUS, 400
    cur = db.execute("UPDATE grocery_items SET status = ? WHERE id = ?",
                     (status, item_id))
    if cur.rowcount == 0:
        return copy.ERR_ITEM_NOT_FOUND, 404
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
        return copy.ERR_LINKED_PURCHASE_NOT_FOUND, 400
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


