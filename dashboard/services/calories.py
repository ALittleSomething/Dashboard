#!/usr/bin/env python3
"""Calorie entries: building rows from input and day/month rollups."""
from datetime import datetime

from .. import config
from ..copy import CAL_FIELDS
from ..util import as_int, num


def entry_from_input(data, get):
    """Build a calorie-entry dict from form data or a JSON dict."""
    entry = {}
    for key, _label, _kind in CAL_FIELDS:
        raw = get(data, key)
        if key == "purchase_id":
            entry[key] = as_int(raw)
        elif key in config.CAL_NUMERIC:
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


