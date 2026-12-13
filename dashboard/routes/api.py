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

from flask import jsonify, request, send_file, session
from werkzeug.utils import secure_filename

from .. import config, copy
from ..auth import agent_auth, api_auth, api_error, login_required
from ..db import account_exists, get_db, get_setting, purchase_exists
from ..copy import CAL_FIELDS
from ..flask_app import app
from ..services.agents import (
    hub_data,
    prune_agent_events,
    queue_item_dict,
    valid_upload_kind,
)
from ..services.bills import (
    bill_dict,
    bill_from_input,
    bills_with_paid,
    set_override,
)
from ..services.calories import (
    day_summaries,
    discount_for,
    entry_from_input,
    nutrition_overview,
    salt_from_sodium,
)
from ..services.configs import (
    check_config_change,
    config_dict,
    create_config,
    create_recipe,
    log_from_config,
    log_from_recipe,
    recipe_dict,
    save_recipe_prompt,
    update_config,
    update_recipe,
    validate_entry_kcal,
)
from ..services.finance import (
    add_transaction,
    budget_category_ids,
    budget_category_names,
    budget_from_input,
    budget_summary,
    create_transfer,
    delete_transaction,
    delete_transfer,
    month_spend,
    reconcile_accounts,
    resolve_category_id,
    rollover_day,
    transfer_dict,
    update_transaction,
)
from ..services.foods import (
    cofid_search,
    create_food,
    create_unknown_food,
    delete_food,
    food_dict,
    food_from_cofid,
    lookup_barcode,
    lookup_food_name,
    retire_food,
    search_foods,
)
from ..services.groceries import (
    add_event,
    auto_expire,
    batch_stock,
    create_batch,
    create_product,
    delete_category,
    delete_shop,
    expiring_groups,
    find_product_by_barcode,
    find_products,
    get_or_create_shop,
    grocery_counts,
    grocery_from_input,
    mark_all_used,
    merge_products,
    product_batches_grouped,
    product_dict,
    resolve_shop,
    retire_category,
    shop_dict,
    category_dict,
    throw_away,
    use_some,
    waste_summary,
    add_shop_alias,
)
from ..services.jobs import (
    JobError,
    approve_job,
    claim_next,
    create_job,
    get_job,
    get_screenshot,
    list_jobs,
    submit_result,
)
from ..services.reporting import monthly_report
from ..services.tickets import (
    create_route,
    delete_fare,
    delete_route,
    find_from_input,
    get_route,
    list_fares,
    list_routes,
    upsert_fare,
)
from ..services.work import (
    payslip_from_input,
    work_day_dict,
    work_day_from_input,
    work_summary,
)
from ..util import as_int, num, valid_date


def entry_dict(db, row):
    """One calorie entry as JSON: salt is computed from sodium
    (x 0.0025, 2dp — audit R3), discount is listed minus paid (audit
    R4), both computed on display and never stored. missing_kcal
    flags an entry whose calories are unknown (audit B12)."""
    d = dict(row)
    d["salt_g"] = salt_from_sodium(d.get("sodium_mg"))
    d["discount"] = discount_for(d)
    d["missing_kcal"] = False
    if (d.get("kcal") or 0) == 0:
        linked_null = False
        if d.get("food_id"):
            f = db.execute(
                "SELECT kcal_per_serving, kcal_per_100g FROM foods "
                "WHERE id = ?", (d["food_id"],)).fetchone()
            linked_null = f is not None and f["kcal_per_serving"] is None \
                and f["kcal_per_100g"] is None
        elif d.get("config_id"):
            c = db.execute(
                "SELECT kcal FROM saved_configs WHERE id = ?",
                (d["config_id"],)).fetchone()
            linked_null = c is not None and c["kcal"] is None
        elif d.get("recipe_id"):
            r = db.execute(
                "SELECT kcal_per_serving FROM recipes WHERE id = ?",
                (d["recipe_id"],)).fetchone()
            linked_null = r is not None and r["kcal_per_serving"] is None
        d["missing_kcal"] = linked_null
    return d


def _linked_per_serving(db, food_id=None, config_id=None, recipe_id=None):
    """The per-serving kcal of the food/config/recipe an entry was
    logged from, for the B21 floor check. None when there is no
    link, or the link publishes no per-serving figure."""
    if config_id:
        row = db.execute("SELECT kcal FROM saved_configs WHERE id = ?",
                         (config_id,)).fetchone()
        return row["kcal"] if row else None
    if recipe_id:
        row = db.execute(
            "SELECT kcal_per_serving FROM recipes WHERE id = ?",
            (recipe_id,)).fetchone()
        return row["kcal_per_serving"] if row else None
    if food_id:
        row = db.execute(
            "SELECT kcal_per_serving FROM foods WHERE id = ?",
            (food_id,)).fetchone()
        return row["kcal_per_serving"] if row else None
    return None


def _entry_links(data, db):
    """food_id / config_id / recipe_id / batch_id from a payload,
    validated against the tables they point at. Only the keys
    present in `data` are returned (a present null clears the link).
    Returns (links, error_response_or_None)."""
    links = {}
    for key, table, err in (
            ("food_id", "foods", copy.ERR_FOOD_NOT_FOUND),
            ("config_id", "saved_configs", copy.ERR_CONFIG_NOT_FOUND),
            ("recipe_id", "recipes", copy.ERR_RECIPE_NOT_FOUND),
            ("batch_id", "grocery_batches", copy.ERR_BATCH_NOT_FOUND)):
        if key not in data:
            continue
        value = as_int(data.get(key))
        if value is not None:
            row = db.execute(f"SELECT 1 FROM {table} WHERE id = ?",
                             (value,)).fetchone()
            if row is None:
                return None, api_error(400, {"error": err})
            links[key] = value
        else:
            links[key] = None
    return links, None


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
    return jsonify([entry_dict(db, r)
                    for r in db.execute(q, params).fetchall()])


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
    links, link_err = _entry_links(data, db)
    if link_err:
        return link_err
    # B21 floor: warn (don't block) when kcal differs from the
    # linked per-serving total x qty by more than rounding.
    per_serving = _linked_per_serving(
        db, links.get("food_id"), links.get("config_id"),
        links.get("recipe_id"))
    warning = validate_entry_kcal(entry.get("kcal"), per_serving,
                                  entry.get("qty") or 1)
    cal_cols = [k for k, _l, _t in CAL_FIELDS]
    cols = cal_cols + list(links)
    values = [entry[c] for c in cal_cols] + [links[c] for c in links]
    cur = db.execute(
        f"INSERT INTO calorie_entries ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        values,
    )
    db.commit()
    row = db.execute("SELECT * FROM calorie_entries WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    out = entry_dict(db, row)
    if warning:
        out["warning"] = warning
    flag = save_recipe_prompt(db, out.get("item"),
                              out.get("recipe_id"))
    if flag:
        out["save_as_recipe"] = flag
    return jsonify(out), 201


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
    d = entry_dict(db, row)
    if d.get("purchase_id"):
        p = db.execute(
            "SELECT id, merchant, amount, tx_date, account_id "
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
    links, link_err = _entry_links(
        {k: (data[k] if k in data else row[k])
         for k in ("food_id", "config_id", "recipe_id", "batch_id")},
        db)
    if link_err:
        return link_err
    per_serving = _linked_per_serving(
        db, links.get("food_id"), links.get("config_id"),
        links.get("recipe_id"))
    warning = validate_entry_kcal(entry.get("kcal"), per_serving,
                                  entry.get("qty") or 1)
    cal_cols = [k for k, _l, _t in CAL_FIELDS]
    cols = cal_cols + list(links)
    values = [entry[c] for c in cal_cols] + [links[c] for c in links]
    db.execute(
        f"UPDATE calorie_entries SET {', '.join(c + ' = ?' for c in cols)} "
        f"WHERE id = ?",
        values + [entry_id],
    )
    db.commit()
    row = db.execute("SELECT * FROM calorie_entries WHERE id = ?",
                     (entry_id,)).fetchone()
    out = entry_dict(db, row)
    if warning:
        out["warning"] = warning
    return jsonify(out)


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


def tx_dict(row, db=None):
    """One transaction as JSON, with the earned rewards amount computed
    live from amount x reward_rate (never stored — it is derived, so it
    can never go stale when either input changes). With a db handle,
    the linked category, shop and account names are attached too —
    "account" is the paying account's name, the display label the old
    TEXT column used to carry (audit R7: the name is derived from
    account_id now, never stored on the row)."""
    d = dict(row)
    rate = d.get("reward_rate")
    amt = d.get("amount")
    d["reward_earned"] = (
        round(amt * rate / 100, 2)
        if rate is not None and amt is not None else None)
    if db is not None:
        cat = None
        if d.get("category_id"):
            cat = db.execute(
                "SELECT name FROM categories WHERE id = ?",
                (d["category_id"],)).fetchone()
        d["category_name"] = cat["name"] if cat else None
        shop = None
        if d.get("shop_id"):
            shop = db.execute("SELECT name FROM shops WHERE id = ?",
                              (d["shop_id"],)).fetchone()
        d["shop_name"] = shop["name"] if shop else None
        acct = None
        if d.get("account_id"):
            acct = db.execute("SELECT name FROM accounts WHERE id = ?",
                              (d["account_id"],)).fetchone()
        d["account"] = acct["name"] if acct else None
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
    return jsonify([tx_dict(r, db) for r in db.execute(q, params).fetchall()])


@app.route("/api/transactions", methods=["POST"])
def api_transactions_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    # Shop: an explicit "shop" name in the payload is a typed name,
    # so create-via-match applies (exact match reuses, else create);
    # a merchant on its own is only resolved, never created from
    # (audit B18 — a typo'd merchant must not spawn a duplicate shop).
    shop_id = as_int(data.get("shop_id"))
    shop_info = {}
    if shop_id is None and data.get("shop"):
        shop_id, created, _s = get_or_create_shop(
            db, str(data.get("shop")).strip())
        shop_info = {"shop_id": shop_id, "shop_created": created}
    elif shop_id is None and data.get("merchant"):
        resolved, match, suggestion = resolve_shop(
            db, str(data.get("merchant")))
        if resolved:
            shop_id = resolved
            shop_info = {"shop_id": shop_id, "shop_match": match}
        elif suggestion:
            shop_info = {"shop_suggestion": suggestion}
    try:
        row = add_transaction(
            db,
            str(data.get("merchant") or "").strip(),
            num(data.get("amount")),
            str(data.get("date") or data.get("tx_date") or "").strip()
            or datetime.now().strftime("%Y-%m-%d"),
            str(data.get("category") or "").strip() or None,
            None,
            as_int(data.get("account_id")),
            str(data.get("note") or "").strip() or None,
            payment_method=str(data.get("payment_method") or "").strip()
            or None,
            payment_path=str(data.get("payment_path") or "").strip()
            or None,
            reward_rate=num(data.get("reward_rate")),
            category_id=as_int(data.get("category_id")),
            shop_id=shop_id,
            kind=str(data.get("kind") or "").strip() or None,
            refunds_transaction_id=as_int(
                data.get("refunds_transaction_id")),
            related_transfer_id=as_int(data.get("related_transfer_id")))
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    out = tx_dict(row, db)
    out.update(shop_info)
    return jsonify(out), 201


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
    d = tx_dict(row, db)
    d["linked_calories"] = [dict(r) for r in db.execute(
        "SELECT id, item, kcal, entry_date, time_eaten FROM calorie_entries "
        "WHERE purchase_id = ? ORDER BY entry_date DESC, id DESC",
        (tx_id,)).fetchall()]
    d["linked_groceries"] = [dict(r) for r in db.execute(
        "SELECT b.id AS batch_id, p.name AS product, b.qty_bought, "
        "b.unit, b.price_per_unit, b.expiry_date FROM grocery_batches b "
        "JOIN products p ON p.id = b.product_id "
        "WHERE b.purchase_id = ? ORDER BY b.id",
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
    if "category_id" in data:
        fields["category_id"] = as_int(data.get("category_id"))
    if "shop_id" in data:
        fields["shop_id"] = as_int(data.get("shop_id"))
    if "kind" in data:
        fields["kind"] = str(data.get("kind") or "").strip() or None
    if "refunds_transaction_id" in data:
        fields["refunds_transaction_id"] = as_int(
            data.get("refunds_transaction_id"))
    if "related_transfer_id" in data:
        fields["related_transfer_id"] = as_int(
            data.get("related_transfer_id"))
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
    return jsonify(tx_dict(row, db))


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
    opening = num(data.get("opening_balance"))
    if opening is None:
        # The balance at creation IS the opening balance (audit O2):
        # every account then has a computable expected balance.
        opening = balance if balance is not None else 0
    opened_at = str(data.get("opened_at") or "").strip() \
        or datetime.now().strftime("%Y-%m-%d")
    try:
        cur = db.execute(
            "INSERT INTO accounts (name, type, balance, opening_balance, "
            "opened_at, currency, notes) VALUES (?,?,?,?,?,?,?)",
            (name, type_, balance if balance is not None else 0,
             opening, opened_at,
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
    A rename needs no cascade: transactions store account_id, not
    the name, so the new name shows everywhere at once (the old
    TEXT account label is gone, audit R7)."""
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
    try:
        db.execute(
            f"UPDATE accounts SET {', '.join(k + ' = ?' for k in updates)} "
            f"WHERE id = ?",
            list(updates.values()) + [account_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": copy.ERR_ACCOUNT_NAME_EXISTS})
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
    return jsonify([_budget_dict(db, r) for r in rows])


def _budget_dict(db, row):
    """A budget row with its linked category ids + names attached
    (budget_categories, audit B20)."""
    d = dict(row)
    d["category_ids"] = budget_category_ids(db, d["id"])
    d["categories"] = budget_category_names(db, d["id"])
    return d


def _resolve_budget_categories(db, budget):
    """category_ids (preferred) or category names -> a list of
    transaction-kind category ids. Raises ValueError when a name or
    id is not a transaction category (audit D6)."""
    ids = list(budget.get("category_ids") or [])
    if not ids and budget.get("categories"):
        names = budget["categories"]
        if isinstance(names, str):
            # The old API took a comma-separated string; keep
            # accepting it.
            names = [n.strip() for n in names.split(",") if n.strip()]
        for name in names:
            cid = resolve_category_id(db, name, "transaction")
            if cid is None:
                raise ValueError(
                    f"no transaction category named '{name}'")
            ids.append(cid)
    for cid in ids:
        row = db.execute(
            "SELECT kind FROM categories WHERE id = ?", (cid,)).fetchone()
        if row is None:
            raise ValueError(copy.ERR_CATEGORY_NOT_FOUND)
        if row["kind"] != "transaction":
            raise ValueError(copy.ERR_CATEGORY_WRONG_KIND.format(
                kind="transaction"))
    return sorted(set(ids))


def _write_budget_categories(db, budget_id, category_ids):
    db.execute("DELETE FROM budget_categories WHERE budget_id = ?",
               (budget_id,))
    for cid in category_ids:
        db.execute(
            "INSERT INTO budget_categories (budget_id, category_id) "
            "VALUES (?, ?)", (budget_id, cid))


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
    try:
        category_ids = _resolve_budget_categories(db, budget)
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    cols = ["name", "daily_target", "pot_account_id",
            "rollover_account_id", "notes"]
    try:
        cur = db.execute(
            f"INSERT INTO budgets ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [budget[c] for c in cols])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": copy.ERR_BUDGET_NAME_EXISTS})
    _write_budget_categories(db, cur.lastrowid, category_ids)
    db.commit()
    row = db.execute("SELECT * FROM budgets WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(_budget_dict(db, row)), 201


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
    for key in ("name", "daily_target", "pot_account_id",
                "rollover_account_id", "notes"):
        if key in data:
            merged[key] = data.get(key)
    # Category links arrive as category_ids or category names.
    if "category_ids" in data or "categories" in data:
        merged["category_ids"] = data.get("category_ids")
        merged["categories"] = data.get("categories")
    budget = budget_from_input(merged, lambda d, k: d.get(k))
    if not budget.get("name"):
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    if not account_exists(db, budget.get("pot_account_id")):
        return api_error(400, {"error": copy.ERR_POT_NOT_FOUND})
    if not account_exists(db, budget.get("rollover_account_id")):
        return api_error(400, {"error": copy.ERR_ROLLOVER_NOT_FOUND})
    cols = ["name", "daily_target", "pot_account_id",
            "rollover_account_id", "notes"]
    try:
        db.execute(
            f"UPDATE budgets SET {', '.join(c + ' = ?' for c in cols)} "
            f"WHERE id = ?",
            [budget[c] for c in cols] + [budget_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": copy.ERR_BUDGET_NAME_EXISTS})
    if "category_ids" in data or "categories" in data:
        try:
            category_ids = _resolve_budget_categories(db, budget)
        except ValueError as e:
            db.rollback()
            return api_error(400, {"error": str(e)})
        _write_budget_categories(db, budget_id, category_ids)
    db.commit()
    row = db.execute("SELECT * FROM budgets WHERE id = ?",
                     (budget_id,)).fetchone()
    return jsonify(_budget_dict(db, row))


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
    name, payee, amount, due_day and payment_method (how it is paid),
    plus "paid" — the paid-this-month match, computed on read by
    payee + amount inside the month (audit C3/B19). ?month=YYYY-MM
    picks the month; default is the current month."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    month = request.args.get("month") or None
    if month and not valid_date(month + "-01"):
        return api_error(400, {"error": "month must be YYYY-MM"})
    try:
        return jsonify(bills_with_paid(db, month=month))
    except sqlite3.Error:
        return jsonify([])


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


@app.route("/api/bills/<int:bill_id>/mark-paid", methods=["POST"])
def api_bills_mark_paid(bill_id):
    """Manually correct a bill's paid-this-month match (audit B19):
    {"transaction_id": 13, "month": "2026-12"} records that the bill
    was paid by that transaction; {"transaction_id": null} clears
    the correction and goes back to the computed match. No new
    column — corrections live in settings (bill_paid_overrides)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM bills WHERE id = ?",
                     (bill_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_BILL_NOT_FOUND_API})
    month = str(data.get("month") or "").strip() \
        or datetime.now().strftime("%Y-%m")
    if not valid_date(month + "-01"):
        return api_error(400, {"error": "month must be YYYY-MM"})
    tx_id = as_int(data.get("transaction_id"))
    if tx_id is not None and db.execute(
            "SELECT 1 FROM transactions WHERE id = ?",
            (tx_id,)).fetchone() is None:
        return api_error(404, {"error": copy.ERR_TRANSACTION_NOT_FOUND_API})
    set_override(db, bill_id, month, tx_id)
    d = bill_dict(row)
    from ..services.bills import bill_paid_match
    d["paid"] = bill_paid_match(db, d, month=month)
    return jsonify(d)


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
    """List batches with computed stock (qty remaining, contents
    remaining, status). Filters: ?status=fresh|partially_used|used|
    expired, ?product_id=, ?shop_id=, ?category_id=. Batches are
    grouped by (product, expiry) in the product view, never merged
    (audit B8) — this list shows the individual batches."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    status = (request.args.get("status") or "").strip().lower()
    if status and status not in config.GROCERY_STATUSES:
        return api_error(400, {"error": copy.ERR_INVALID_STATUS_API})
    product_id = as_int(request.args.get("product_id"))
    shop_id = as_int(request.args.get("shop_id"))
    category_id = as_int(request.args.get("category_id"))
    q = ("SELECT b.id FROM grocery_batches b")
    conds = []
    params = []
    if category_id:
        q += " JOIN products p ON p.id = b.product_id"
        conds.append("p.category_id = ?")
        params.append(category_id)
    if product_id:
        conds.append("b.product_id = ?")
        params.append(product_id)
    if shop_id:
        conds.append("b.shop_id = ?")
        params.append(shop_id)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += (" ORDER BY b.expiry_date IS NULL, b.expiry_date ASC, "
          "b.created_at DESC")
    batches = [batch_stock(db, r["id"])
               for r in db.execute(q, params).fetchall()]
    if status:
        # Filter on the London-date status, not the view's UTC one —
        # the two can differ around midnight (see london_today()).
        batches = [b for b in batches if b and b["status"] == status]
    return jsonify([b for b in batches if b])


@app.route("/api/groceries", methods=["POST"])
def api_groceries_add():
    """Create a batch: {"product_id" | "product_name", "qty_bought",
    "unit", "price_per_unit", "expiry_date", ...}. The product is
    resolved search-then-create (an exact name match reuses it);
    the shop resolves through aliases, or is created on an exact
    typed name. Accepts the legacy shape FRIDAY posts (name,
    quantity, store, price) — it resolves to the same batch.
    A past expiry date warns, it does not block (audit B22)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    item = grocery_from_input(data, lambda d, k: d.get(k))
    if not item.get("product_id") and not item.get("product_name"):
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    db = get_db()
    try:
        batch, warning, info = create_batch(db, item)
    except (ValueError, LookupError) as e:
        return api_error(400, {"error": str(e)})
    out = dict(batch)
    if warning:
        out["warning"] = warning
    out["product"] = info["product"]
    out["created_product"] = info["created_product"]
    return jsonify(out), 201


@app.route("/api/groceries/expiring", methods=["GET"])
def api_groceries_expiring():
    """Batches with stock left, grouped by expiry urgency — for the
    Overview panel and the scheduled daily reminder. Groups:
    expired, today, tomorrow, this_week (in 2-7 days), no_expiry.
    Each batch carries days_left (London dates)."""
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


@app.route("/api/groceries/counts", methods=["GET"])
def api_groceries_counts():
    """Per-shop and per-category counts for the Groceries tab."""
    err = api_auth()
    if err:
        return api_error(*err)
    return jsonify(grocery_counts(get_db()))


@app.route("/api/groceries/waste", methods=["GET"])
def api_groceries_waste():
    """Waste maths for one month (?month=YYYY-MM, default current):
    expired + wasted events valued at the batch price. A missing
    price never silently reads as £0 — the display is "£X + N items
    with no price" (audit B17)."""
    err = api_auth()
    if err:
        return api_error(*err)
    month = request.args.get("month") or None
    if month and not valid_date(month + "-01"):
        return api_error(400, {"error": "month must be YYYY-MM"})
    return jsonify(waste_summary(get_db(), month))


@app.route("/api/groceries/auto-expire", methods=["POST"])
def api_groceries_auto_expire():
    """The nightly auto-expire run (design §13): every batch whose
    expiry date passed gets one `expired` event for whatever is
    left (audit B9 — a half-used batch only expires what's left).
    FRIDAY calls this once a day, just after midnight, alongside
    the rollover. ?day=YYYY-MM-DD runs it for a given day."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    day = (request.args.get("day") or "").strip()
    today = None
    if day:
        if not valid_date(day):
            return api_error(400, {"error": copy.ERR_INVALID_DATE})
        today = datetime.strptime(day, "%Y-%m-%d").date()
    expired = auto_expire(db, today=today)
    day = (today or datetime.now().date()).strftime("%Y-%m-%d")
    return jsonify({"day": day, "expired": expired,
                    "count": len(expired)})


@app.route("/api/groceries/<int:batch_id>", methods=["GET"])
@login_required
def api_groceries_get(batch_id):
    """One batch with computed stock, its event history, and its
    product's batches grouped by expiry (browser session auth, not
    the API key — for the linked-record pop-up)."""
    db = get_db()
    batch = batch_stock(db, batch_id)
    if batch is None:
        return api_error(404, {"error": copy.ERR_ITEM_NOT_FOUND_API})
    batch["events"] = [dict(r) for r in db.execute(
        "SELECT e.*, w.label AS reason_label FROM grocery_events e "
        "LEFT JOIN waste_reasons w ON w.id = e.reason_id "
        "WHERE e.batch_id = ? ORDER BY e.event_date DESC, e.id DESC",
        (batch_id,)).fetchall()]
    batch["product_batches"] = product_batches_grouped(
        db, batch["product_id"])
    if batch.get("purchase_id"):
        p = db.execute(
            "SELECT id, merchant, amount, tx_date, account_id "
            "FROM transactions WHERE id = ?",
            (batch["purchase_id"],)).fetchone()
        batch["purchase"] = dict(p) if p else None
    return jsonify(batch)


@app.route("/api/groceries/<int:batch_id>", methods=["PATCH"])
def api_groceries_update(batch_id):
    """Edit a batch (qty bought, unit, price, dates, storage, shop,
    purchase). Stock and status are computed — they are never
    edited here; use the event endpoints to move stock."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM grocery_batches WHERE id = ?",
                     (batch_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_ITEM_NOT_FOUND_API})
    updates = {}
    if "qty_bought" in data:
        qty = num(data.get("qty_bought"))
        if qty is None or qty <= 0:
            return api_error(400, {"error": copy.ERR_BATCH_QTY})
        updates["qty_bought"] = qty
    if "unit" in data:
        unit = str(data.get("unit") or "").strip() or None
        if unit and unit not in config.UNITS:
            unit = "other"
        updates["unit"] = unit
    if "price_per_unit" in data:
        updates["price_per_unit"] = num(data.get("price_per_unit"))
    if "pack_date" in data:
        updates["pack_date"] = valid_date(data.get("pack_date"))
    if "expiry_date" in data:
        updates["expiry_date"] = valid_date(data.get("expiry_date"))
    if "storage" in data:
        storage = str(data.get("storage") or "").strip().lower() or None
        if storage and storage not in config.GROCERY_STORAGE:
            storage = "other"
        updates["storage"] = storage
    if "notes" in data:
        updates["notes"] = str(data.get("notes") or "").strip() or None
    if "shop_id" in data:
        shop_id = as_int(data.get("shop_id"))
        if shop_id is not None and db.execute(
                "SELECT 1 FROM shops WHERE id = ?",
                (shop_id,)).fetchone() is None:
            return api_error(400, {"error": copy.ERR_SHOP_NOT_FOUND})
        updates["shop_id"] = shop_id
    if "purchase_id" in data:
        pid = as_int(data.get("purchase_id"))
        if not purchase_exists(db, pid):
            return api_error(400, {"error": copy.ERR_LINKED_PURCHASE_NOT_FOUND_API})
        updates["purchase_id"] = pid
    if not updates:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    db.execute(
        f"UPDATE grocery_batches SET {', '.join(k + ' = ?' for k in updates)} "
        f"WHERE id = ?",
        list(updates.values()) + [batch_id],
    )
    db.commit()
    return jsonify(batch_stock(db, batch_id))


@app.route("/api/groceries/<int:batch_id>", methods=["DELETE"])
def api_groceries_delete(batch_id):
    """Delete a batch — only when it has no stock events (deleting
    one would erase its history). Use "throw away" for a batch that
    was used or wasted."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM grocery_batches WHERE id = ?",
                     (batch_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_ITEM_NOT_FOUND_API})
    events = db.execute(
        "SELECT COUNT(*) c FROM grocery_events WHERE batch_id = ?",
        (batch_id,)).fetchone()["c"]
    if events:
        return api_error(400, {"error": "batch has stock events — "
                                        "throw it away instead of "
                                        "deleting it"})
    db.execute("DELETE FROM grocery_batches WHERE id = ?", (batch_id,))
    db.commit()
    return jsonify({"deleted": batch_id})


def _event_response(db, batch_id, fn, **kwargs):
    """Run a stock-event service call and shape the response: the
    event plus the batch with its resulting remaining."""
    try:
        event, after = fn(db, batch_id, **kwargs)
    except (ValueError, LookupError) as e:
        return api_error(400, {"error": str(e)})
    if event is None:
        return jsonify({"batch": after, "event": None,
                        "note": "nothing left to move"})
    return jsonify({"event": event, "batch": after})


@app.route("/api/groceries/<int:batch_id>/use", methods=["POST"])
def api_groceries_use(batch_id):
    """Use some: {"qty": 2, "unit": "egg"} — the unit must be the
    batch unit or the contents unit, qty no more than what is left
    (audit B5/B16). Without a unit, defaults to the contents unit
    when the product has pack contents. Returns the event and the
    batch with its resulting remaining."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    return _event_response(
        get_db(), batch_id, use_some, qty=data.get("qty"),
        unit=(str(data.get("unit")) if data.get("unit") else None),
        calorie_entry_id=as_int(data.get("calorie_entry_id")),
        event_date=valid_date(data.get("event_date")),
        created_by=str(data.get("created_by") or "Wenura").strip()
        or "Wenura",
        confirm_expired=bool(data.get("confirm_expired")))


@app.route("/api/groceries/<int:batch_id>/use-all", methods=["POST"])
def api_groceries_use_all(batch_id):
    """Mark all used: one event for everything left, in the batch unit."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    return _event_response(
        get_db(), batch_id, mark_all_used,
        calorie_entry_id=as_int(data.get("calorie_entry_id")),
        event_date=valid_date(data.get("event_date")),
        created_by=str(data.get("created_by") or "Wenura").strip()
        or "Wenura")


@app.route("/api/groceries/<int:batch_id>/throw-away", methods=["POST"])
def api_groceries_throw_away(batch_id):
    """Expired / throw away: {"reason_id": 3, "reason_note": "..."} —
    one event for everything left, with a waste reason (audit §7)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    return _event_response(
        get_db(), batch_id, throw_away,
        reason_id=as_int(data.get("reason_id")),
        reason_note=str(data.get("reason_note") or "").strip() or None,
        event_date=valid_date(data.get("event_date")),
        created_by=str(data.get("created_by") or "Wenura").strip()
        or "Wenura")


@app.route("/api/groceries/<int:batch_id>/event", methods=["POST"])
def api_groceries_event(batch_id):
    """Generic stock event: {"event_type": "used"|"expired"|"wasted"|
    "returned"|"adjusted", "qty", "unit", ...}. A 'returned' event
    pairs with a negative transaction (kind='refund', audit B10)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    return _event_response(
        get_db(), batch_id, add_event,
        event_type=str(data.get("event_type") or "").strip().lower(),
        qty=data.get("qty"),
        unit=str(data.get("unit") or "").strip() or None,
        reason_id=as_int(data.get("reason_id")),
        reason_note=str(data.get("reason_note") or "").strip() or None,
        calorie_entry_id=as_int(data.get("calorie_entry_id")),
        event_date=valid_date(data.get("event_date")),
        created_by=str(data.get("created_by") or "Wenura").strip()
        or "Wenura",
        confirm_expired=bool(data.get("confirm_expired")))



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
    cols = ["work_date", "start_time", "end_time",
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
    "bill_paid_overrides",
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
    if "bill_paid_overrides" in data:
        v = data.get("bill_paid_overrides")
        if isinstance(v, dict):
            data = dict(data)
            data["bill_paid_overrides"] = json.dumps(v)
        elif isinstance(v, str):
            try:
                parsed = json.loads(v or "{}")
            except json.JSONDecodeError:
                return api_error(400, {"error": "bill_paid_overrides must be a JSON object"})
            if not isinstance(parsed, dict):
                return api_error(400, {"error": "bill_paid_overrides must be a JSON object"})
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
        "SELECT COUNT(*) c FROM grocery_batch_stock "
        "WHERE qty_remaining > 0").fetchone()["c"]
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
            "grocery_batches": db.execute("SELECT COUNT(*) c FROM grocery_batches").fetchone()["c"],
        },
    })




# ----------------------------------------------------------------------
# Shops / categories (v11) — one list each, shared across the app.
# ----------------------------------------------------------------------

@app.route("/api/shops", methods=["GET"])
def api_shops_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    active_only = (request.args.get("active") or "").strip() != "0"
    q = "SELECT * FROM shops"
    if active_only:
        q += " WHERE is_active = 1"
    q += " ORDER BY name"
    return jsonify([shop_dict(db, r)
                    for r in db.execute(q).fetchall()])


@app.route("/api/shops", methods=["POST"])
def api_shops_add():
    """Create-via-match (audit B18): an exact name (or alias) match
    reuses the shop; otherwise a new shop is created. Returns the
    shop plus "created" so the caller knows which happened."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    kind = str(data.get("kind") or "").strip().lower() or None
    if kind and kind not in config.SHOP_KINDS:
        kind = "other"
    db = get_db()
    shop_id, created, _s = get_or_create_shop(db, name, kind)
    row = db.execute("SELECT * FROM shops WHERE id = ?",
                     (shop_id,)).fetchone()
    out = shop_dict(db, row)
    out["created"] = created
    return jsonify(out), 201 if created else 200


@app.route("/api/shops/resolve", methods=["GET"])
def api_shops_resolve():
    """Resolve merchant text to a shop (aliases, then names) without
    creating anything. ?merchant=TESCO STORES 1234 -> Tesco."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    shop_id, match, suggestion = resolve_shop(
        db, request.args.get("merchant") or "")
    return jsonify({"shop_id": shop_id, "match": match,
                    "suggestion": suggestion})


@app.route("/api/shops/<int:shop_id>", methods=["GET"])
def api_shops_get(shop_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM shops WHERE id = ?",
                     (shop_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_SHOP_NOT_FOUND})
    return jsonify(shop_dict(db, row))


@app.route("/api/shops/<int:shop_id>", methods=["PATCH"])
def api_shops_update(shop_id):
    """Rename a shop — it renames everywhere at once, because
    transactions and batches store the shop's id, not its name
    (audit B13). Aliases live in the DB, so matching follows the
    rename too."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM shops WHERE id = ?",
                     (shop_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_SHOP_NOT_FOUND})
    updates = {}
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
        updates["name"] = name
    if "kind" in data:
        kind = str(data.get("kind") or "").strip().lower() or None
        if kind and kind not in config.SHOP_KINDS:
            kind = "other"
        updates["kind"] = kind
    if "notes" in data:
        updates["notes"] = str(data.get("notes") or "").strip() or None
    if not updates:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    try:
        db.execute(
            f"UPDATE shops SET {', '.join(k + ' = ?' for k in updates)} "
            f"WHERE id = ?",
            list(updates.values()) + [shop_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a shop with that name already "
                                        "exists"})
    db.commit()
    row = db.execute("SELECT * FROM shops WHERE id = ?",
                     (shop_id,)).fetchone()
    return jsonify(shop_dict(db, row))


@app.route("/api/shops/<int:shop_id>", methods=["DELETE"])
def api_shops_delete(shop_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        delete_shop(db, shop_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_SHOP_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify({"deleted": shop_id})


@app.route("/api/shops/<int:shop_id>/retire", methods=["POST"])
def api_shops_retire(shop_id):
    """Retire a shop (is_active=0): it vanishes from pickers, but
    history keeps working because the links stay."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM shops WHERE id = ?",
                     (shop_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_SHOP_NOT_FOUND})
    db.execute("UPDATE shops SET is_active = 0 WHERE id = ?", (shop_id,))
    db.commit()
    row = db.execute("SELECT * FROM shops WHERE id = ?",
                     (shop_id,)).fetchone()
    return jsonify(shop_dict(db, row))


@app.route("/api/shops/<int:shop_id>/aliases", methods=["POST"])
def api_shops_alias_add(shop_id):
    """Record a receipt spelling for a shop (audit C2), e.g.
    "TESCO STORES 1234" means Tesco."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        row = add_shop_alias(db, shop_id,
                             str(data.get("alias") or ""))
    except LookupError:
        return api_error(404, {"error": copy.ERR_SHOP_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(row), 201


@app.route("/api/shops/<int:shop_id>/aliases", methods=["GET"])
def api_shops_alias_list(shop_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    if db.execute("SELECT 1 FROM shops WHERE id = ?",
                  (shop_id,)).fetchone() is None:
        return api_error(404, {"error": copy.ERR_SHOP_NOT_FOUND})
    return jsonify([dict(r) for r in db.execute(
        "SELECT * FROM shop_aliases WHERE shop_id = ? ORDER BY alias",
        (shop_id,)).fetchall()])


# ----------------------------------------------------------------------
# Categories (v11) — one list, three kinds, enforced in the service.
# ----------------------------------------------------------------------

@app.route("/api/categories", methods=["GET"])
def api_categories_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    q = "SELECT * FROM categories"
    params = []
    kind = (request.args.get("kind") or "").strip().lower()
    if kind:
        if kind not in ("grocery", "transaction", "food"):
            return api_error(400, {"error": copy.ERR_CATEGORY_KIND})
        q += " WHERE kind = ?"
        params.append(kind)
    if (request.args.get("active") or "").strip() != "0":
        q += " AND is_active = 1" if params else " WHERE is_active = 1"
    q += " ORDER BY kind, name"
    return jsonify([category_dict(db, r)
                    for r in db.execute(q, params).fetchall()])


@app.route("/api/categories", methods=["POST"])
def api_categories_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    kind = str(data.get("kind") or "").strip().lower()
    if not name:
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    if kind not in ("grocery", "transaction", "food"):
        return api_error(400, {"error": copy.ERR_CATEGORY_KIND})
    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO categories (name, kind, colour) VALUES (?,?,?)",
            (name, kind,
             str(data.get("colour") or "").strip() or None))
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a category with that name "
                                        "already exists for this kind"})
    db.commit()
    row = db.execute("SELECT * FROM categories WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(category_dict(db, row)), 201


@app.route("/api/categories/<int:category_id>", methods=["GET"])
def api_categories_get(category_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM categories WHERE id = ?",
                     (category_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_CATEGORY_NOT_FOUND})
    return jsonify(category_dict(db, row))


@app.route("/api/categories/<int:category_id>", methods=["PATCH"])
def api_categories_update(category_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM categories WHERE id = ?",
                     (category_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_CATEGORY_NOT_FOUND})
    updates = {}
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
        updates["name"] = name
    if "colour" in data:
        updates["colour"] = str(data.get("colour") or "").strip() or None
    if not updates:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    try:
        db.execute(
            f"UPDATE categories SET {', '.join(k + ' = ?' for k in updates)} "
            f"WHERE id = ?",
            list(updates.values()) + [category_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a category with that name "
                                        "already exists for this kind"})
    db.commit()
    row = db.execute("SELECT * FROM categories WHERE id = ?",
                     (category_id,)).fetchone()
    return jsonify(category_dict(db, row))


@app.route("/api/categories/<int:category_id>", methods=["DELETE"])
def api_categories_delete(category_id):
    """Hard delete only when nothing references the row (audit B14);
    otherwise retire it — the API refuses and says so."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        delete_category(db, category_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_CATEGORY_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify({"deleted": category_id})


@app.route("/api/categories/<int:category_id>/retire", methods=["POST"])
def api_categories_retire(category_id):
    """Retire a category (is_active=0) — the safe delete (audit B14)."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        out = retire_category(db, category_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_CATEGORY_NOT_FOUND})
    return jsonify(out)


# ----------------------------------------------------------------------
# Products / batches (v11) — what a thing is, and each purchase of it.
# ----------------------------------------------------------------------

@app.route("/api/products", methods=["GET"])
def api_products_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    q = request.args.get("q") or ""
    category_id = as_int(request.args.get("category_id"))
    if q:
        rows = find_products(db, q, limit=50)
        if category_id:
            rows = [r for r in rows if r.get("category_id") == category_id]
        return jsonify(rows)
    sql = "SELECT * FROM products"
    params = []
    if category_id:
        sql += " WHERE category_id = ?"
        params.append(category_id)
    sql += " ORDER BY name"
    return jsonify([dict(r) for r in db.execute(sql, params).fetchall()])


@app.route("/api/products", methods=["POST"])
def api_products_add():
    """Search-then-create (audit B7/B23): an exact name match returns
    the existing product (no duplicate); otherwise a new product is
    created, with any contains-matches listed as candidates so the
    caller can merge if it was a near-duplicate."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        product, created, candidates = create_product(db, {
            "name": data.get("name"),
            "brand": data.get("brand"),
            "category_id": as_int(data.get("category_id")),
            "food_id": as_int(data.get("food_id")),
            "barcode": data.get("barcode"),
            "default_unit": data.get("default_unit"),
            "pack_contents_qty": data.get("pack_contents_qty"),
            "pack_contents_unit": data.get("pack_contents_unit"),
            "notes": data.get("notes")})
    except (ValueError, LookupError) as e:
        return api_error(400, {"error": str(e)})
    out = product_dict(db, product)
    out["created"] = created
    out["candidates"] = candidates
    return jsonify(out), 201 if created else 200


@app.route("/api/products/by-barcode", methods=["GET"])
def api_products_by_barcode():
    """A barcode -> product (own barcode, then product_barcodes)."""
    err = api_auth()
    if err:
        return api_error(*err)
    barcode = (request.args.get("barcode") or "").strip()
    if not barcode:
        return api_error(400, {"error": copy.ERR_BARCODE_REQUIRED})
    product = find_product_by_barcode(get_db(), barcode)
    if product is None:
        return api_error(404, {"error": copy.ERR_NO_MATCH})
    return jsonify(product_dict(get_db(), product))


@app.route("/api/products/<int:product_id>", methods=["GET"])
def api_products_get(product_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM products WHERE id = ?",
                     (product_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_PRODUCT_NOT_FOUND})
    out = product_dict(db, row)
    out["batches_grouped"] = product_batches_grouped(db, product_id)
    return jsonify(out)


@app.route("/api/products/<int:product_id>", methods=["PATCH"])
def api_products_update(product_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM products WHERE id = ?",
                     (product_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_PRODUCT_NOT_FOUND})
    updates = {}
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
        updates["name"] = name
    for key in ("brand", "default_unit", "pack_contents_unit", "notes"):
        if key in data:
            updates[key] = str(data.get(key) or "").strip() or None
    if "category_id" in data:
        cid = as_int(data.get("category_id"))
        if cid is not None:
            cat = db.execute("SELECT kind FROM categories WHERE id = ?",
                             (cid,)).fetchone()
            if cat is None:
                return api_error(400, {"error": copy.ERR_CATEGORY_NOT_FOUND})
            if cat["kind"] != "grocery":
                return api_error(400, {"error": copy.ERR_CATEGORY_WRONG_KIND.format(kind="grocery")})
        updates["category_id"] = cid
    if "food_id" in data:
        fid = as_int(data.get("food_id"))
        if fid is not None and db.execute(
                "SELECT 1 FROM foods WHERE id = ?", (fid,)).fetchone() \
                is None:
            return api_error(400, {"error": copy.ERR_FOOD_NOT_FOUND})
        updates["food_id"] = fid
    if "barcode" in data:
        updates["barcode"] = str(data.get("barcode") or "").strip() or None
    if "pack_contents_qty" in data:
        updates["pack_contents_qty"] = num(data.get("pack_contents_qty"))
    if not updates:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    db.execute(
        f"UPDATE products SET {', '.join(k + ' = ?' for k in updates)} "
        f"WHERE id = ?",
        list(updates.values()) + [product_id])
    db.commit()
    row = db.execute("SELECT * FROM products WHERE id = ?",
                     (product_id,)).fetchone()
    return jsonify(product_dict(db, row))


@app.route("/api/products/<int:product_id>", methods=["DELETE"])
def api_products_delete(product_id):
    """Delete a product only when no batch or recipe ingredient
    references it; otherwise merge it into the surviving product."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM products WHERE id = ?",
                     (product_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_PRODUCT_NOT_FOUND})
    refs = db.execute(
        "SELECT COUNT(*) c FROM grocery_batches WHERE product_id = ?",
        (product_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM recipe_ingredients WHERE product_id = ?",
        (product_id,)).fetchone()["c"]
    if refs:
        return api_error(400, {"error": copy.ERR_PRODUCT_REFERENCED})
    db.execute("DELETE FROM product_barcodes WHERE product_id = ?",
               (product_id,))
    db.execute("DELETE FROM products WHERE id = ?", (product_id,))
    db.commit()
    return jsonify({"deleted": product_id})


@app.route("/api/products/merge", methods=["POST"])
def api_products_merge():
    """Merge two products (audit B7/B23): {"keep_id", "drop_id"}.
    Batches, barcodes and recipe ingredients are re-pointed at the
    surviving product, then the duplicate is deleted."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    keep_id = as_int(data.get("keep_id"))
    drop_id = as_int(data.get("drop_id"))
    if keep_id is None or drop_id is None:
        return api_error(400, {"error": "keep_id and drop_id are required"})
    db = get_db()
    try:
        out = merge_products(db, keep_id, drop_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_PRODUCT_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(out)


@app.route("/api/products/<int:product_id>/barcodes", methods=["POST"])
def api_products_barcode_add(product_id):
    """Add another barcode for a product (audit B1 — one product,
    several barcodes, one per shop)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    barcode = str(data.get("barcode") or "").strip()
    if not barcode:
        return api_error(400, {"error": copy.ERR_BARCODE_REQUIRED})
    db = get_db()
    if db.execute("SELECT 1 FROM products WHERE id = ?",
                  (product_id,)).fetchone() is None:
        return api_error(404, {"error": copy.ERR_PRODUCT_NOT_FOUND})
    shop_id = as_int(data.get("shop_id"))
    if shop_id is not None and db.execute(
            "SELECT 1 FROM shops WHERE id = ?", (shop_id,)).fetchone() \
            is None:
        return api_error(400, {"error": copy.ERR_SHOP_NOT_FOUND})
    cur = db.execute(
        "INSERT OR IGNORE INTO product_barcodes "
        "(product_id, barcode, shop_id) VALUES (?,?,?)",
        (product_id, barcode, shop_id))
    db.commit()
    row = db.execute(
        "SELECT * FROM product_barcodes WHERE product_id = ? "
        "AND barcode = ?", (product_id, barcode)).fetchone()
    return jsonify(dict(row)), 201 if cur.rowcount else 200


@app.route("/api/waste-reasons", methods=["GET"])
def api_waste_reasons_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    active_only = (request.args.get("active") or "").strip() != "0"
    q = "SELECT * FROM waste_reasons"
    if active_only:
        q += " WHERE is_active = 1"
    q += " ORDER BY id"
    return jsonify([dict(r) for r in db.execute(q).fetchall()])


@app.route("/api/waste-reasons", methods=["POST"])
def api_waste_reasons_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    label = str(data.get("label") or "").strip()
    if not label:
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    db = get_db()
    try:
        cur = db.execute("INSERT INTO waste_reasons (label) VALUES (?)",
                         (label,))
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a waste reason with that "
                                        "label already exists"})
    db.commit()
    row = db.execute("SELECT * FROM waste_reasons WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


# ----------------------------------------------------------------------
# Foods library + barcode lookup (v11).
# ----------------------------------------------------------------------

@app.route("/api/foods", methods=["GET"])
def api_foods_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    q = request.args.get("q") or ""
    if q:
        return jsonify(search_foods(db, q, limit=50))
    rows = db.execute(
        "SELECT * FROM foods WHERE is_active = 1 ORDER BY name").fetchall()
    return jsonify([food_dict(db, r) for r in rows])


@app.route("/api/foods", methods=["POST"])
def api_foods_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        food, created = create_food(db, {
            **data,
            "category_id": as_int(data.get("category_id"))})
    except (ValueError, LookupError) as e:
        return api_error(400, {"error": str(e)})
    return jsonify(food), 201 if created else 200


@app.route("/api/foods/lookup", methods=["GET"])
def api_foods_lookup():
    """Generic ingredient lookup, in order: own foods, then CoFID,
    then Open Food Facts search. ?q=egg"""
    err = api_auth()
    if err:
        return api_error(*err)
    q = (request.args.get("q") or "").strip()
    if not q:
        return api_error(400, {"error": "q is required"})
    return jsonify(lookup_food_name(get_db(), q))


@app.route("/api/foods/lookup-barcode", methods=["POST"])
def api_foods_lookup_barcode():
    """Barcode lookup, local-first: own products, then own foods,
    then Open Food Facts (cached in foods). Unknown -> a food with
    NULL macros + confidence 'unknown', flagged needs_review."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    barcode = str(data.get("barcode") or "").strip()
    if not barcode:
        return api_error(400, {"error": copy.ERR_BARCODE_REQUIRED})
    db = get_db()
    result = lookup_barcode(db, barcode)
    if result["source"] == "unknown":
        food, _created = create_unknown_food(
            db, barcode, name=data.get("name"))
        return jsonify({"source": "unknown", "food": food,
                        "needs_review": True})
    if result["source"] == "product":
        return jsonify({"source": "product",
                        "product": result["product"]})
    return jsonify(result)


@app.route("/api/foods/from-cofid", methods=["POST"])
def api_foods_from_cofid():
    """Import one CoFID row into the foods library. {"code": "13-145"}"""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    code = str(data.get("code") or "").strip()
    if not code:
        return api_error(400, {"error": "code is required"})
    db = get_db()
    try:
        food, created = food_from_cofid(db, code)
    except LookupError as e:
        return api_error(404, {"error": str(e)})
    return jsonify(food), 201 if created else 200


@app.route("/api/cofid/search", methods=["GET"])
def api_cofid_search():
    """Search the local CoFID import (generic ingredients)."""
    err = api_auth()
    if err:
        return api_error(*err)
    q = (request.args.get("q") or "").strip()
    if not q:
        return api_error(400, {"error": "q is required"})
    return jsonify(cofid_search(get_db(), q))


@app.route("/api/foods/<int:food_id>", methods=["GET"])
def api_foods_get(food_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM foods WHERE id = ?",
                     (food_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_FOOD_NOT_FOUND})
    return jsonify(food_dict(db, row))


@app.route("/api/foods/<int:food_id>", methods=["PATCH"])
def api_foods_update(food_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM foods WHERE id = ?",
                     (food_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_FOOD_NOT_FOUND})
    updates = {}
    for key in ("name", "brand", "serving_unit", "allergens",
                "confidence", "nutrition_source", "notes"):
        if key in data:
            updates[key] = str(data.get(key) or "").strip() or None
    for key in ("serving_qty", "kcal_per_100g", "protein_per_100g",
                "carbs_per_100g", "sugars_per_100g", "fat_per_100g",
                "saturated_fat_per_100g", "fibre_per_100g",
                "sodium_per_100g", "kcal_per_serving",
                "protein_per_serving", "carbs_per_serving",
                "sugars_per_serving", "fat_per_serving",
                "saturated_fat_per_serving", "fibre_per_serving",
                "sodium_per_serving"):
        if key in data:
            updates[key] = num(data.get(key))
    if "category_id" in data:
        cid = as_int(data.get("category_id"))
        if cid is not None:
            cat = db.execute("SELECT kind FROM categories WHERE id = ?",
                             (cid,)).fetchone()
            if cat is None:
                return api_error(400, {"error": copy.ERR_CATEGORY_NOT_FOUND})
            if cat["kind"] != "food":
                return api_error(400, {"error": copy.ERR_CATEGORY_WRONG_KIND.format(kind="food")})
        updates["category_id"] = cid
    if "barcode" in data:
        updates["barcode"] = str(data.get("barcode") or "").strip() or None
    if "salt_per_100g" in data and updates.get("sodium_per_100g") is None \
            and "sodium_per_100g" not in data:
        salt = num(data.get("salt_per_100g"))
        if salt is not None:
            updates["sodium_per_100g"] = salt * 400
    if "salt_per_serving" in data \
            and updates.get("sodium_per_serving") is None \
            and "sodium_per_serving" not in data:
        salt = num(data.get("salt_per_serving"))
        if salt is not None:
            updates["sodium_per_serving"] = salt * 400
    if not updates:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    if "name" in updates and not updates["name"]:
        return api_error(400, {"error": copy.ERR_NAME_REQUIRED})
    try:
        db.execute(
            f"UPDATE foods SET {', '.join(k + ' = ?' for k in updates)} "
            f"WHERE id = ?",
            list(updates.values()) + [food_id])
    except sqlite3.IntegrityError:
        return api_error(400, {"error": "a food with that barcode "
                                        "already exists"})
    db.commit()
    row = db.execute("SELECT * FROM foods WHERE id = ?",
                     (food_id,)).fetchone()
    return jsonify(food_dict(db, row))


@app.route("/api/foods/<int:food_id>", methods=["DELETE"])
def api_foods_delete(food_id):
    """Delete a food only when nothing references it (audit B15);
    otherwise retire it."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        delete_food(db, food_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_FOOD_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify({"deleted": food_id})


@app.route("/api/foods/<int:food_id>/retire", methods=["POST"])
def api_foods_retire(food_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    try:
        out = retire_food(db, food_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_FOOD_NOT_FOUND})
    return jsonify(out)


# ----------------------------------------------------------------------
# Saved configs + recipes (v11) — one-tap re-logging.
# ----------------------------------------------------------------------

@app.route("/api/configs", methods=["GET"])
def api_configs_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    active_only = (request.args.get("active") or "").strip() != "0"
    q = "SELECT * FROM saved_configs"
    if active_only:
        q += " WHERE is_active = 1"
    q += " ORDER BY name"
    return jsonify([config_dict(db, r)
                    for r in db.execute(q).fetchall()])


@app.route("/api/configs", methods=["POST"])
def api_configs_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        out = create_config(db, data)
    except (ValueError, LookupError) as e:
        return api_error(400, {"error": str(e)})
    return jsonify(out), 201


@app.route("/api/configs/<int:config_id>", methods=["GET"])
def api_configs_get(config_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM saved_configs WHERE id = ?",
                     (config_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_CONFIG_NOT_FOUND})
    return jsonify(config_dict(db, row))


@app.route("/api/configs/<int:config_id>", methods=["PATCH"])
def api_configs_update(config_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    fields = {}
    for key in ("name", "food_id", "brand", "outlet", "size_portion",
                "kcal", "protein_g", "carbs_g", "sugars_g", "fat_g",
                "saturated_fat_g", "fibre_g", "sodium_mg", "allergens",
                "price_listed", "confidence", "nutrition_source",
                "is_active"):
        if key in data:
            fields[key] = data.get(key)
    if "salt_g" in data and "sodium_mg" not in data:
        salt = num(data.get("salt_g"))
        if salt is not None:
            fields["sodium_mg"] = salt * 400
    if "addons" in data:
        fields["addons"] = data.get("addons")
    if not fields:
        return api_error(400, {"error": copy.ERR_NOTHING_TO_UPDATE})
    try:
        out = update_config(db, config_id, fields)
    except LookupError:
        return api_error(404, {"error": copy.ERR_CONFIG_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(out)


@app.route("/api/configs/<int:config_id>", methods=["DELETE"])
def api_configs_delete(config_id):
    """Retire a config (is_active=0) — history keeps working off its
    own totals, so there is no hard delete for configs."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM saved_configs WHERE id = ?",
                     (config_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_CONFIG_NOT_FOUND})
    db.execute("UPDATE saved_configs SET is_active = 0 WHERE id = ?",
               (config_id,))
    db.commit()
    return jsonify(config_dict(db, db.execute(
        "SELECT * FROM saved_configs WHERE id = ?",
        (config_id,)).fetchone()))


@app.route("/api/configs/<int:config_id>/log", methods=["POST"])
def api_configs_log(config_id):
    """One-tap re-log: {"entry_date", "time_eaten", "price_listed"
    (pre-filled, editable), "qty", "confirm_duplicate"}. Money stays
    separate — no transaction is created. When the config was
    already logged today and confirm_duplicate is not set, nothing
    is created and the flag is returned instead (audit B11)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        out = log_from_config(
            db, config_id,
            entry_date=str(data.get("entry_date") or "").strip()
            or None,
            time_eaten=str(data.get("time_eaten") or "").strip() or None,
            price_listed=num(data.get("price_listed")),
            qty=num(data.get("qty")) or 1,
            confirm_duplicate=bool(data.get("confirm_duplicate")))
    except LookupError:
        return api_error(404, {"error": copy.ERR_CONFIG_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    if not out["created"]:
        return jsonify({"created": False,
                        "already_logged": out["already_logged"],
                        "needs_confirm": True}), 200
    out["entry"] = entry_dict(db, out["entry"])
    return jsonify(out), 201


@app.route("/api/configs/<int:config_id>/verify", methods=["POST"])
def api_configs_verify(config_id):
    """A new verified total for a config: {"kcal": 640}. Returns the
    B6 flag when it disagrees with the saved total by more than 10%
    — "update it?" — without changing anything."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM saved_configs WHERE id = ?",
                     (config_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_CONFIG_NOT_FOUND})
    flag = check_config_change(dict(row), num(data.get("kcal")))
    return jsonify({"config_id": config_id,
                    "saved_kcal": row["kcal"],
                    "new_kcal": num(data.get("kcal")),
                    "flag": flag})


@app.route("/api/recipes", methods=["GET"])
def api_recipes_list():
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    rows = db.execute("SELECT * FROM recipes ORDER BY name").fetchall()
    return jsonify([recipe_dict(db, r) for r in rows])


@app.route("/api/recipes", methods=["POST"])
def api_recipes_add():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        out = create_recipe(db, data)
    except (ValueError, LookupError) as e:
        return api_error(400, {"error": str(e)})
    return jsonify(out), 201


@app.route("/api/recipes/<int:recipe_id>", methods=["GET"])
def api_recipes_get(recipe_id):
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM recipes WHERE id = ?",
                     (recipe_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_RECIPE_NOT_FOUND})
    return jsonify(recipe_dict(db, row))


@app.route("/api/recipes/<int:recipe_id>", methods=["PATCH"])
def api_recipes_update(recipe_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        out = update_recipe(db, recipe_id, data)
    except LookupError:
        return api_error(404, {"error": copy.ERR_RECIPE_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(out)


@app.route("/api/recipes/<int:recipe_id>", methods=["DELETE"])
def api_recipes_delete(recipe_id):
    """Delete a recipe only when no entry was logged from it;
    otherwise it stays (history points at it)."""
    err = api_auth()
    if err:
        return api_error(*err)
    db = get_db()
    row = db.execute("SELECT * FROM recipes WHERE id = ?",
                     (recipe_id,)).fetchone()
    if row is None:
        return api_error(404, {"error": copy.ERR_RECIPE_NOT_FOUND})
    refs = db.execute(
        "SELECT COUNT(*) c FROM calorie_entries WHERE recipe_id = ?",
        (recipe_id,)).fetchone()["c"]
    if refs:
        return api_error(400, {"error": "recipe is referenced by "
                                        "calorie entries"})
    db.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?",
               (recipe_id,))
    db.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
    db.commit()
    return jsonify({"deleted": recipe_id})


@app.route("/api/recipes/<int:recipe_id>/log", methods=["POST"])
def api_recipes_log(recipe_id):
    """One-tap log from a recipe: {"entry_date", "time_eaten",
    "qty" (servings), "confirm_duplicate"}. The entry stores qty x
    per-serving (audit B25). The response also carries a deduction
    suggestion (ingredients + FIFO batch pre-selected) — it is NEVER
    applied by the API; the UI/FRIDAY confirms first (audit B5)."""
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        out = log_from_recipe(
            db, recipe_id,
            entry_date=str(data.get("entry_date") or "").strip()
            or None,
            time_eaten=str(data.get("time_eaten") or "").strip() or None,
            qty=num(data.get("qty")) or 1,
            confirm_duplicate=bool(data.get("confirm_duplicate")))
    except LookupError:
        return api_error(404, {"error": copy.ERR_RECIPE_NOT_FOUND})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    if not out["created"]:
        return jsonify({"created": False,
                        "already_logged": out["already_logged"],
                        "needs_confirm": True}), 200
    out["entry"] = entry_dict(db, out["entry"])
    return jsonify(out), 201


# ----------------------------------------------------------------------
# Monthly reporting (v11) — everything computed live.
# ----------------------------------------------------------------------

@app.route("/api/monthly", methods=["GET"])
def api_monthly():
    """One monthly page, four sections (design §2/§13): money, food,
    groceries, work — all computed live for ?month=YYYY-MM (default
    current month)."""
    err = api_auth()
    if err:
        return api_error(*err)
    month = request.args.get("month") or None
    if month and not valid_date(month + "-01"):
        return api_error(400, {"error": "month must be YYYY-MM"})
    return jsonify(monthly_report(get_db(), month))


# ----------------------------------------------------------------------
# Tickets (v12) — saved routes, station-pair fares, split-ticket finder.
# ----------------------------------------------------------------------

def _tickets_auth():
    """Tickets serve the browser tab (web session) and scripts / FRIDAY
    (API key) — either door is enough, exactly like the linked-record
    and hub endpoints. The key itself never appears in a page."""
    if session.get("logged_in"):
        return None
    return api_auth()


@app.route("/api/tickets/routes", methods=["GET"])
def api_tickets_routes_list():
    err = _tickets_auth()
    if err:
        return api_error(*err)
    return jsonify(list_routes(get_db()))


@app.route("/api/tickets/routes", methods=["POST"])
def api_tickets_routes_add():
    err = _tickets_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        route = create_route(db, data.get("name"), data.get("stations"))
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(route), 201


@app.route("/api/tickets/routes/<int:route_id>", methods=["GET"])
def api_tickets_routes_get(route_id):
    err = _tickets_auth()
    if err:
        return api_error(*err)
    route = get_route(get_db(), route_id)
    if route is None:
        return api_error(404, {"error": copy.ERR_TICKET_ROUTE_NOT_FOUND})
    return jsonify(route)


@app.route("/api/tickets/routes/<int:route_id>", methods=["DELETE"])
def api_tickets_routes_delete(route_id):
    err = _tickets_auth()
    if err:
        return api_error(*err)
    try:
        delete_route(get_db(), route_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_TICKET_ROUTE_NOT_FOUND})
    return jsonify({"deleted": route_id})


@app.route("/api/tickets/fares", methods=["GET"])
def api_tickets_fares_list():
    err = _tickets_auth()
    if err:
        return api_error(*err)
    return jsonify(list_fares(get_db()))


@app.route("/api/tickets/fares", methods=["POST"])
def api_tickets_fares_upsert():
    """Add a fare, or update the pair when it already exists."""
    err = _tickets_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    try:
        fare = upsert_fare(get_db(), data)
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(fare), 201


@app.route("/api/tickets/fares/<int:fare_id>", methods=["DELETE"])
def api_tickets_fares_delete(fare_id):
    err = _tickets_auth()
    if err:
        return api_error(*err)
    try:
        delete_fare(get_db(), fare_id)
    except LookupError:
        return api_error(404, {"error": copy.ERR_TICKET_FARE_NOT_FOUND})
    return jsonify({"deleted": fare_id})


@app.route("/api/tickets/find", methods=["POST"])
def api_tickets_find():
    """Rank split-ticket options for a route. Body: {route_id | stations,
    passengers: [{railcard}], max_per_purchase, discount_mode,
    travel_date?, outbound_time?, return_time?}."""
    err = _tickets_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    try:
        result = find_from_input(get_db(), data)
    except LookupError as e:
        return api_error(404, {"error": str(e)})
    except ValueError as e:
        return api_error(400, {"error": str(e)})
    return jsonify(result)


# ----------------------------------------------------------------------
# Jobs queue (v13) — admin creates/approves/inspects with X-Api-Key
# only (no web session); the target agent claims with X-Agent-Token
# (hashed tokens, see dashboard/auth.py) and posts its result.
# ----------------------------------------------------------------------

def _job_error(e):
    return api_error(e.status, {"error": e.message})


@app.route("/api/jobs", methods=["POST"])
def api_jobs_create():
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return api_error(400, {"error": copy.ERR_JOB_PAYLOAD_OBJECT})
    try:
        job = create_job(get_db(), data)
    except JobError as e:
        return _job_error(e)
    return jsonify(job), 201


@app.route("/api/jobs", methods=["GET"])
def api_jobs_list():
    err = api_auth()
    if err:
        return api_error(*err)
    try:
        jobs = list_jobs(get_db(),
                         status=request.args.get("status") or None,
                         agent=request.args.get("agent") or None,
                         job_type=request.args.get("type") or None,
                         limit=request.args.get("limit", 100))
    except JobError as e:
        return _job_error(e)
    return jsonify(jobs)


@app.route("/api/jobs/next", methods=["GET"])
def api_jobs_next():
    """Agent long-poll: ?agent=EDITH&wait=25 (wait clamped to 25 s).
    200 with the claimed job, or 204 when the wait runs out."""
    requested = request.args.get("agent") or None
    agent, err = agent_auth(requested)
    if err:
        return api_error(*err)
    raw_wait = request.args.get("wait", "0")
    try:
        wait = float(raw_wait)
    except (TypeError, ValueError):
        return api_error(400, {"error": copy.ERR_JOB_WAIT})
    if wait < 0:
        return api_error(400, {"error": copy.ERR_JOB_WAIT})
    job = claim_next(get_db(), agent, wait)
    if job is None:
        return "", 204
    return jsonify(job)


@app.route("/api/jobs/<int:job_id>", methods=["GET"])
def api_jobs_get(job_id):
    err = api_auth()
    if err:
        return api_error(*err)
    try:
        job = get_job(get_db(), job_id)
    except JobError as e:
        return _job_error(e)
    return jsonify(job)


@app.route("/api/jobs/<int:job_id>/approve", methods=["POST"])
def api_jobs_approve(job_id):
    err = api_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True) or {}
    try:
        job = approve_job(get_db(), job_id, data)
    except JobError as e:
        return _job_error(e)
    return jsonify(job)


@app.route("/api/jobs/<int:job_id>/result", methods=["POST"])
def api_jobs_result(job_id):
    """Result from the claiming agent only (token identifies it)."""
    agent, err = agent_auth()
    if err:
        return api_error(*err)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return api_error(400, {"error": copy.ERR_JOB_PAYLOAD_OBJECT})
    try:
        job = submit_result(get_db(), job_id, agent, data)
    except JobError as e:
        return _job_error(e)
    return jsonify(job)


@app.route("/api/jobs/<int:job_id>/screenshot", methods=["GET"])
def api_jobs_screenshot(job_id):
    """Admin-only screenshot download from private storage.
    410 once the 3-day retention has deleted the file."""
    err = api_auth()
    if err:
        return api_error(*err)
    try:
        path, mime, _meta = get_screenshot(get_db(), job_id)
    except JobError as e:
        return _job_error(e)
    resp = send_file(path, mimetype=mime, as_attachment=False,
                     download_name=f"job-{job_id}-screenshot")
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp
