#!/usr/bin/env python3
"""Calorie entries: building rows from input and day/month rollups.

Salt is never stored (audit R3): it is sodium x 0.0025, computed on
display, rounded to 2 decimals. A source that publishes salt without
sodium is converted at write time (sodium = salt x 400) by the caller.
"""
from datetime import date, datetime, timedelta

from ..copy import CAL_FIELDS, SALT_FROM_SODIUM
from ..util import as_int, num

# month_spend lives in finance (audit O5) — re-exported here so
# existing callers (routes/web.py) keep working; new code imports
# it from services.finance.
from .finance import month_spend  # noqa: F401  (re-export)

# Macro colours — one colour per macro, used everywhere that macro
# appears (hero bars, donut, entry chips). Fixed hexes that read in
# both themes: teal protein, amber carbs, violet fat.
MACRO_COLORS = {"protein": "#14b8a6", "carbs": "#f59e0b", "fat": "#8b5cf6"}
# kcal per gram, for the macro split of a day's calories.
MACRO_KCAL_PER_G = {"protein": 4, "carbs": 4, "fat": 9}
MACRO_LABELS = {"protein": "Protein", "carbs": "Carbs", "fat": "Fat"}

# Numeric-ness is derived from CAL_FIELDS kind (audit O6) — there is
# no second list to drift apart from it.
CAL_NUMERIC = frozenset(k for k, _l, kind in CAL_FIELDS if kind == "number")


def salt_from_sodium(sodium_mg):
    """Salt (g) from sodium (mg): sodium x 0.0025, 2 decimals. None
    in, None out — unknown stays unknown, never 0."""
    if sodium_mg is None:
        return None
    return round(float(sodium_mg) * SALT_FROM_SODIUM, 2)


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
    - missing_kcal: entries whose calories are unknown (audit B12) —
      flagged wherever totals appear, never silently counted as zero.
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
            "missing_kcal": s["missing_kcal"] if s else 0,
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
        # Salt is computed from sodium (x 0.0025), 2 decimals.
        "salt": salt_from_sodium(t["sodium"]) if t else 0,
        "missing_kcal": t["missing_kcal"] if t else 0,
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
        "missing_kcal": sum(d["missing_kcal"] for d in logged),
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
    """Build a calorie-entry dict from form data or a JSON dict.

    Numeric-ness comes from CAL_FIELDS kind (audit O6). No weekday
    is computed or stored (audit R6 — the weekday is the date,
    spelled out). kcal defaults to 0 only when the caller gave no
    number at all; an entry logged from a food with unknown calories
    is flagged as missing (see day_summaries), never silently 0.
    """
    entry = {}
    for key, _label, _kind in CAL_FIELDS:
        raw = get(data, key)
        if key == "purchase_id":
            entry[key] = as_int(raw)
        elif key in CAL_NUMERIC:
            entry[key] = num(raw)
        elif isinstance(raw, str):
            entry[key] = raw.strip() or None
        else:
            entry[key] = raw
    if entry.get("kcal") is None:
        entry["kcal"] = 0
    return entry


def _missing_kcal_sql():
    """An entry's calories are unknown when its kcal is NULL, or when
    it is 0 and the food/config/recipe it was logged from publishes
    no kcal either (audit B12 — never store 0 for unknown, and never
    let a NULL silently read as zero in a total). A plain 0-kcal
    entry with no link (water, black coffee) is a real 0, not a miss.
    """
    return (
        "SUM(CASE WHEN e.kcal IS NULL THEN 1 "
        "WHEN e.kcal = 0 AND ("
        "  (e.food_id IS NOT NULL AND (SELECT f.kcal_per_serving "
        "   FROM foods f WHERE f.id = e.food_id) IS NULL "
        "   AND (SELECT f.kcal_per_100g FROM foods f "
        "   WHERE f.id = e.food_id) IS NULL) "
        "  OR (e.config_id IS NOT NULL AND (SELECT c.kcal "
        "   FROM saved_configs c WHERE c.id = e.config_id) IS NULL) "
        "  OR (e.recipe_id IS NOT NULL AND (SELECT r.kcal_per_serving "
        "   FROM recipes r WHERE r.id = e.recipe_id) IS NULL)"
        ") THEN 1 ELSE 0 END)"
    )


def day_summaries(db):
    """Per-day totals. salt is computed from sodium (x 0.0025, 2dp);
    missing_kcal counts the day's entries whose calories are unknown
    (audit B12) — they contribute nothing to the kcal total and the
    count is shown wherever the total appears."""
    rows = db.execute(
        "SELECT e.entry_date, COUNT(*) AS entries, "
        "COALESCE(SUM(e.kcal),0) AS kcal, "
        "COALESCE(SUM(e.protein_g),0) AS protein, "
        "COALESCE(SUM(e.carbs_g),0) AS carbs, "
        "COALESCE(SUM(e.fat_g),0) AS fat, "
        "COALESCE(SUM(e.sugars_g),0) AS sugars, "
        "COALESCE(SUM(e.sodium_mg),0) AS sodium, "
        "ROUND(COALESCE(SUM(e.sodium_mg),0) * ?, 2) AS salt, "
        "COALESCE(SUM(e.price_listed),0) AS listed, "
        "COALESCE(SUM(e.amount_paid),0) AS paid, "
        f"{_missing_kcal_sql()} AS missing_kcal "
        "FROM calorie_entries e GROUP BY e.entry_date "
        "ORDER BY e.entry_date DESC",
        (SALT_FROM_SODIUM,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["missing_kcal"] = d["missing_kcal"] or 0
        out.append(d)
    return out


def discount_for(entry):
    """Discount is price_listed - amount_paid, by definition (audit
    R4) — computed on display, never stored. None when either side
    is missing."""
    listed = entry.get("price_listed")
    paid = entry.get("amount_paid")
    if listed is None or paid is None:
        return None
    return round(float(listed) - float(paid), 2)
