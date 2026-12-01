#!/usr/bin/env python3
"""Small pure helpers: parsing form/JSON values and formatting output."""
from datetime import datetime


def num(value):
    """Parse a form/JSON value to float, or None when blank/invalid."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    value = str(value).strip()
    if value == "":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def as_int(value):
    """Parse a form/JSON value to int (for FK ids), or None when blank/invalid."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    value = str(value).strip()
    if value == "":
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def fmt_num(value):
    if value is None:
        return "—"
    # Display precision: computed stock is pack fractions (2 eggs used
    # of 15 = 0.8667 cartons left), so round the float noise away —
    # "13 of 15 eggs", never "13.0005".
    value = round(float(value), 2)
    if value == int(value):
        return str(int(value))
    return f"{value:g}"


def fmt_money(value):
    if value is None:
        return "—"
    return f"£{float(value):,.2f}"


def valid_date(value):
    """Return the value if it is a YYYY-MM-DD date, else None."""
    if not value:
        return None
    value = str(value).strip()
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return value
    except ValueError:
        return None


def parse_hhmm(value):
    """Parse an HH:MM time to minutes since midnight, or None."""
    if not value:
        return None
    value = str(value).strip()
    try:
        t = datetime.strptime(value, "%H:%M")
    except ValueError:
        return None
    return t.hour * 60 + t.minute


def work_minutes_for(start_time, end_time, break_minutes):
    """Work minutes = end minus start minus break. None when the times
    are invalid, the end is not after the start, or the break eats the
    whole shift (break must be < the on-site span)."""
    start = parse_hhmm(start_time)
    end = parse_hhmm(end_time)
    if start is None or end is None or end <= start:
        return None
    if break_minutes is None or break_minutes < 0:
        return None
    span = end - start
    if break_minutes >= span:
        return None
    return span - break_minutes


