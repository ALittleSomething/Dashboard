#!/usr/bin/env python3
"""Grocery items: building rows from input and expiry urgency."""
from datetime import datetime

from .. import config
from ..util import as_int, num, valid_date


def grocery_from_input(data, get):
    """Build a grocery-item dict from form data or a JSON dict."""
    status = str(get(data, "status") or "fresh").strip().lower()
    if status not in config.GROCERY_STATUSES:
        status = "fresh"
    storage = str(get(data, "storage") or "").strip().lower() or None
    if storage and storage not in config.GROCERY_STORAGE:
        storage = "other"
    return {
        "name": str(get(data, "name") or "").strip() or None,
        "quantity": num(get(data, "quantity")),
        "unit": str(get(data, "unit") or "").strip() or None,
        "purchase_id": as_int(get(data, "purchase_id")),
        "store": str(get(data, "store") or "").strip() or None,
        "price": num(get(data, "price")),
        "expiry_date": valid_date(get(data, "expiry_date")),
        "pack_date": valid_date(get(data, "pack_date")),
        "storage": storage,
        "status": status,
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


