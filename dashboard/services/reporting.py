#!/usr/bin/env python3
"""Monthly reporting: one page, four sections, all computed live
(design §2/§13). Nothing is stored — picking a different month
re-asks the same questions for that month. Calendar months for
spending and food; the salary-anchored budget period (28th -> 27th)
is shown alongside for budgets, and the page says which is which.
"""
import calendar
from datetime import date, datetime

from ..db import get_setting
from .bills import bills_with_paid
from .calories import day_summaries
from .finance import (
    budget_category_ids,
    budget_summary,
    spent_in_categories,
)
from .groceries import waste_summary
from .work import work_summary


def monthly_report(db, month=None, today=None):
    """All four sections for one calendar month (YYYY-MM).

    money: spend per shop, spend per category, gross vs net
    (refunds shown separately), budget use for the month.
    food: calories (total, average per logged day, protein/carbs/
    fat), most-logged foods/configs, home-cooked vs takeaway split.
    groceries: items bought, items used/expired/wasted (count + £).
    work: days worked, hours, transport covered/not covered, payslip.
    """
    if month is None:
        month = datetime.now().strftime("%Y-%m")
    try:
        year, mon = int(month[:4]), int(month[5:7])
    except (ValueError, IndexError):
        year, mon = datetime.now().year, datetime.now().month
        month = f"{year:04d}-{mon:02d}"
    days_in_month = calendar.monthrange(year, mon)[1]
    first = f"{year:04d}-{mon:02d}-01"
    last = f"{year:04d}-{mon:02d}-{days_in_month:02d}"
    today = today or date.today()

    # -- money ------------------------------------------------------
    spend_shop = []
    for r in db.execute(
            "SELECT t.shop_id, s.name AS shop_name, "
            "COALESCE(SUM(t.amount),0) AS total, COUNT(*) AS n, "
            "COALESCE(SUM(CASE WHEN t.amount < 0 THEN t.amount ELSE 0 END),0) "
            "AS refunds FROM transactions t LEFT JOIN shops s "
            "ON s.id = t.shop_id WHERE t.tx_date BETWEEN ? AND ? "
            "GROUP BY t.shop_id ORDER BY total DESC",
            (first, last)).fetchall():
        d = dict(r)
        d["shop"] = d.pop("shop_name") or "No shop"
        spend_shop.append(d)
    spend_category = []
    for r in db.execute(
            "SELECT t.category_id, c.name AS category_name, "
            "COALESCE(SUM(t.amount),0) AS total, COUNT(*) AS n "
            "FROM transactions t LEFT JOIN categories c "
            "ON c.id = t.category_id WHERE t.tx_date BETWEEN ? AND ? "
            "GROUP BY t.category_id ORDER BY total DESC",
            (first, last)).fetchall():
        d = dict(r)
        d["category"] = d.pop("category_name") or "Uncategorised"
        spend_category.append(d)
    money_totals = db.execute(
        "SELECT COALESCE(SUM(amount),0) AS total, COUNT(*) AS n, "
        "COALESCE(SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END),0) "
        "AS gross, "
        "COALESCE(SUM(CASE WHEN amount < 0 THEN amount ELSE 0 END),0) "
        "AS refunds FROM transactions "
        "WHERE tx_date BETWEEN ? AND ?", (first, last)).fetchone()
    budgets = []
    for b in db.execute("SELECT * FROM budgets ORDER BY id").fetchall():
        ids = budget_category_ids(db, b["id"])
        spent = spent_in_categories(db, ids, first, last) if ids else 0.0
        daily = b["daily_target"]
        budgets.append({
            "id": b["id"], "name": b["name"],
            "daily_target": daily,
            "spent": round(spent, 2),
            "target_for_month": round(daily * days_in_month, 2)
            if daily is not None else None,
            "remaining": round(daily * days_in_month - spent, 2)
            if daily is not None else None,
        })
    anchor_day = int(get_setting(db, "budget_anchor_day", "28") or 28)
    money = {
        "month": month,
        "spend_per_shop": spend_shop,
        "spend_per_category": spend_category,
        "total": round(money_totals["total"], 2),
        "gross": round(money_totals["gross"], 2),
        "refunds": round(money_totals["refunds"], 2),
        "count": money_totals["n"],
        "budgets": budgets,
        "budget_anchor_day": anchor_day,
        "budget_note": "Budgets anchor to the salary date (28th -> "
                       "27th); the calendar month above is the spend "
                       "window, not the budget period.",
    }

    # -- food -------------------------------------------------------
    summaries = [s for s in day_summaries(db)
                 if first <= s["entry_date"] <= last]
    total_kcal = round(sum(s["kcal"] for s in summaries), 1)
    logged_days = len(summaries)
    food = {
        "total_kcal": total_kcal,
        "days_logged": logged_days,
        "avg_kcal_per_logged_day": round(total_kcal / logged_days, 1)
        if logged_days else 0,
        "protein_g": round(sum(s["protein"] for s in summaries), 1),
        "carbs_g": round(sum(s["carbs"] for s in summaries), 1),
        "fat_g": round(sum(s["fat"] for s in summaries), 1),
        "missing_kcal_entries": sum(s["missing_kcal"] for s in summaries),
        "most_logged": [
            dict(r) for r in db.execute(
                "SELECT COALESCE(c.name, e.item) AS name, COUNT(*) AS n, "
                "COALESCE(SUM(e.kcal),0) AS kcal FROM calorie_entries e "
                "LEFT JOIN saved_configs c ON c.id = e.config_id "
                "WHERE e.entry_date BETWEEN ? AND ? "
                "GROUP BY COALESCE(c.name, e.item) "
                "ORDER BY n DESC, kcal DESC LIMIT 5",
                (first, last)).fetchall()],
        "home_cooked": db.execute(
            "SELECT COUNT(*) c FROM calorie_entries "
            "WHERE entry_date BETWEEN ? AND ? AND recipe_id IS NOT NULL",
            (first, last)).fetchone()["c"],
        "takeaway_config": db.execute(
            "SELECT COUNT(*) c FROM calorie_entries "
            "WHERE entry_date BETWEEN ? AND ? AND config_id IS NOT NULL",
            (first, last)).fetchone()["c"],
    }

    # -- groceries --------------------------------------------------
    bought = db.execute(
        "SELECT COUNT(*) c FROM grocery_batches "
        "WHERE substr(created_at,1,7) = ?", (month,)).fetchone()["c"]
    bought_by_shop = [dict(r) for r in db.execute(
        "SELECT s.name AS shop, COUNT(*) AS n FROM grocery_batches b "
        "LEFT JOIN shops s ON s.id = b.shop_id "
        "WHERE substr(b.created_at,1,7) = ? GROUP BY b.shop_id "
        "ORDER BY n DESC", (month,)).fetchall()]
    bought_by_category = [dict(r) for r in db.execute(
        "SELECT c.name AS category, COUNT(*) AS n "
        "FROM grocery_batches b JOIN products p ON p.id = b.product_id "
        "LEFT JOIN categories c ON c.id = p.category_id "
        "WHERE substr(b.created_at,1,7) = ? GROUP BY p.category_id "
        "ORDER BY n DESC", (month,)).fetchall()]
    events = {}
    for r in db.execute(
            "SELECT event_type, COUNT(*) AS n FROM grocery_events "
            "WHERE substr(event_date,1,7) = ? GROUP BY event_type",
            (month,)).fetchall():
        events[r["event_type"]] = r["n"]
    waste = waste_summary(db, month)
    groceries = {
        "bought": bought,
        "bought_by_shop": bought_by_shop,
        "bought_by_category": bought_by_category,
        "used": events.get("used", 0),
        "expired": events.get("expired", 0),
        "wasted": events.get("wasted", 0),
        "returned": events.get("returned", 0),
        "waste_value": waste["value"],
        "waste_no_price_count": waste["no_price_count"],
        "waste_display": waste["display"],
    }

    # -- work -------------------------------------------------------
    work = work_summary(db, month, today=today)
    payslip = db.execute(
        "SELECT * FROM payslips WHERE pay_month = ?", (month,)).fetchone()
    work["payslip"] = dict(payslip) if payslip else None

    return {
        "month": month,
        "money": money,
        "food": food,
        "groceries": groceries,
        "work": work,
        "bills": bills_with_paid(db, month=month),
        "budget_period_today": budget_summary(db, today),
    }
