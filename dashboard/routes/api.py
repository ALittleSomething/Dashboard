#!/usr/bin/env python3
"""JSON API routes (all /api/*). Key auth via X-Api-Key, except the
session-authenticated browser endpoints (uploads, agent tasks, hub).

New endpoints go here, one function per route, thin over the services.
Error strings come from copy.py.
"""
import json
import os
import sqlite3
from datetime import datetime, timedelta

from flask import jsonify, request
from werkzeug.utils import secure_filename

from .. import config, copy
from ..auth import api_auth, api_error, login_required
from ..db import account_exists, get_db, get_setting, purchase_exists
from ..copy import CAL_FIELDS
from ..flask_app import app
from ..services.agents import (
    hub_data,
    prune_agent_events,
    queue_item_dict,
    valid_upload_kind,
)
from ..services.bills import bill_dict, bill_from_input
from ..services.calories import (
    day_summaries,
    entry_from_input,
    month_spend,
    nutrition_overview,
)
from ..services.finance import (
    add_transaction,
    budget_from_input,
    budget_summary,
    create_transfer,
    delete_transaction,
    delete_transfer,
    reconcile_accounts,
    rollover_day,
    transfer_dict,
    update_transaction,
)
from ..services.groceries import (
    expiring_groups,
    grocery_from_input,
    grocery_with_days,
)
from ..services.work import (
    payslip_from_input,
    work_day_dict,
    work_day_from_input,
    work_summary,
)
from ..util import as_int, num, valid_date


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


@app.route("/api/calories/overview", methods=["GET"])
def api_calories_overview():
    """Live nutrition overview: 14-day series, today's macros, week
    stats and logging streak — all computed from calorie_entries."""
    err = api_auth()
    if err:
        return api_error(*err)
    return jsonify(nutrition_overview(get_db()))


@app.route("/api/calories", methods=["POST"])
def api_calories_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    entry = entry_from_input(data, lambda d, k: d.get(k))
    missing = [f for f in config.CAL_REQUIRED if not entry.get(f)]
    if missing:
        return api_error(400, {"error": copy.ERR_MISSING_FIELDS_API.format(fields=", ".join(missing))})
    db = get_db()
    if not purchase_exists(db, entry.get("purchase_id")):
        return api_error(400, {"error": copy.ERR_LINKED_PURCHASE_NOT_FOUND_API})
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


@app.route("/api/calories/<int:entry_id>", methods=["GET"])
@login_required
def api_calories_get(entry_id):
    """One calorie entry, for the linked-record pop-up (browser session
    auth, not the API key — the browser has no key)."""
    db = get_db()
    row = db.execute("SELECT * FROM calorie_entries WHERE id = ?",
                     (entry_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_ENTRY_NOT_FOUND_API})
    d = dict(row)
    if d.get("purchase_id"):
        p = db.execute(
            "SELECT id, merchant, amount, tx_date, account "
            "FROM transactions WHERE id = ?", (d["purchase_id"],)).fetchone()
        d["purchase"] = dict(p) if p else None
    return jsonify(d)


@app.route("/api/calories/<int:entry_id>", methods=["PATCH"])
def api_calories_update(entry_id):
    """Edit one calorie entry. Only the keys present change; required
    fields (entry_date, item, kcal) must stay filled, and a linked
    purchase must exist."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM calorie_entries WHERE id = ?",
                     (entry_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_ENTRY_NOT_FOUND_API})
    merged = dict(row)
    for key, _label, _type in CAL_FIELDS:
        if key in data:
            merged[key] = data.get(key)
    entry = entry_from_input(merged, lambda d, k: d.get(k))
    missing = [f for f in config.CAL_REQUIRED if not entry.get(f)]
    if missing:
        return api_error(400, {"error": copy.ERR_MISSING_FIELDS_API.format(fields=", ".join(missing))})
    if not purchase_exists(db, entry.get("purchase_id")):
        return api_error(400, {"error": copy.ERR_LINKED_PURCHASE_NOT_FOUND_API})
    cols = [k for k, _l, _t in CAL_FIELDS]
    db.execute(
        f"UPDATE calorie_entries SET {', '.join(c + ' = ?' for c in cols)} "
        f"WHERE id = ?",
        [entry[c] for c in cols] + [entry_id],
    )
    db.commit()
    row = db.execute("SELECT * FROM calorie_entries WHERE id = ?",
                     (entry_id,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/calories/<int:entry_id>", methods=["DELETE"])
def api_calories_delete(entry_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    cur = db.execute("DELETE FROM calorie_entries WHERE id = ?",
                     (entry_id,))
    if cur.rowcount == 0:
        return api_error(404, {"error": copy.ERR_ENTRY_NOT_FOUND_API})
    db.commit()
    return jsonify({"deleted": entry_id})


def tx_dict(row):
    """One transaction as JSON, with the earned rewards amount computed
    live from amount x reward_rate (never stored — it is derived, so it
    can never go stale when either input changes)."""
    d = dict(row)
    rate = d.get("reward_rate")
    amt = d.get("amount")
    d["reward_earned"] = (
        round(amt * rate / 100, 2)
        if rate is not None and amt is not None else None)
    return d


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
    return jsonify([tx_dict(r) for r in db.execute(q, params).fetchall()])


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
    return jsonify(tx_dict(row)), 201


@app.route("/api/transactions/<int:tx_id>", methods=["GET"])
@login_required
def api_transactions_get(tx_id):
    """One transaction plus the food and grocery rows bought on it,
    for the linked-record pop-up (browser session auth, not the API
    key). The linked rows are fetched live — nothing is baked in."""
    db = get_db()
    row = db.execute("SELECT * FROM transactions WHERE id = ?",
                     (tx_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_TRANSACTION_NOT_FOUND_API})
    d = tx_dict(row)
    d["linked_calories"] = [dict(r) for r in db.execute(
        "SELECT id, item, kcal, entry_date, time_eaten FROM calorie_entries "
        "WHERE purchase_id = ? ORDER BY entry_date DESC, id DESC",
        (tx_id,)).fetchall()]
    d["linked_groceries"] = [dict(r) for r in db.execute(
        "SELECT id, name, quantity, unit, price, status FROM grocery_items "
        "WHERE purchase_id = ? ORDER BY id",
        (tx_id,)).fetchall()]
    return jsonify(d)


@app.route("/api/transactions/<int:tx_id>", methods=["PATCH"])
def api_transactions_update(tx_id):
    """Edit one transaction. Only the keys present in the JSON change;
    a key set to null clears that column. Amount / account changes
    refund the old deduction and apply the new one (see
    services/finance.update_transaction), so balances stay in step.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    fields = {}
    if "merchant" in data:
        fields["merchant"] = str(data.get("merchant") or "").strip()
    if "amount" in data:
        fields["amount"] = num(data.get("amount"))
    if "tx_date" in data:
        fields["tx_date"] = str(data.get("tx_date") or "").strip() or None
    if "category" in data:
        fields["category"] = str(data.get("category") or "").strip() or None
    if "account" in data:
        fields["account"] = str(data.get("account") or "").strip() or None
    if "account_id" in data:
        fields["account_id"] = as_int(data.get("account_id"))
    if "payment_method" in data:
        fields["payment_method"] = str(data.get("payment_method") or "").strip() or None
    if "payment_path" in data:
        fields["payment_path"] = str(data.get("payment_path") or "").strip() or None
    if "reward_rate" in data:
        fields["reward_rate"] = num(data.get("reward_rate"))
    if "note" in data:
        fields["note"] = str(data.get("note") or "").strip() or None
    if not fields:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    try:
        row = update_transaction(db, tx_id, fields)
    except LookupError:
        return api_error(404, {"error": copy.ERR_TRANSACTION_NOT_FOUND_API})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(tx_dict(row))


@app.route("/api/transactions/<int:tx_id>", methods=["DELETE"])
def api_transactions_delete(tx_id):
    """Delete a transaction. The money goes back to the account that
    paid; linked food / grocery items are unlinked, not deleted
    (their purchase_id FK is ON DELETE SET NULL)."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        delete_transaction(db, tx_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_TRANSACTION_NOT_FOUND_API})
    return jsonify({"deleted": tx_id})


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


@app.route("/api/accounts/reconcile", methods=["GET"])
def api_accounts_reconcile():
    """Balance reconciliation (read-only): per account, the stored
    balance vs the balance its history implies (seed/opening balance
    + transfers in - transfers out - transactions for that account).
    A non-zero difference is drift — it is reported, never fixed
    here. Pre-seed transactions have account_id NULL and are excluded
    by design: the seed balances are already post-spend, so those
    rows never move a pot (see services/finance.reconcile_accounts
    for the full notes)."""
    err = api_auth()
    if err:
        return api_error(*err)
    return jsonify(reconcile_accounts(get_db()))


@app.route("/api/accounts", methods=["POST"])
def api_accounts_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    type_ = str(data.get("type") or "main").strip().lower()
    if type_ not in config.ACCOUNT_TYPES:
        return api_error(400, {"error": copy.ERR_INVALID_TYPE})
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
        return api_error(400, {"error": copy.ERR_ACCOUNT_NAME_EXISTS})
    db.commit()
    row = db.execute("SELECT * FROM accounts WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/accounts/<int:account_id>", methods=["PATCH"])
def api_accounts_update(account_id):
    """Rename / retype / re-note an account. The balance field is
    deliberately NOT accepted here: a balance is the running total
    of the account's transactions and transfers, and setting it
    outright would break that record (an earlier rent bug came from
    exactly this kind of silent drift). Corrections path when a
    balance is genuinely wrong: post a transfer (or a transaction)
    for the difference, with a note saying what it corrects — the
    history then shows why the balance moved. Initial balances are
    set only at creation (POST /api/accounts).
    A rename cascades to the `account` text label on transactions:
    rows labelled with the old name are relabelled, so the Finance
    list never shows a stale name after a rename (the label is a
    display copy of the account name, not a separate identity)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM accounts WHERE id = ?",
                     (account_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_ACCOUNT_NOT_FOUND})
    if "balance" in data:
        return api_error(400, {"error": copy.ERR_BALANCE_NOT_SETTABLE})
    updates = {}
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
        updates["name"] = name
    if "type" in data:
        type_ = str(data.get("type") or "").strip().lower()
        if type_ not in config.ACCOUNT_TYPES:
            return api_error(400, {"error": copy.ERR_INVALID_TYPE})
        updates["type"] = type_
    if "currency" in data:
        updates["currency"] = str(data.get("currency") or "GBP").strip() or "GBP"
    if "notes" in data:
        updates["notes"] = str(data.get("notes") or "").strip() or None
    if not updates:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    old_name = row["name"]
    try:
        db.execute(
            f"UPDATE accounts SET {', '.join(k + ' = ?' for k in updates)} "
            f"WHERE id = ?",
            list(updates.values()) + [account_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": copy.ERR_ACCOUNT_NAME_EXISTS})
    if "name" in updates and updates["name"] != old_name:
        # Rename cascade: the transaction `account` label is a display
        # copy of the account name — relabel rows carrying the old
        # name in the same commit, so no row keeps showing it.
        db.execute("UPDATE transactions SET account = ? WHERE account = ?",
                   (updates["name"], old_name))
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
        return api_error(404, {"error": copy.ERR_ACCOUNT_NOT_FOUND})
    refs = db.execute(
        "SELECT COUNT(*) c FROM transactions WHERE account_id = ?",
        (account_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM transfers WHERE from_account_id = ? "
        "OR to_account_id = ?", (account_id, account_id)).fetchone()["c"]
    if refs:
        return api_error(400, {"error": copy.ERR_ACCOUNT_REFERENCED})
    budget_refs = db.execute(
        "SELECT COUNT(*) c FROM budgets WHERE pot_account_id = ? "
        "OR rollover_account_id = ?", (account_id, account_id)
        ).fetchone()["c"]
    if budget_refs:
        # A budget's pot/rollover FK is ON DELETE SET NULL, so without
        # this check deleting the account would silently detach the
        # budget and the rollover would just stop — refuse instead.
        return api_error(400, {"error": "account is referenced by a "
                                        "budget (pot or rollover account)"})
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
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    db = get_db()
    if not account_exists(db, budget.get("pot_account_id")):
        return api_error(400, {"error": copy.ERR_POT_NOT_FOUND})
    if not account_exists(db, budget.get("rollover_account_id")):
        return api_error(400, {"error": copy.ERR_ROLLOVER_NOT_FOUND})
    if (budget.get("period_start") and budget.get("period_end")
            and budget["period_end"] < budget["period_start"]):
        return api_error(400, {"error": copy.ERR_PERIOD_ORDER})
    cols = ["name", "categories", "daily_target", "pot_account_id",
            "rollover_account_id", "period_start", "period_end", "notes"]
    try:
        cur = db.execute(
            f"INSERT INTO budgets ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [budget[c] for c in cols])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": copy.ERR_BUDGET_NAME_EXISTS})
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
        return api_error(404, {"error": copy.ERR_BUDGET_NOT_FOUND_API})
    merged = dict(row)
    for key in ("name", "categories", "daily_target", "pot_account_id",
                "rollover_account_id", "period_start", "period_end", "notes"):
        if key in data:
            merged[key] = data.get(key)
    budget = budget_from_input(merged, lambda d, k: d.get(k))
    if not budget.get("name"):
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    if not account_exists(db, budget.get("pot_account_id")):
        return api_error(400, {"error": copy.ERR_POT_NOT_FOUND})
    if not account_exists(db, budget.get("rollover_account_id")):
        return api_error(400, {"error": copy.ERR_ROLLOVER_NOT_FOUND})
    if (budget.get("period_start") and budget.get("period_end")
            and budget["period_end"] < budget["period_start"]):
        return api_error(400, {"error": copy.ERR_PERIOD_ORDER})
    cols = ["name", "categories", "daily_target", "pot_account_id",
            "rollover_account_id", "period_start", "period_end", "notes"]
    try:
        db.execute(
            f"UPDATE budgets SET {', '.join(c + ' = ?' for c in cols)} "
            f"WHERE id = ?",
            [budget[c] for c in cols] + [budget_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": copy.ERR_BUDGET_NAME_EXISTS})
    db.commit()
    row = db.execute("SELECT * FROM budgets WHERE id = ?",
                     (budget_id,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/budgets/<int:budget_id>", methods=["DELETE"])
def api_budgets_delete(budget_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    cur = db.execute("DELETE FROM budgets WHERE id = ?", (budget_id,))
    if cur.rowcount == 0:
        return api_error(404, {"error": copy.ERR_BUDGET_NOT_FOUND_API})
    db.commit()
    return jsonify({"deleted": budget_id})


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


@app.route("/api/budgets/rollover", methods=["POST"])
def api_budgets_rollover():
    """Run the daily auto-rollover for one day: move each budget's
    unspent for that day into its rollover pot. `day` defaults to
    yesterday (the completed day); pass {"day": "2026-12-01"} to
    roll a specific day. Idempotent — re-running for the same day
    moves nothing twice. Intended for the scheduler, not the UI.
    Returns {"day": ..., "results": [...]}."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    day = str(data.get("day") or "").strip()
    if day:
        if not valid_date(day):
            return api_error(400, {"error": copy.ERR_INVALID_DATE})
    else:
        day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    return jsonify({"day": day, "results": rollover_day(db, day)})


@app.route("/api/bills", methods=["GET"])
def api_bills_list():
    """List bills & subscriptions, due-day order. Every row carries
    name, payee, amount, due_day and payment_method (how it is paid)."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        rows = db.execute("SELECT * FROM bills ORDER BY due_day").fetchall()
    except sqlite3.Error:
        return jsonify([])
    return jsonify([bill_dict(r) for r in rows])


@app.route("/api/bills", methods=["POST"])
def api_bills_add():
    """Add a bill. Requires `name`; `payee`, `due_day` (1-31),
    `amount`, `payment_method` and `notes` optional. Duplicate name
    -> 400. This is the route that replaces inserting bills by hand
    in the database."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    try:
        bill = bill_from_input(data, lambda d, k: d.get(k))
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    if not bill.get("name"):
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    db = get_db()
    dup = db.execute("SELECT 1 FROM bills WHERE name = ?",
                     (bill["name"],)).fetchone()
    if dup:
        return api_error(400, {"error": copy.ERR_BILL_NAME_EXISTS})
    cols = ["name", "payee", "due_day", "amount", "payment_method",
            "notes"]
    try:
        cur = db.execute(
            f"INSERT INTO bills ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [bill[c] for c in cols])
    except sqlite3.Error:
        # Pre-migration-008 DB has no payment_method column.
        cur = db.execute(
            "INSERT INTO bills (name, payee, due_day, amount, notes) "
            "VALUES (?,?,?,?,?)",
            (bill["name"], bill["payee"], bill["due_day"],
             bill["amount"], bill["notes"]))
    db.commit()
    row = db.execute("SELECT * FROM bills WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(bill_dict(row)), 201


@app.route("/api/bills/<int:bill_id>", methods=["PATCH"])
def api_bills_update(bill_id):
    """Edit a bill. Only the keys present change; a key set to null
    clears that column. Name must stay non-empty, due_day 1-31,
    duplicate name -> 400, unknown id -> 404."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM bills WHERE id = ?",
                     (bill_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_BILL_NOT_FOUND_API})
    merged = bill_dict(row)
    for key in ("name", "payee", "due_day", "amount", "payment_method",
                "notes"):
        if key in data:
            merged[key] = data.get(key)
    try:
        bill = bill_from_input(merged, lambda d, k: d.get(k))
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    if not bill.get("name"):
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    dup = db.execute("SELECT 1 FROM bills WHERE name = ? AND id != ?",
                     (bill["name"], bill_id)).fetchone()
    if dup:
        return api_error(400, {"error": copy.ERR_BILL_NAME_EXISTS})
    cols = ["name", "payee", "due_day", "amount", "payment_method",
            "notes"]
    try:
        db.execute(
            f"UPDATE bills SET {', '.join(c + ' = ?' for c in cols)} "
            f"WHERE id = ?",
            [bill[c] for c in cols] + [bill_id])
    except sqlite3.Error:
        # Pre-migration-008 DB: update everything but payment_method.
        db.execute(
            "UPDATE bills SET name = ?, payee = ?, due_day = ?, "
            "amount = ?, notes = ? WHERE id = ?",
            (bill["name"], bill["payee"], bill["due_day"],
             bill["amount"], bill["notes"], bill_id))
    db.commit()
    row = db.execute("SELECT * FROM bills WHERE id = ?",
                     (bill_id,)).fetchone()
    return jsonify(bill_dict(row))


@app.route("/api/bills/<int:bill_id>", methods=["DELETE"])
def api_bills_delete(bill_id):
    """Delete a bill. Nothing references bills (no other table has a
    bill FK), so there is nothing to block on — the delete always
    goes through once the id exists."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    cur = db.execute("DELETE FROM bills WHERE id = ?", (bill_id,))
    if cur.rowcount == 0:
        return api_error(404, {"error": copy.ERR_BILL_NOT_FOUND_API})
    db.commit()
    return jsonify({"deleted": bill_id})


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
        row, warning = create_transfer(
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
    out = transfer_dict(row, accounts)
    if warning:
        out["warning"] = warning
    return jsonify(out), 201


@app.route("/api/transfers/<int:transfer_id>", methods=["DELETE"])
def api_transfers_delete(transfer_id):
    """Undo a transfer: the money moves back (from account refunded,
    to account debited) and the row is deleted. Use for a transfer
    logged by mistake — there is no edit for transfers, delete +
    re-add instead."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        delete_transfer(db, transfer_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_TRANSFER_NOT_FOUND_API})
    return jsonify({"deleted": transfer_id})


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
        if status not in config.GROCERY_STATUSES:
            return api_error(400, {"error": copy.ERR_INVALID_STATUS_API})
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
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    db = get_db()
    if not purchase_exists(db, item.get("purchase_id")):
        return api_error(400, {"error": copy.ERR_LINKED_PURCHASE_NOT_FOUND_API})
    item["pack_date"] = valid_date(data.get("pack_date"))
    cols = ["name", "quantity", "unit", "purchase_id", "store", "price",
            "expiry_date", "pack_date", "storage", "status", "notes"]
    try:
        cur = db.execute(
            f"INSERT INTO grocery_items ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [item[c] for c in cols],
        )
    except sqlite3.Error:
        # Pre-migration-009 DB has no pack_date column — insert
        # without it (same fallback shape as bills payment_method).
        cols = [c for c in cols if c != "pack_date"]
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


@app.route("/api/groceries/<int:item_id>", methods=["GET"])
@login_required
def api_groceries_get(item_id):
    """One grocery item (with days_left), for the linked-record pop-up
    (browser session auth, not the API key)."""
    db = get_db()
    row = db.execute("SELECT * FROM grocery_items WHERE id = ?",
                     (item_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_ITEM_NOT_FOUND_API})
    d = grocery_with_days(row)
    if d.get("purchase_id"):
        p = db.execute(
            "SELECT id, merchant, amount, tx_date, account "
            "FROM transactions WHERE id = ?", (d["purchase_id"],)).fetchone()
        d["purchase"] = dict(p) if p else None
    return jsonify(d)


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
        return api_error(404, {"error": copy.ERR_ITEM_NOT_FOUND_API})
    updates = {}
    if "status" in data:
        status = str(data.get("status") or "").strip().lower()
        if status not in config.GROCERY_STATUSES:
            return api_error(400, {"error": copy.ERR_INVALID_STATUS_API})
        updates["status"] = status
    for key in ("name", "unit", "store", "storage", "notes"):
        if key in data:
            v = str(data.get(key) or "").strip() or None
            if key == "storage" and v and v.lower() not in config.GROCERY_STORAGE:
                v = "other"
            updates[key] = v.lower() if key == "storage" and v else v
    for key in ("quantity", "price"):
        if key in data:
            updates[key] = num(data.get(key))
    if "purchase_id" in data:
        pid = as_int(data.get("purchase_id"))
        if not purchase_exists(db, pid):
            return api_error(400, {"error": copy.ERR_LINKED_PURCHASE_NOT_FOUND_API})
        updates["purchase_id"] = pid
    if "expiry_date" in data:
        updates["expiry_date"] = valid_date(data.get("expiry_date"))
    if "pack_date" in data:
        updates["pack_date"] = valid_date(data.get("pack_date"))
    if not updates:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    try:
        db.execute(
            f"UPDATE grocery_items SET {', '.join(k + ' = ?' for k in updates)} "
            f"WHERE id = ?",
            list(updates.values()) + [item_id],
        )
    except sqlite3.Error:
        # Pre-migration-009 DB has no pack_date column — retry
        # without it (and skip the update entirely if pack_date was
        # the only change).
        if "pack_date" not in updates:
            raise
        updates.pop("pack_date")
        if updates:
            db.execute(
                f"UPDATE grocery_items SET "
                f"{', '.join(k + ' = ?' for k in updates)} WHERE id = ?",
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
    if status not in config.GROCERY_STATUSES:
        return api_error(400, {"error": copy.ERR_INVALID_STATUS_API})
    db = get_db()
    cur = db.execute("UPDATE grocery_items SET status = ? WHERE id = ?",
                     (status, item_id))
    if cur.rowcount == 0:
        return api_error(404, {"error": copy.ERR_ITEM_NOT_FOUND_API})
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
        return api_error(404, {"error": copy.ERR_ITEM_NOT_FOUND_API})
    db.commit()
    return jsonify({"deleted": item_id})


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
        return api_error(400, {"error": copy.ERR_LINKED_PURCHASE_NOT_FOUND_API})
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
        return api_error(400, {"error": copy.ERR_WORK_DAY_EXISTS_API})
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
        return api_error(404, {"error": copy.ERR_WORK_DAY_NOT_FOUND_API})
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
        return api_error(400, {"error": copy.ERR_LINKED_PURCHASE_NOT_FOUND_API})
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


@app.route("/api/work-days/<int:day_id>", methods=["DELETE"])
def api_work_days_delete(day_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    cur = db.execute("DELETE FROM work_days WHERE id = ?", (day_id,))
    if cur.rowcount == 0:
        return api_error(404, {"error": copy.ERR_WORK_DAY_NOT_FOUND_API})
    db.commit()
    return jsonify({"deleted": day_id})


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
        return api_error(400, {"error": copy.ERR_PAY_MONTH_REQUIRED_API})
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
        return api_error(400, {"error": copy.ERR_PAYSLIP_EXISTS_API})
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
        return api_error(404, {"error": copy.ERR_PAYSLIP_NOT_FOUND_API})
    merged = dict(row)
    for key in ("pay_month", "pay_date", "gross_pay", "tax",
                "national_insurance", "pension", "other_deductions",
                "net_pay", "hours_paid", "notes"):
        if key in data:
            merged[key] = data.get(key)
    slip = payslip_from_input(merged, lambda d, k: d.get(k))
    if not slip.get("pay_month"):
        return api_error(400, {"error": copy.ERR_PAY_MONTH_REQUIRED_API})
    dup = db.execute(
        "SELECT 1 FROM payslips WHERE pay_month = ? AND id != ?",
        (slip["pay_month"], slip_id)).fetchone()
    if dup:
        return api_error(400, {"error": copy.ERR_PAYSLIP_EXISTS_API})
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


@app.route("/api/payslips/<int:slip_id>", methods=["DELETE"])
def api_payslips_delete(slip_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    cur = db.execute("DELETE FROM payslips WHERE id = ?", (slip_id,))
    if cur.rowcount == 0:
        return api_error(404, {"error": copy.ERR_PAYSLIP_NOT_FOUND_API})
    db.commit()
    return jsonify({"deleted": slip_id})


@app.route("/api/settings", methods=["GET"])
def api_settings_list():
    """All settings as one object, e.g. {"daily_calorie_target": "2000",
    "monthly_budget": "", "budget_anchor_day": "28", ...}. The web
    Settings pop-up edits these; this is the API side of the same
    table, so scripts can read the targets instead of hardcoding them."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    rows = db.execute("SELECT key, value FROM settings ORDER BY key"
                      ).fetchall()
    return jsonify({r["key"]: r["value"] for r in rows})


# The only settings keys the app reads. PATCH /api/settings rejects
# anything else with 400 — a typo used to be stored as-is and become
# a dead row nobody reads. (copy.py is not edited here, so the
# unknown-key message is a literal in this route.)
SETTING_KEYS = (
    "daily_calorie_target",
    "monthly_budget",
    "category_budgets",
    "contract_hours_per_week",
    "budget_anchor_day",
    "agent_events_retention_days",
    "agent_events_retention_warn_days",
)


@app.route("/api/settings", methods=["PATCH"])
def api_settings_update():
    """Upsert settings. Only the keys present change. Numeric targets
    (daily_calorie_target, monthly_budget, contract_hours_per_week)
    must be numbers when non-blank; budget_anchor_day must be 1-28;
    category_budgets must be a JSON object (or a JSON string of one);
    the agent_events retention keys must be a positive number of
    days. Unknown keys are rejected with 400 (see SETTING_KEYS)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or not data:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    unknown = sorted(k for k in data if k not in SETTING_KEYS)
    if unknown:
        return api_error(400, {"error": "unknown setting(s): "
                                        + ", ".join(unknown)})
    for key in ("daily_calorie_target", "monthly_budget",
                "contract_hours_per_week"):
        if key in data:
            v = str(data.get(key) or "").strip()
            if v and num(v) is None:
                return api_error(400, {"error": f"{key} must be a number"})
    if "budget_anchor_day" in data:
        v = as_int(data.get("budget_anchor_day"))
        if v is None or not 1 <= v <= 28:
            return api_error(400, {"error": "budget_anchor_day must be 1-28"})
    for key in ("agent_events_retention_days",
                "agent_events_retention_warn_days"):
        if key in data:
            v = as_int(data.get(key))
            if v is None or v < 1:
                return api_error(
                    400, {"error": f"{key} must be a positive number "
                                   "of days"})
    if "category_budgets" in data:
        v = data.get("category_budgets")
        if isinstance(v, dict):
            data = dict(data)
            data["category_budgets"] = json.dumps(v)
        elif isinstance(v, str):
            try:
                parsed = json.loads(v or "{}")
            except json.JSONDecodeError:
                return api_error(400, {"error": "category_budgets must be a JSON object"})
            if not isinstance(parsed, dict):
                return api_error(400, {"error": "category_budgets must be a JSON object"})
    db = get_db()
    for key, value in data.items():
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(key), "" if value is None else str(value)))
    db.commit()
    rows = db.execute("SELECT key, value FROM settings ORDER BY key"
                      ).fetchall()
    return jsonify({r["key"]: r["value"] for r in rows})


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


@app.route("/api/agents/prune", methods=["POST"])
def api_agents_prune():
    """Prune old agent_events rows (read the retention settings,
    delete, report what went). Info rows older than
    agent_events_retention_days (default 30) go; warn/alert rows
    older than agent_events_retention_warn_days (default 90) go.
    Safe to run repeatedly — a second run in the same window prunes
    nothing. No scheduler is wired here; whoever schedules it (a
    cron or FRIDAY) calls this endpoint. Returns {"pruned",
    "pruned_info", "pruned_warn", "retention_days",
    "retention_warn_days", "cutoff", "warn_cutoff"}."""
    err = api_auth()
    if err:
        return api_error(*err)
    return jsonify(prune_agent_events(get_db()))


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
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    if status not in config.AGENT_STATUSES:
        return api_error(400, {"error": copy.ERR_INVALID_ENUM.format(what="status",
                                  options=", ".join(config.AGENT_STATUSES))})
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
        return api_error(400, {"error": copy.ERR_AGENT_EVENT_REQUIRED})
    if level not in config.AGENT_LEVELS:
        return api_error(400, {"error": copy.ERR_INVALID_ENUM.format(what="level",
                                  options=", ".join(config.AGENT_LEVELS))})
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
        return api_error(400, {"error": copy.ERR_MESSAGE_REQUIRED})
    if kind not in config.MESSAGE_KINDS:
        return api_error(400, {"error": copy.ERR_INVALID_ENUM.format(what="kind",
                                  options=", ".join(config.MESSAGE_KINDS))})
    db = get_db()
    for name in (from_agent, to_agent):
        row = db.execute("SELECT id FROM agents WHERE name = ?",
                         (name,)).fetchone()
        if row is None:
            return api_error(400, {"error": copy.ERR_UNKNOWN_AGENT_NAMED.format(name=name)})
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
        if status not in config.TASK_STATUSES:
            return api_error(400, {"error": copy.ERR_INVALID_ENUM.format(what="status",
                                  options=", ".join(config.TASK_STATUSES))})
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
        return api_error(400, {"error": copy.ERR_TASK_REQUEST_REQUIRED})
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
            return api_error(404, {"error": copy.ERR_TASK_NOT_FOUND})
        return api_error(409, {"error": copy.ERR_TASK_WRONG_STATE.format(status=row["status"], expected="pending")})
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
        return api_error(400, {"error": copy.ERR_TASK_RESOLVE_STATUS})
    db = get_db()
    cur = db.execute(
        "UPDATE agent_tasks SET status = ?, reply = ?, "
        "updated_at = datetime('now') WHERE id = ? AND status = 'working'",
        (status, reply, task_id))
    if cur.rowcount == 0:
        row = db.execute("SELECT * FROM agent_tasks WHERE id = ?",
                         (task_id,)).fetchone()
        if row is None:
            return api_error(404, {"error": copy.ERR_TASK_NOT_FOUND})
        return api_error(409, {"error": copy.ERR_TASK_WRONG_STATE.format(status=row["status"], expected="working")})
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
    return jsonify(hub_data(get_db()))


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
        return api_error(400, {"error": copy.ERR_INVALID_ENUM.format(what="kind",
                                  options=", ".join(config.UPLOAD_KINDS))})
    description = (request.form.get("description") or "").strip() or None
    files = [f for f in request.files.getlist("images") if f and f.filename]
    if not files:
        return api_error(400, {"error": copy.ERR_UPLOAD_NO_IMAGES})
    if len(files) > config.MAX_UPLOAD_FILES:
        return api_error(400, {"error": copy.ERR_TOO_MANY_FILES.format(max=config.MAX_UPLOAD_FILES)})
    for f in files:
        _root, ext = os.path.splitext(f.filename or "")
        if ext.lower() not in config.ALLOWED_UPLOAD_EXTS:
            return api_error(400, {"error": copy.ERR_UNSUPPORTED_FILE.format(
        filename=f.filename,
        extensions=", ".join(sorted(config.ALLOWED_UPLOAD_EXTS)))})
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
        return api_error(503, {"error": copy.ERR_UPLOAD_QUEUE_MIGRATION})
    queue_id = cur.lastrowid
    item_dir = os.path.join(config.UPLOAD_DIR, str(queue_id))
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
                os.unlink(os.path.join(config.DATA_DIR, p))
            except OSError:
                pass
        db.execute("DELETE FROM upload_queue WHERE id = ?", (queue_id,))
        db.commit()
        return api_error(500, {"error": copy.ERR_UPLOAD_SAVE_FAILED})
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
        if status not in config.UPLOAD_STATUSES:
            return api_error(400, {"error": f"invalid status (one of: {', '.join(config.UPLOAD_STATUSES)})"})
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
    process the same item. The claim also stamps claimed_at (UTC,
    datetime('now')) in the same UPDATE: the stuck-queue sweeper
    reads that timestamp back via GET /api/queue to tell a genuinely
    stuck item from one that was only just claimed — FRIDAY cannot
    stamp it herself, the handler ignores claimed_at in the body.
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
    try:
        cur = db.execute(
            "UPDATE upload_queue SET status = 'processing', "
            "processed_by = ?, claimed_at = datetime('now') "
            "WHERE id = ? AND status = 'pending'", (agent, item_id))
    except sqlite3.Error:
        # Pre-migration-010 DB: no claimed_at column yet — claim
        # without stamping it (the sweeper treats a missing
        # claimed_at as never-stuck, so nothing is misjudged).
        cur = db.execute(
            "UPDATE upload_queue SET status = 'processing', processed_by = ? "
            "WHERE id = ? AND status = 'pending'", (agent, item_id))
    if cur.rowcount == 0:
        row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                         (item_id,)).fetchone()
        if row is None:
            return api_error(404, {"error": copy.ERR_QUEUE_NOT_FOUND})
        return api_error(409, {"error": copy.ERR_QUEUE_WRONG_STATE.format(status=row["status"], expected="pending")})
    db.commit()
    row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                     (item_id,)).fetchone()
    return jsonify(queue_item_dict(row))


@app.route("/api/queue/<int:item_id>/requeue", methods=["POST"])
def api_queue_requeue(item_id):
    """Re-queue a stuck item: processing -> pending (atomic).

    For the stuck-queue sweeper: an item FRIDAY claimed but never
    resolved (killed mid-job, crash, timeout) sits in `processing`
    forever unless something moves it back. The re-queue clears
    processed_by and claimed_at too, so the next claim starts clean
    and a stale timestamp cannot confuse the sweeper. Only an item
    in 'processing' can be re-queued — anything else gets 409, so a
    done / pending item is never touched by mistake.
    """
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        cur = db.execute(
            "UPDATE upload_queue SET status = 'pending', "
            "processed_by = NULL, claimed_at = NULL "
            "WHERE id = ? AND status = 'processing'", (item_id,))
    except sqlite3.Error:
        # Pre-migration-010 DB: no claimed_at column yet — re-queue
        # without clearing it.
        cur = db.execute(
            "UPDATE upload_queue SET status = 'pending', "
            "processed_by = NULL "
            "WHERE id = ? AND status = 'processing'", (item_id,))
    if cur.rowcount == 0:
        row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                         (item_id,)).fetchone()
        if row is None:
            return api_error(404, {"error": copy.ERR_QUEUE_NOT_FOUND})
        return api_error(409, {"error": copy.ERR_QUEUE_WRONG_STATE.format(status=row["status"], expected="processing")})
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
        return api_error(400, {"error": copy.ERR_QUEUE_RESOLVE_STATUS})
    db = get_db()
    cur = db.execute(
        "UPDATE upload_queue SET status = ?, result_summary = ? "
        "WHERE id = ? AND status = 'processing'",
        (status, summary, item_id))
    if cur.rowcount == 0:
        row = db.execute("SELECT * FROM upload_queue WHERE id = ?",
                         (item_id,)).fetchone()
        if row is None:
            return api_error(404, {"error": copy.ERR_QUEUE_NOT_FOUND})
        return api_error(409, {"error": copy.ERR_QUEUE_WRONG_STATE.format(status=row["status"], expected="processing")})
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
    bills = [bill_dict(r) for r in db.execute(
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


