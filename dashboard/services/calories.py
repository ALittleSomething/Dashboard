#!/usr/bin/env python3
"""Calorie entries: building rows from input and day/month rollups."""
from datetime import date, datetime, timedelta

from .. import config
from ..copy import CAL_FIELDS
from ..util import as_int, num

# Macro colours — one colour per macro, used everywhere that macro
# appears (hero bars, donut, entry chips). Fixed hexes that read in
# both themes: teal protein, amber carbs, violet fat.
MACRO_COLORS = {"protein": "#14b8a6", "carbs": "#f59e0b", "fat": "#8b5cf6"}
# kcal per gram, for the macro split of a day's calories.
MACRO_KCAL_PER_G = {"protein": 4, "carbs": 4, "fat": 9}
MACRO_LABELS = {"protein": "Protein", "carbs": "Carbs", "fat": "Fat"}


def _as_date(value):
    """Accept a date or a YYYY-MM-DD string; default today."""
    if value is None:
        return date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value), "%Y-%m-%d").date()


def _round1(value):
    return round(float(value or 0), 1)


def nutrition_overview(db, today=None):
    """Live nutrition overview, computed from calorie_entries per
    request — nothing stored, nothing hardcoded.

    Returns:
    - days: the last 14 days, oldest first, zero-filled on days with
      no entries (so the chart is honest, never invented).
    - today: this day's totals (kcal, protein, carbs, fat, sugars,
      sodium, salt, entries) plus a macro split: each macro's grams,
      kcal (grams x 4/4/9) and share of the day's macro calories.
    - week: the last 7 days — total kcal, days with entries, and the
      average kcal over the days actually logged (not over the whole
      week, so a day with no entries does not drag the average down).
    - streak: consecutive days with at least one entry, counting back
      from today — or from yesterday when nothing is logged yet today.
    """
    today = _as_date(today)
    by_date = {d["entry_date"]: d for d in day_summaries(db)}

    def _day_dict(day):
        s = by_date.get(day.strftime("%Y-%m-%d"))
        return {
            "date": day.strftime("%Y-%m-%d"),
            "label": day.strftime("%m-%d"),
            "kcal": _round1(s["kcal"]) if s else 0,
            "protein": _round1(s["protein"]) if s else 0,
            "carbs": _round1(s["carbs"]) if s else 0,
            "fat": _round1(s["fat"]) if s else 0,
        }

    days = [_day_dict(today - timedelta(days=i)) for i in range(13, -1, -1)]

    t = by_date.get(today.strftime("%Y-%m-%d"))
    today_totals = {
        "date": today.strftime("%Y-%m-%d"),
        "entries": t["entries"] if t else 0,
        "kcal": _round1(t["kcal"]) if t else 0,
        "protein": _round1(t["protein"]) if t else 0,
        "carbs": _round1(t["carbs"]) if t else 0,
        "fat": _round1(t["fat"]) if t else 0,
        "sugars": _round1(t["sugars"]) if t else 0,
        "sodium": _round1(t["sodium"]) if t else 0,
        # Salt is recorded to 2 decimals (e.g. 0.84 g) — keep them.
        "salt": round(float(t["salt"] or 0), 2) if t else 0,
    }
    macro_kcal = {
        k: _round1(today_totals[k] * MACRO_KCAL_PER_G[k])
        for k in ("protein", "carbs", "fat")
    }
    macro_total = sum(macro_kcal.values())
    today_totals["macros"] = [
        {
            "key": k,
            "label": MACRO_LABELS[k],
            "grams": today_totals[k],
            "kcal": macro_kcal[k],
            "pct": round(100 * macro_kcal[k] / macro_total)
            if macro_total else 0,
            "color": MACRO_COLORS[k],
        }
        for k in ("protein", "carbs", "fat")
    ]
    today_totals["macro_kcal"] = _round1(macro_total)

    week_days = [by_date.get((today - timedelta(days=i)).strftime("%Y-%m-%d"))
                 for i in range(7)]
    logged = [d for d in week_days if d]
    week_total = round(sum(d["kcal"] for d in logged), 1)
    week = {
        "total_kcal": week_total,
        "days_logged": len(logged),
        "avg_kcal": round(week_total / len(logged), 1) if logged else 0,
    }

    streak = 0
    cursor = today
    if not t:
        cursor = today - timedelta(days=1)
    while by_date.get(cursor.strftime("%Y-%m-%d")):
        streak += 1
        cursor -= timedelta(days=1)

    return {"days": days, "today": today_totals, "week": week,
            "streak": streak}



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
        "COALESCE(SUM(salt_g),0) AS salt, "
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


