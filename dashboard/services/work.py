#!/usr/bin/env python3
"""Work tracking: shift math, work-day / payslip rows, monthly summary."""
from datetime import datetime

from .. import config, copy
from ..db import get_setting
from ..util import as_int, num, parse_hhmm, valid_date, work_minutes_for


def contract_hours(db):
    """Weekly contract hours from settings; 37.5 when missing/blank."""
    value = num(get_setting(db, "contract_hours_per_week"))
    return value if value else config.CONTRACT_HOURS_DEFAULT


def work_day_from_input(data, get, today=None):
    """Build a work-day dict from form data or a JSON dict.

    Raises ValueError with a plain message when the date is missing or
    the times don't make a real shift — the caller turns it into a 400.
    Defaults: 09:00-17:30, 60 min break. transport_status defaults to
    'not_covered' for today/future dates (a day still to work needs a
    ticket bought) and 'unknown' for past dates (we don't know).
    """
    today = today or datetime.now().date()
    work_date = valid_date(get(data, "work_date") or get(data, "date"))
    if not work_date:
        raise ValueError(copy.ERR_WORK_DATE_REQUIRED)
    start = str(get(data, "start_time") or "09:00").strip() or "09:00"
    end = str(get(data, "end_time") or "17:30").strip() or "17:30"
    brk = num(get(data, "break_minutes"))
    break_minutes = int(brk) if brk is not None else 60
    minutes = work_minutes_for(start, end, break_minutes)
    if minutes is None:
        raise ValueError(
            copy.ERR_BAD_SHIFT)
    status = str(get(data, "transport_status") or "").strip().lower()
    if status and status not in config.WORK_STATUSES:
        raise ValueError(
            copy.ERR_INVALID_ENUM.format(what="transport_status",
                                  options=", ".join(config.WORK_STATUSES)))
    if not status:
        status = ("not_covered" if work_date >= today.strftime("%Y-%m-%d")
                  else "unknown")
    weekday = datetime.strptime(work_date, "%Y-%m-%d").strftime("%A")
    return {
        "work_date": work_date,
        "weekday": weekday,
        "start_time": start,
        "end_time": end,
        "break_minutes": break_minutes,
        "work_minutes": minutes,
        "transport_status": status,
        "ticket_ref": str(get(data, "ticket_ref") or "").strip() or None,
        "purchase_id": as_int(get(data, "purchase_id")),
        "notes": str(get(data, "notes") or "").strip() or None,
    }


def work_day_dict(row):
    """A work-day row as a dict, with hours attached for the UI/API.
    The weekday is computed from the date here (audit R6) — it is
    never stored, the date spells it out."""
    d = dict(row)
    try:
        d["weekday"] = datetime.strptime(
            d.get("work_date"), "%Y-%m-%d").strftime("%A")
    except (ValueError, TypeError):
        d["weekday"] = None
    d["onsite_minutes"] = (
        (parse_hhmm(d.get("end_time")) or 0)
        - (parse_hhmm(d.get("start_time")) or 0))
    d["work_hours"] = round((d.get("work_minutes") or 0) / 60, 2)
    d["break_hours"] = round((d.get("break_minutes") or 0) / 60, 2)
    d["onsite_hours"] = round(d["onsite_minutes"] / 60, 2)
    return d


def work_summary(db, month=None, today=None):
    """Hours for one month: day/week/month totals vs the contract.

    Returns days worked, on-site / break / work-only hours for the
    month, a per-ISO-week breakdown (each with the 37.5 h target and
    the short/over difference), and needs_ticket — work days dated
    today or later whose transport is not covered. On a DB without
    the v5 tables returns an empty summary instead of raising.
    """
    if month is None:
        month = datetime.now().strftime("%Y-%m")
    today = today or datetime.now().date()
    target = contract_hours(db)
    empty = {"month": month, "contract_hours": target, "days": 0,
             "onsite_minutes": 0, "break_minutes": 0, "work_minutes": 0,
             "onsite_hours": 0.0, "break_hours": 0.0, "work_hours": 0.0,
             "weeks": [], "needs_ticket": []}
    try:
        rows = [work_day_dict(r) for r in db.execute(
            "SELECT * FROM work_days WHERE substr(work_date,1,7) = ? "
            "ORDER BY work_date", (month,)).fetchall()]
        upcoming = [work_day_dict(r) for r in db.execute(
            "SELECT * FROM work_days WHERE work_date >= ? "
            "AND transport_status != 'covered' ORDER BY work_date",
            (today.strftime("%Y-%m-%d"),)).fetchall()]
    except sqlite3.Error:
        return empty
    weeks = {}
    for d in rows:
        dt = datetime.strptime(d["work_date"], "%Y-%m-%d").date()
        iso = dt.isocalendar()
        key = f"{iso[0]}-W{iso[1]:02d}"
        monday = dt.fromisocalendar(iso[0], iso[1], 1).strftime("%Y-%m-%d")
        w = weeks.setdefault(key, {"week_key": key, "week_start": monday,
                                   "days": 0, "onsite_minutes": 0,
                                   "break_minutes": 0, "work_minutes": 0})
        w["days"] += 1
        w["onsite_minutes"] += d["onsite_minutes"]
        w["break_minutes"] += d["break_minutes"]
        w["work_minutes"] += d["work_minutes"]
    week_list = []
    for key in sorted(weeks):
        w = weeks[key]
        work_h = round(w["work_minutes"] / 60, 2)
        week_list.append({
            "week_key": key, "week_start": w["week_start"], "days": w["days"],
            "onsite_hours": round(w["onsite_minutes"] / 60, 2),
            "break_hours": round(w["break_minutes"] / 60, 2),
            "work_hours": work_h,
            "target_hours": target,
            "difference": round(work_h - target, 2),
        })
    onsite = sum(d["onsite_minutes"] for d in rows)
    brk = sum(d["break_minutes"] for d in rows)
    work = sum(d["work_minutes"] for d in rows)
    return {
        "month": month, "contract_hours": target, "days": len(rows),
        "onsite_minutes": onsite, "break_minutes": brk, "work_minutes": work,
        "onsite_hours": round(onsite / 60, 2),
        "break_hours": round(brk / 60, 2),
        "work_hours": round(work / 60, 2),
        "weeks": week_list,
        "needs_ticket": upcoming,
    }


def payslip_from_input(data, get):
    """Build a payslip dict from form data or a JSON dict."""
    pay_month = str(get(data, "pay_month") or "").strip()
    if pay_month:
        try:
            datetime.strptime(pay_month, "%Y-%m")
        except ValueError:
            pay_month = ""
    return {
        "pay_month": pay_month or None,
        "pay_date": valid_date(get(data, "pay_date")),
        "gross_pay": num(get(data, "gross_pay")),
        "tax": num(get(data, "tax")),
        "national_insurance": num(get(data, "national_insurance")),
        "pension": num(get(data, "pension")),
        "other_deductions": num(get(data, "other_deductions")),
        "net_pay": num(get(data, "net_pay")),
        "hours_paid": num(get(data, "hours_paid")),
        "notes": str(get(data, "notes") or "").strip() or None,
    }


