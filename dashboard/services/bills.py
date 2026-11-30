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
