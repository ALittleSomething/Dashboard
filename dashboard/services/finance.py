#!/usr/bin/env python3
"""Money: accounts, daily budgets, transfers, transactions.

Balance rules live here and nowhere else:
- every money-moving transaction (amount != 0) needs an account —
  the account is the pot the money leaves (or returns to, for a
  refund), and the rule is enforced here so no caller (API, web
  form, FRIDAY, sync) can post a spend that moves no pot. £0 rows
  (e.g. promo tickets) need no account;
- creating a transaction deducts from its account (a negative amount
  adds — a refund is a negative amount with kind='refund');
- deleting one gives the money back (routes/web.py);
- a transfer moves money between two accounts atomically. A transfer
  is never blocked for insufficient balance — this is a spending
  tracker, not a money manager — but when it takes an account below
  zero the caller gets a warning saying so;
- updating a transaction refunds the old deduction and applies the new one.

Budgets: the period is anchor-only (salary day 28th), computed live
from the anchor — no period is stored anywhere (audit O8, and the
budgets.period_start/period_end columns are gone). Budget categories
live in budget_categories, linked by category_id (audit B20).
"""
import sqlite3
from datetime import date, datetime, timedelta

from .. import copy
from ..db import account_exists, get_setting
from ..util import as_int, num, valid_date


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
    """The effective period for one budget row on a given day: always
    the anchor-day period containing today. Periods are anchor-only —
    no stored stub period is ever consulted (the budgets.period_start
    / period_end columns are gone, and the first period 30 Nov–27 Dec
    2026 is exactly the anchor period 28 Nov–27 Dec). `row` is kept
    in the signature for callers that already hold it."""
    return anchor_period(today, anchor_day)


def budget_category_ids(db, budget_id):
    """The transaction-category ids one budget covers, from
    budget_categories (audit B20 — never text)."""
    return [r["category_id"] for r in db.execute(
        "SELECT category_id FROM budget_categories WHERE budget_id = ? "
        "ORDER BY category_id", (budget_id,)).fetchall()]


def budget_category_names(db, budget_id):
    """The names of the categories one budget covers, for display."""
    return [r["name"] for r in db.execute(
        "SELECT c.name FROM budget_categories bc "
        "JOIN categories c ON c.id = bc.category_id "
        "WHERE bc.budget_id = ? ORDER BY c.name",
        (budget_id,)).fetchall()]


def resolve_category_id(db, name, kind="transaction"):
    """A category name -> id, for one kind only (audit D6: a budget
    may only link kind='transaction', a product only 'grocery', a
    food only 'food'). Case-insensitive. None when there is no such
    category."""
    if name is None:
        return None
    row = db.execute(
        "SELECT id FROM categories WHERE kind = ? "
        "AND name = ? COLLATE NOCASE", (kind, str(name).strip())).fetchone()
    return row["id"] if row else None


def spent_in_categories(db, category_ids, start, end):
    """The one category-spend query (audit O5): the sum of
    transaction amounts in these categories between start and end
    (YYYY-MM-DD, inclusive). One query, one place — _rollover_due,
    budget_summary and month_spend all call this, so the category_id
    switch (audit B20) can only ever be made in one place. A refund
    (negative amount, kind='refund') in a category reduces that
    category's spent, because the sum includes it."""
    if not category_ids:
        return 0.0
    marks = ",".join("?" for _ in category_ids)
    row = db.execute(
        "SELECT COALESCE(SUM(amount),0) AS s FROM transactions "
        f"WHERE tx_date BETWEEN ? AND ? AND category_id IN ({marks})",
        [start, end] + list(category_ids)).fetchone()
    return row["s"]


def month_spend(db, year_month=None):
    """Spend for one calendar month: total (net, refunds included),
    gross (money out only), refunds (negative amounts only) and the
    count. Gross vs net is the honest reading of a month with a
    return in it (audit B10)."""
    if year_month is None:
        year_month = datetime.now().strftime("%Y-%m")
    row = db.execute(
        "SELECT COALESCE(SUM(amount),0) AS total, COUNT(*) AS n, "
        "COALESCE(SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END),0) "
        "AS gross, "
        "COALESCE(SUM(CASE WHEN amount < 0 THEN amount ELSE 0 END),0) "
        "AS refunds FROM transactions WHERE substr(tx_date,1,7) = ?",
        (year_month,)).fetchone()
    return {"month": year_month, "total": row["total"], "count": row["n"],
            "gross": row["gross"], "refunds": row["refunds"],
            "net": row["total"]}


def _rollover_due(db, budget, day):
    """Unspent of one budget on one day, minus what already moved.

    `spent` is the day's transactions in the budget's categories
    (same sum the hero cards use, via spent_in_categories). `moved`
    is what the rollover job already transferred into the rollover
    account for that day — found via transfers.rollover_day (audit
    O4: the column is the machine fact; the note is only the human
    label, so a manual transfer whose note happens to start with
    "Rollover: " is never counted). Subtracting it keeps the daily
    hero card and any re-run of the job from double-counting.
    A budget accrues nothing before it existed: a day earlier than
    the budget's creation date returns £0. That matters for the
    first period — the anchor period starts 28 Nov, but the budgets
    were created on 30 Nov, so 28–29 Nov are not unspent days to
    roll (the pots were only funded on the 30th).
    """
    created = (budget["created_at"] or "")[:10]
    if created and day < created:
        return 0.0
    category_ids = budget_category_ids(db, budget["id"])
    if not category_ids:
        return 0.0
    spent = spent_in_categories(db, category_ids, day, day)
    moved = 0.0
    if budget["rollover_account_id"]:
        moved = db.execute(
            "SELECT COALESCE(SUM(amount),0) AS m FROM transfers "
            "WHERE to_account_id = ? AND rollover_day = ?",
            (budget["rollover_account_id"], day)).fetchone()["m"]
    return max(0.0, (budget["daily_target"] or 0) - spent - moved)


def rollover_day(db, day):
    """Move every budget's completed day's unspent into its rollover
    pot. For each budget with a rollover account, creates one
    transfer pot -> rollover account for `day`, dated that day, with
    note "Rollover: <budget name>". Idempotent by date: a transfer
    for that budget and day already exists (from a previous run),
    `_rollover_due` subtracts what already moved, so a re-run
    computes £0 and skips instead of inserting again. A pot that is
    short never fails silently: create_transfer allows the transfer
    and flags the shortfall in the result, and a transfer that
    cannot be made at all is reported with its reason so the next
    run retries it.
    The whole day's rollovers commit in ONE transaction, and each
    rollover transfer carries rollover_day = the day it rolls, with
    a UNIQUE(to_account_id, rollover_day) index behind it — so two
    concurrent runs for the same day cannot double-move: the second
    run's INSERT fails on the unique index and is reported as
    "already rolled for this day" instead of moving money twice.
    Returns a list of per-budget dicts: {budget, day, amount,
    transfer_id or None, skipped_reason or None, warning or None}."""
    results = []
    for row in db.execute("SELECT * FROM budgets ORDER BY id").fetchall():
        if not row["rollover_account_id"]:
            continue
        amount = _rollover_due(db, row, day)
        if amount <= 0:
            results.append({"budget": row["name"], "day": day,
                            "amount": 0.0, "transfer_id": None,
                            "skipped_reason": "nothing left to move "
                            "for this day", "warning": None})
            continue
        try:
            new_row, warning = create_transfer(
                db, row["pot_account_id"],
                row["rollover_account_id"], round(amount, 2), day,
                f"Rollover: {row['name']}",
                commit=False, rollover_day=day)
        except ValueError as exc:
            results.append({"budget": row["name"], "day": day,
                            "amount": round(amount, 2),
                            "transfer_id": None,
                            "skipped_reason": str(exc), "warning": None})
            continue
        except sqlite3.IntegrityError:
            # Another run already rolled this (rollover account, day)
            # — the unique index refused the duplicate. Nothing to
            # move and nothing lost; report it as already done.
            results.append({"budget": row["name"], "day": day,
                            "amount": 0.0, "transfer_id": None,
                            "skipped_reason": "already rolled for this day",
                            "warning": None})
            continue
        results.append({"budget": row["name"], "day": day,
                        "amount": round(amount, 2),
                        "transfer_id": new_row["id"],
                        "skipped_reason": None, "warning": warning})
    db.commit()
    return results


def allocation_total(accounts):
    """Denominator for the balances allocation bar: the sum of the
    absolute values of every account balance. Positive-only totals
    skew the percentages whenever an account is below zero (a -£5
    account would shrink the bar's scale and overstate every other
    account's share); absolute values keep each slice proportional
    to the money it represents, whichever side of zero it is on."""
    return sum(abs(a["balance"] or 0) for a in accounts)


def budget_summary(db, today=None):
    """Daily-budget state for the current period, per budget.

    Returns {"today", "anchor_day", "period_start", "period_end",
    "budgets": [...]} where each budget carries daily_target,
    spent_today / spent_period (by transaction category_id),
    remaining_today, remaining_period (daily_target x the days left
    in the period including today, minus what today already spent),
    days_left (full days after today until the period ends), and
    rollover_due — for completed days in the period
    (period start .. yesterday), the sum of max(0, daily_target -
    spent that day) minus what the rollover job already moved for
    those days; None when the budget has no rollover account. Days
    before the budget was created accrue nothing (see
    _rollover_due) — so the first period's 28–29 Nov, before the
    budgets existed on 30 Nov, never roll.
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
        category_ids = budget_category_ids(db, row["id"])
        categories = budget_category_names(db, row["id"])
        daily = row["daily_target"]
        spent_today = spent_period = 0.0
        per_day = {}
        if category_ids:
            start_s = start.strftime("%Y-%m-%d")
            end_s = end.strftime("%Y-%m-%d")
            today_s = today.strftime("%Y-%m-%d")
            spent_today = spent_in_categories(
                db, category_ids, today_s, today_s)
            spent_period = spent_in_categories(
                db, category_ids, start_s, end_s)
            marks = ",".join("?" for _ in category_ids)
            for r in db.execute(
                    "SELECT tx_date, COALESCE(SUM(amount),0) AS s "
                    "FROM transactions "
                    f"WHERE tx_date >= ? AND tx_date < ? "
                    f"AND category_id IN ({marks}) GROUP BY tx_date",
                    [start_s, today_s] + list(category_ids)).fetchall():
                per_day[r["tx_date"]] = r["s"]
        rollover_due = None
        if row["rollover_account_id"] is not None and daily is not None:
            rollover_due = 0.0
            day = start
            while day < today:
                rollover_due += _rollover_due(
                    db, row, day.strftime("%Y-%m-%d"))
                day += timedelta(days=1)
            rollover_due = round(rollover_due, 2)
        pot = accounts.get(row["pot_account_id"] or -1)
        roll = accounts.get(row["rollover_account_id"] or -1)
        out.append({
            "id": row["id"], "name": row["name"],
            "categories": categories,
            "category_ids": category_ids,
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
            "remaining_period": (
                round(daily * ((end - today).days + 1) - spent_today, 2)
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


def add_transaction(db, merchant, amount, tx_date, category=None,
                    account=None, account_id=None, note=None,
                    payment_method=None, payment_path=None,
                    reward_rate=None, category_id=None, shop_id=None,
                    kind=None, refunds_transaction_id=None,
                    related_transfer_id=None, **_legacy):
    """Insert a transaction, deducting from its account when one is
    given. Returns the new row.

    `category` is the legacy category NAME (resolved here to a
    transaction-kind category_id); `category_id` wins when both are
    given. `account` is the legacy TEXT label — it is accepted and
    ignored: the transactions.account column is gone (audit R7) and
    no label is ever stored. There is no default-account fallback
    (audit R7): a money-moving transaction with no account_id raises.
    `kind` is 'spend' (default) or 'refund'; a negative amount is a
    refund by definition, and a refund must be negative. A refund
    may point at the original purchase via refunds_transaction_id.
    payment_method is the card tapped (e.g. "Zilch"), payment_path
    the full route (e.g. "Zilch → PayPal+ → Revolut Savings"), and
    reward_rate the cashback % that applied — all optional, all
    recorded only so a later effective-price-after-rewards
    calculation is possible. The funding account (account_id) is
    separate and unchanged.
    Raises ValueError on bad input."""
    if not merchant or amount is None:
        raise ValueError(copy.ERR_MERCHANT_AMOUNT_REQUIRED)
    if reward_rate is not None and reward_rate < 0:
        raise ValueError(copy.ERR_REWARD_RATE_NEGATIVE)
    amount = float(amount)
    if kind is None:
        kind = "refund" if amount < 0 else "spend"
    if kind not in ("spend", "refund"):
        raise ValueError(copy.ERR_INVALID_ENUM.format(
            what="kind", options="spend, refund"))
    if kind == "refund" and amount >= 0:
        raise ValueError("a refund must be a negative amount")
    if kind == "spend" and amount < 0:
        raise ValueError("a negative amount is a refund — use kind 'refund'")
    if category_id is None and category is not None:
        category_id = resolve_category_id(db, category, "transaction")
    if shop_id is not None:
        shop = db.execute("SELECT 1 FROM shops WHERE id = ?",
                          (shop_id,)).fetchone()
        if shop is None:
            raise ValueError(copy.ERR_SHOP_NOT_FOUND)
    if refunds_transaction_id is not None:
        orig = db.execute("SELECT 1 FROM transactions WHERE id = ?",
                          (refunds_transaction_id,)).fetchone()
        if orig is None:
            raise ValueError(copy.ERR_REFUND_ORIGINAL_NOT_FOUND)
    if amount != 0 and account_id is None:
        # No spending without an account: a money-moving row with no
        # account deducts from nothing, so the pots never move while
        # the spend still counts. £0 rows need no account.
        raise ValueError(copy.ERR_ACCOUNT_REQUIRED)
    if account_id is not None:
        account_row = db.execute("SELECT * FROM accounts WHERE id = ?",
                                 (account_id,)).fetchone()
        if account_row is None:
            raise ValueError(copy.ERR_ACCOUNT_NOT_FOUND)
        # Same pre-seed rule as update_transaction: a transaction dated
        # before the account was created would double-count — the
        # starting balance already includes that spend.
        created = account_row["created_at"] or ""
        tx_day = valid_date(tx_date)
        if (tx_day and str(created)[:10]
                and tx_day < str(created)[:10]):
            raise ValueError(
                "cannot link an account to a transaction dated before "
                "the account was created — the starting balance already "
                "includes that spend")
    cur = db.execute(
        "INSERT INTO transactions (tx_date, merchant, amount, kind, "
        "shop_id, category_id, account_id, payment_method, "
        "payment_path, reward_rate, refunds_transaction_id, "
        "related_transfer_id, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tx_date, merchant, amount, kind, shop_id, category_id,
         account_id, payment_method, payment_path, reward_rate,
         refunds_transaction_id, related_transfer_id, note))
    deduct_from_account(db, account_id, amount)
    db.commit()
    return db.execute("SELECT * FROM transactions WHERE id = ?",
                      (cur.lastrowid,)).fetchone()


def create_transfer(db, from_id, to_id, amount, transfer_date, note,
                    commit=True, rollover_day=None):
    """Validate + apply a transfer atomically: the INSERT and both
    balance updates commit together. Raises ValueError with a plain
    message on any bad input. Returns (row, warning): warning is None
    unless the transfer took the from-account below zero — a transfer
    is never blocked for insufficient balance (this is a spending
    tracker, not a money manager), but the shortfall is flagged so a
    wrong balance cannot hide. A negative balance is the honest
    record that the pot is short, e.g. after past account-less rows.
    `commit=False` leaves the commit to the caller (the daily
    rollover commits a whole day's transfers as one transaction).
    `rollover_day` is the YYYY-MM-DD day a rollover transfer rolls
    (only the rollover job sets it): together with to_account_id it
    is UNIQUE, so the same (rollover account, day) can never be
    rolled twice — a duplicate INSERT raises sqlite3.IntegrityError
    instead of moving the money again. Plain transfers leave it NULL
    and are unaffected."""
    if from_id is None or to_id is None:
        raise ValueError(copy.ERR_ACCOUNTS_REQUIRED)
    if from_id == to_id:
        raise ValueError(copy.ERR_ACCOUNTS_DIFFER)
    if amount is None or amount <= 0:
        raise ValueError(copy.ERR_AMOUNT_POSITIVE)
    if not valid_date(transfer_date):
        raise ValueError(copy.ERR_TRANSFER_DATE)
    from_row = db.execute("SELECT * FROM accounts WHERE id = ?",
                          (from_id,)).fetchone()
    to_row = db.execute("SELECT * FROM accounts WHERE id = ?",
                        (to_id,)).fetchone()
    if from_row is None or to_row is None:
        raise ValueError(copy.ERR_ACCOUNT_NOT_FOUND)
    if "rollover_day" in {r[1] for r in db.execute(
            "PRAGMA table_info(transfers)")}:
        # Migration 009 column: record which day this transfer rolls.
        cur = db.execute(
            "INSERT INTO transfers (from_account_id, to_account_id, "
            "amount, transfer_date, note, rollover_day) "
            "VALUES (?,?,?,?,?,?)",
            (from_id, to_id, amount, transfer_date, note, rollover_day))
    else:
        # Pre-migration-009 DB: no rollover_day column yet — the
        # transfer still lands, just without the guard.
        cur = db.execute(
            "INSERT INTO transfers (from_account_id, to_account_id, amount, "
            "transfer_date, note) VALUES (?,?,?,?,?)",
            (from_id, to_id, amount, transfer_date, note))
    db.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?",
               (amount, from_id))
    db.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?",
               (amount, to_id))
    if commit:
        db.commit()
    row = db.execute("SELECT * FROM transfers WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    new_balance = (from_row["balance"] or 0) - amount
    warning = None
    if new_balance < 0:
        warning = copy.WARN_TRANSFER_NEGATIVE.format(
            name=from_row["name"], amount=abs(new_balance))
    return row, warning


def update_transaction(db, tx_id, fields):
    """Edit a transaction in place, keeping balances in step.

    `fields` holds only the columns to change (absent = keep the old
    value): merchant, amount, tx_date, category (name, resolved to a
    transaction-kind category_id), category_id, shop_id, account_id,
    payment_method, payment_path, reward_rate, note, kind,
    refunds_transaction_id, related_transfer_id. A None value clears
    an optional column; merchant/amount must stay valid. The legacy
    `account` text label is accepted and ignored — the column is gone.
    The old deduction is refunded to the old account and the new
    amount deducted from the new account, in the same commit — so
    editing the amount or the account never leaves a balance wrong.
    New money movement still needs an account, but a PATCH may
    explicitly clear account_id (a correction, e.g. a spend already
    reflected in a starting balance): the deduction is refunded and
    the row shows "No account". Raises ValueError on bad input,
    LookupError when the transaction does not exist. Returns the
    updated row.
    """
    row = db.execute("SELECT * FROM transactions WHERE id = ?",
                     (tx_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_TRANSACTION_NOT_FOUND_API)
    old = dict(row)
    new = dict(old)
    for key in ("merchant", "amount", "tx_date", "category_id",
                "shop_id", "account_id", "payment_method",
                "payment_path", "reward_rate", "note", "kind",
                "refunds_transaction_id", "related_transfer_id"):
        if key in fields:
            new[key] = fields[key]
    if "category" in fields and "category_id" not in fields:
        new["category_id"] = resolve_category_id(
            db, fields["category"], "transaction")
    if "merchant" in fields:
        merchant = str(new["merchant"] or "").strip()
        if not merchant:
            raise ValueError(copy.ERR_MERCHANT_REQUIRED)
        new["merchant"] = merchant
    if "amount" in fields:
        if new["amount"] is None:
            raise ValueError(copy.ERR_AMOUNT_REQUIRED)
        new["amount"] = float(new["amount"])
    if "kind" in fields:
        if new["kind"] not in ("spend", "refund"):
            raise ValueError(copy.ERR_INVALID_ENUM.format(
                what="kind", options="spend, refund"))
    if new.get("kind") == "refund" and new["amount"] is not None \
            and new["amount"] >= 0:
        raise ValueError("a refund must be a negative amount")
    if new.get("kind") == "spend" and new["amount"] is not None \
            and new["amount"] < 0:
        raise ValueError("a negative amount is a refund — use kind 'refund'")
    if ("amount" in fields or "account_id" in fields) \
            and new["amount"] is not None and new["amount"] != 0 \
            and new.get("account_id") is None \
            and not ("account_id" in fields
                     and fields["account_id"] is None):
        # An edit that touches the money may not leave a moving row
        # with no account — except an explicit unlink (account_id set
        # to null on purpose), which is a correction: the old
        # deduction is refunded and the row shows "No account" in
        # the UI. Edits to other fields (note, category) leave an
        # old account-less row as it is.
        raise ValueError(copy.ERR_ACCOUNT_REQUIRED)
    if "reward_rate" in fields:
        if (new["reward_rate"] is not None
                and new["reward_rate"] < 0):
            raise ValueError(copy.ERR_REWARD_RATE_NEGATIVE)
    if "shop_id" in fields and new["shop_id"] is not None:
        shop = db.execute("SELECT 1 FROM shops WHERE id = ?",
                          (new["shop_id"],)).fetchone()
        if shop is None:
            raise ValueError(copy.ERR_SHOP_NOT_FOUND)
    if "refunds_transaction_id" in fields \
            and new["refunds_transaction_id"] is not None:
        orig = db.execute("SELECT 1 FROM transactions WHERE id = ?",
                          (new["refunds_transaction_id"],)).fetchone()
        if orig is None:
            raise ValueError(copy.ERR_REFUND_ORIGINAL_NOT_FOUND)
    account_row = None
    if "account_id" in fields and new["account_id"] is not None:
        account_row = db.execute("SELECT * FROM accounts WHERE id = ?",
                                 (new["account_id"],)).fetchone()
        if account_row is None:
            raise ValueError(copy.ERR_ACCOUNT_NOT_FOUND)
    if ("account_id" in fields and new["account_id"] is not None
            and old.get("account_id") is None):
        # Linking an account to a row that never had one. When the
        # transaction is dated before the account existed, the seed /
        # opening balance already includes that spend — deducting it
        # again would double-count it (this is how the PayPal dosa
        # row was double-counted on 1 Dec). Forbid it: the correction
        # path is to leave the row account-less, which is exactly
        # what the seed already reflects. Switching between accounts
        # on an already-linked row is fine — the old deduction is
        # refunded below, so nothing double-counts. Rows dated on or
        # after the account's creation date are fine too.
        tx_date = valid_date(new.get("tx_date"))
        created = (account_row["created_at"]
                   if account_row is not None else None) or ""
        if tx_date and str(created)[:10] and tx_date < str(created)[:10]:
            raise ValueError(
                "cannot link an account to a transaction dated before "
                "the account was created — the starting balance already "
                "includes that spend")
    for key in ("tx_date", "payment_method", "payment_path", "note"):
        if key in fields and new[key] is not None:
            new[key] = str(new[key]).strip() or None
    old_account = old.get("account_id")
    old_amount = old["amount"]
    new_account = new.get("account_id")
    new_amount = new["amount"]
    if old_account is not None:
        db.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?",
                   (old_amount, old_account))
    if new_account is not None:
        db.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?",
                   (new_amount, new_account))
    cols = ["merchant", "amount", "tx_date", "category_id", "shop_id",
            "kind", "refunds_transaction_id", "related_transfer_id",
            "account_id", "payment_method", "payment_path", "reward_rate",
            "note"]
    db.execute(
        f"UPDATE transactions SET {', '.join(c + ' = ?' for c in cols)} "
        f"WHERE id = ?",
        [new[c] for c in cols] + [tx_id])
    db.commit()
    return db.execute("SELECT * FROM transactions WHERE id = ?",
                      (tx_id,)).fetchone()


def delete_transaction(db, tx_id):
    """Delete a transaction, giving the money back to the account that
    paid (the mirror of the deduction in add_transaction). Raises
    LookupError when the transaction does not exist."""
    row = db.execute("SELECT * FROM transactions WHERE id = ?",
                     (tx_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_TRANSACTION_NOT_FOUND_API)
    # No try/except here on purpose: if the refund fails, the delete
    # must fail too — silently deleting the row while the money stays
    # deducted would lose the amount with no trace (a pre-v6 fallback
    # used to swallow the error, back when account_id might not exist).
    if row["account_id"] is not None:
        db.execute("UPDATE accounts SET balance = balance + ? "
                   "WHERE id = ?", (row["amount"], row["account_id"]))
    db.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
    db.commit()


def delete_transfer(db, transfer_id):
    """Delete a transfer, reversing the money movement: the from
    account gets the amount back, the to account loses it. Balances
    are tracked, never blocked, so a reversal may take an account
    negative — that is the honest record of undoing the move.
    Raises LookupError when the transfer does not exist."""
    row = db.execute("SELECT * FROM transfers WHERE id = ?",
                     (transfer_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_TRANSFER_NOT_FOUND_API)
    db.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?",
               (row["amount"], row["from_account_id"]))
    db.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?",
               (row["amount"], row["to_account_id"]))
    db.execute("DELETE FROM transfers WHERE id = ?", (transfer_id,))
    db.commit()


def reconcile_accounts(db):
    """Recompute every account's balance from its history and compare
    it with the stored balance — drift detection, nothing more.

    expected = opening_balance + transfers in - transfers out
    - transactions for that account_id (audit O2 — the opening
    balance comes from the accounts row itself, so EVERY account
    has a computable expected balance: seeded accounts carry their
    2026-11-30 consolidation values from seeds.py, and accounts
    created via the API record their opening balance at creation).
    An account whose opening_balance is NULL (created before this
    was recorded) has expected/difference NULL and only the implied
    opening balance (stored - movements) is reported.
    Read-only: this never changes a balance. A non-zero difference
    means the stored balance drifted from its history (a missed or
    double deduction) and needs a correcting transfer/transaction
    with a note — never a direct balance edit.
    Returns {"accounts": [...], "checked", "with_known_opening",
    "drifted", "total_difference", "notes": [...]}."""
    out = []
    for acct in db.execute("SELECT * FROM accounts ORDER BY id").fetchall():
        a = dict(acct)
        tx_total = db.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM transactions "
            "WHERE account_id = ?", (a["id"],)).fetchone()["s"]
        transfers_in = db.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM transfers "
            "WHERE to_account_id = ?", (a["id"],)).fetchone()["s"]
        transfers_out = db.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM transfers "
            "WHERE from_account_id = ?", (a["id"],)).fetchone()["s"]
        stored = round(a["balance"] or 0, 2)
        movements = round(transfers_in - transfers_out - tx_total, 2)
        opening = a.get("opening_balance")
        if opening is None:
            expected = None
            difference = None
        else:
            expected = round(opening + movements, 2)
            difference = round(stored - expected, 2)
        out.append({
            "id": a["id"], "name": a["name"],
            "stored_balance": stored,
            "opening_balance": opening,
            "implied_opening_balance": round(stored - movements, 2),
            "transfers_in": round(transfers_in, 2),
            "transfers_out": round(transfers_out, 2),
            "transactions_total": round(tx_total, 2),
            "expected_balance": expected,
            "difference": difference,
        })
    drifted = [a for a in out if a["difference"]]
    return {
        "accounts": out,
        "checked": len(out),
        "with_known_opening": sum(
            1 for a in out if a["opening_balance"] is not None),
        "drifted": len(drifted),
        "total_difference": round(
            sum(a["difference"] or 0 for a in out), 2),
        "notes": [
            "Pre-seed transactions have account_id NULL and are "
            "excluded by design — the seed balances are already "
            "post-spend, so those rows never move a pot.",
            "Every account's expected balance is opening_balance + "
            "transfers in - transfers out - transactions; an account "
            "with no recorded opening balance reports an implied "
            "opening balance (stored balance minus movements) instead.",
            "Read-only: this never changes a balance. A non-zero "
            "difference means the stored balance drifted from its "
            "history — correct it with a transfer or transaction "
            "carrying a note, never by setting the balance directly.",
        ],
    }


def transfer_dict(row, accounts):
    """A transfer row with the from/to account names attached."""
    d = dict(row)
    d["from_account"] = accounts.get(d["from_account_id"], {}).get("name")
    d["to_account"] = accounts.get(d["to_account_id"], {}).get("name")
    return d


def budget_from_input(data, get):
    """Build a budget dict from form data or a JSON dict.

    Categories arrive as `category_ids` (a list of ids — preferred)
    or `categories` (category names, comma-separated or a list).
    Name resolution needs the DB and happens in the caller, which
    validates kind='transaction' (audit D6). No period fields: the
    period is computed live from the salary anchor day (audit O8).
    """
    category_ids = get(data, "category_ids")
    ids = None
    if isinstance(category_ids, list):
        ids = [as_int(c) for c in category_ids]
        ids = [i for i in ids if i is not None]
    elif category_ids is not None:
        one = as_int(category_ids)
        ids = [one] if one is not None else None
    categories = get(data, "categories")
    names = None
    if isinstance(categories, list):
        names = [str(c).strip() for c in categories if str(c).strip()]
    elif categories is not None:
        names = [c.strip() for c in str(categories).split(",")
                 if c.strip()]
    return {
        "name": str(get(data, "name") or "").strip() or None,
        "categories": names,
        "category_ids": ids,
        "daily_target": num(get(data, "daily_target")),
        "pot_account_id": as_int(get(data, "pot_account_id")),
        "rollover_account_id": as_int(get(data, "rollover_account_id")),
        "notes": str(get(data, "notes") or "").strip() or None,
    }
