#!/usr/bin/env python3
"""Bills & subscriptions: one row per recurring bill.

A bill carries everything the Bills section shows — name, payee, amount,
due/renewal day of the month, and how it is paid (payment_method, e.g.
"Zilch card" or "Revolut main account"). Nothing about a bill is
hardcoded anywhere: the section renders whatever rows are in the table,
and new bills arrive through the API (POST /api/bills) or the web form,
never through a database command.

No other table references bills, so deleting one is always safe — there
is nothing to block on.
"""
from .. import copy
from ..util import as_int, num


def bill_from_input(data, get):
    """Build a bill dict from form data or a JSON dict.

    Raises ValueError on a bad due_day (must be 1-31 when given).
    Name is validated by the caller (required on create, must stay
    non-empty on update) so this stays usable for partial updates.
    """
    due_day = as_int(get(data, "due_day"))
    if due_day is not None and not 1 <= due_day <= 31:
        raise ValueError(copy.ERR_DUE_DAY)
    return {
        "name": str(get(data, "name") or "").strip() or None,
        "payee": str(get(data, "payee") or "").strip() or None,
        "due_day": due_day,
        "amount": num(get(data, "amount")),
        "payment_method": str(get(data, "payment_method") or "").strip()
        or None,
        "notes": str(get(data, "notes") or "").strip() or None,
    }


def bill_dict(row):
    """A bill row as a plain dict — tolerant of a pre-migration-008 DB
    where the payment_method column does not exist yet."""
    d = dict(row)
    d.setdefault("payment_method", None)
    return d


# ------------------------------------------------------------------ paid?
# "Paid this month?" is computed on read (audit C3 / B19): match
# payee + amount inside the due window. No stored link is added —
# if matching proves unreliable in practice, that is when a column
# gets added, not before. A manual correction is kept in settings
# (key BILL_PAID_OVERRIDES, a JSON object {"<bill_id>:<YYYY-MM>":
# transaction id}) — persistent, no schema change, and cleared the
# same way it is set.

BILL_PAID_OVERRIDES_KEY = "bill_paid_overrides"


def get_overrides(db):
    """The manual bill->transaction corrections, as a dict."""
    import json

    from ..db import get_setting

    raw = get_setting(db, BILL_PAID_OVERRIDES_KEY, "{}")
    try:
        parsed = json.loads(raw or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def set_override(db, bill_id, month, transaction_id):
    """Record (or clear, with transaction_id None) a manual
    correction for one bill in one month. Returns the overrides."""
    import json

    overrides = get_overrides(db)
    key = f"{bill_id}:{month}"
    if transaction_id is None:
        overrides.pop(key, None)
    else:
        overrides[key] = transaction_id
    db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (BILL_PAID_OVERRIDES_KEY, json.dumps(overrides)))
    db.commit()
    return overrides


def bill_paid_match(db, bill, month=None, overrides=None):
    """Compute "paid this month?" for one bill: the transaction in
    the calendar month whose amount matches the bill's amount to the
    penny and whose merchant matches the bill's payee (or name when
    there is no payee), case-insensitive, either direction. The
    closest to the due day wins when several match. A manual
    correction (overrides) wins over the computed match. Returns
    {"paid": bool, "transaction_id": ..., "tx_date": ...,
    "merchant": ..., "matched_by": "auto" | "manual" | None}."""
    from datetime import datetime

    if month is None:
        month = datetime.now().strftime("%Y-%m")
    if overrides is None:
        overrides = get_overrides(db)
    key = f"{bill['id']}:{month}"
    if key in overrides:
        tx_id = overrides[key]
        row = db.execute("SELECT * FROM transactions WHERE id = ?",
                         (tx_id,)).fetchone()
        if row is not None:
            return {"paid": True, "transaction_id": row["id"],
                    "tx_date": row["tx_date"], "merchant": row["merchant"],
                    "matched_by": "manual"}
    amount = bill.get("amount")
    if amount is None:
        return {"paid": False, "transaction_id": None, "tx_date": None,
                "merchant": None, "matched_by": None}
    payee = (bill.get("payee") or bill.get("name") or "").strip().lower()
    rows = db.execute(
        "SELECT * FROM transactions WHERE substr(tx_date,1,7) = ? "
        "AND ABS(amount - ?) < 0.005 ORDER BY tx_date",
        (month, amount)).fetchall()
    due_day = bill.get("due_day") or 15
    best = None
    best_dist = None
    for r in rows:
        merchant = (r["merchant"] or "").lower()
        if payee and payee not in merchant and merchant not in payee:
            continue
        try:
            day = int(str(r["tx_date"])[8:10])
        except (ValueError, IndexError):
            day = 15
        dist = abs(day - due_day)
        if best is None or dist < best_dist:
            best, best_dist = r, dist
    if best is None:
        return {"paid": False, "transaction_id": None, "tx_date": None,
                "merchant": None, "matched_by": None}
    return {"paid": True, "transaction_id": best["id"],
            "tx_date": best["tx_date"], "merchant": best["merchant"],
            "matched_by": "auto"}


def bills_with_paid(db, month=None):
    """All bills with their paid-this-month match attached."""
    rows = db.execute("SELECT * FROM bills ORDER BY due_day").fetchall()
    overrides = get_overrides(db)
    out = []
    for r in rows:
        d = bill_dict(r)
        d["paid"] = bill_paid_match(db, d, month=month,
                                    overrides=overrides)
        out.append(d)
    return out
