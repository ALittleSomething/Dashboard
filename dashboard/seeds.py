#!/usr/bin/env python3
"""Seed data for a fresh database (INSERT OR IGNORE — never overwrites
live rows).

The *notes* come from dashboard/copy.py so all user-facing text lives
in one place; this module only holds the rows themselves. Keep in sync
with migrations/migrate.py, which carries its own literal copy of these
rows because the migration runner must work standalone.

Seeded balances are the starting point for a fresh database, already
post-spend — existing transactions are never deducted again. The
planned top-ups are NOT pre-applied; they are recorded via Transfers.
"""
from .copy import (
    ACCOUNT_NOTES,
    AGENT_ROLES,
    AGENT_TASKS,
    BUDGET_NOTES,
    WORK_FIRST_DAY_NOTE,
)

# Work tracking: all shifts 09:00-17:30, 60 min break, 450 work minutes.
# (work_date, weekday, transport_status, ticket_ref, notes)
# 25 Nov is 'unknown': first day, no ticket record exists for it — never
# invented as covered. November rows have ticket refs but no finance rows,
# so they stay unlinked; December rows link to their transactions by ref.
WORK_SEED = [
    ("2026-11-25", "Wednesday", "unknown", None, WORK_FIRST_DAY_NOTE),
    ("2026-11-26", "Thursday", "covered", "N524G8BF", None),
    ("2026-11-27", "Friday", "covered", "43N8TFJ6", None),
    ("2026-11-28", "Saturday", "covered", "93F36KHR", None),
    ("2026-12-01", "Tuesday", "covered", "CX5496LN", None),
    ("2026-12-02", "Wednesday", "covered", "736L8W78", None),
    ("2026-12-03", "Thursday", "covered", "JC8R538C", None),
    ("2026-12-04", "Friday", "covered", "52KBWH2X", None),
    ("2026-12-05", "Saturday", "covered", "TJBR7L2C", None),
    ("2026-12-07", "Monday", "covered", "WFHBFGR3", None),
]

# Personified agents (see docs/agents-design.md). (name, role, host,
# status, current_task). Roles/tasks come from copy.py.
AGENT_SEED = [
    ("JARVIS", AGENT_ROLES["JARVIS"], "Muse", "online",
     AGENT_TASKS["JARVIS"]),
    ("EDITH", AGENT_ROLES["EDITH"], "S25 Ultra", "off",
     AGENT_TASKS["EDITH"]),
    ("FRIDAY", AGENT_ROLES["FRIDAY"], "arc-server", "off",
     AGENT_TASKS["FRIDAY"]),
    ("DUM-E", AGENT_ROLES["DUM-E"], "arc-server", "off",
     AGENT_TASKS["DUM-E"]),
    ("U", AGENT_ROLES["U"], "TBD", "off", AGENT_TASKS["U"]),
]
AGENT_ICONS = {"JARVIS": "bot", "EDITH": "phone", "FRIDAY": "server",
               "DUM-E": "wrench", "U": "inbox"}
# What each agent is wired to — shown as connector chips on the Agents hub.
AGENT_CONNECTORS = {
    "JARVIS": ["Chat", "Calendar", "Gmail"],
    "EDITH": ["Phone"],
    "FRIDAY": ["Docker", "SSH", "Ollama", "Dashboard API"],
    "DUM-E": ["Upload queue"],
    "U": [],
}
# Fixed node positions for the Agents hub graph (viewBox 0 0 760 260).
# JARVIS sits in the middle as orchestrator; the others orbit her.
HUB_NODE_POSITIONS = {
    "JARVIS": (380, 128),
    "FRIDAY": (118, 54),
    "EDITH": (642, 54),
    "DUM-E": (118, 210),
    "U": (642, 210),
}
# Edges between agents on the hub graph — a message between two agents
# lights up the edge between them.
HUB_EDGES = [
    ("JARVIS", "FRIDAY"), ("JARVIS", "EDITH"), ("JARVIS", "DUM-E"),
    ("JARVIS", "U"), ("FRIDAY", "DUM-E"), ("FRIDAY", "U"),
]

# Budgets + balances. (name, type, balance) — notes from copy.py.
# Budget periods are anchored to the salary date (the 28th); the first
# period is 2026-11-30 -> 2026-12-27, later ones run 28th -> 27th.
_ACCOUNT_ROWS = [
    ("Revolut Main", "main", 0.00),
    ("Revolut Credit Budget", "savings", 0.00),
    ("Revolut Personal Budget", "savings", 0.00),
    ("Revolut Savings", "savings", 2195.71),
    ("Revolut Combined Budget", "savings", 0.00),
    ("Revolut Combined Extra", "savings", 0.00),
    ("Revolut Joint", "main", 0.00),
    ("Lloyds Bank", "linked", 0.00),
    ("PayPal", "wallet", 1.54),
    ("Aqua Credit Card", "credit", 0.00),
]
ACCOUNT_SEED = [(name, type_, balance, ACCOUNT_NOTES[name])
                for name, type_, balance in _ACCOUNT_ROWS]

# (name, categories, daily_target, pot account name, rollover account
# name or None, period_start, period_end, notes)
BUDGET_SEED = [
    ("Personal Budget", "Work food", 2.50, "Revolut Personal Budget", None,
     "2026-11-30", "2026-12-27", BUDGET_NOTES["Personal Budget"]),
    ("Combined Budget", "Groceries,Eating out,Takeaway", 5.00,
     "Revolut Combined Budget", "Revolut Combined Extra",
     "2026-11-30", "2026-12-27", BUDGET_NOTES["Combined Budget"]),
]
# The budget period is derived from the anchor day (28th) at runtime
# (see services/finance.py); no period is stored. The old
# budget_period_start / budget_period_end settings were seeded but
# nothing read them, and they went stale after 28 Dec — they are
# deliberately NOT seeded here, and init_db deletes them from any
# DB that still has them (see DROPPED_SETTINGS below).
BUDGET_SETTINGS = [
    ("budget_anchor_day", "28"),
]

# Settings keys that used to be seeded and are now dropped: init_db
# deletes these on startup so no stale value survives anywhere.
DROPPED_SETTINGS = ("budget_period_start", "budget_period_end")

# Shops (v11): one list shared by money and groceries. (name, kind,
# notes). A shop is created the first time it is used; these three are
# the ones already in the live data.
SHOP_SEED = [
    ("Tesco", "supermarket", None),
    ("SpiceMarket", "market", "Dosa batter, Church Street, Liverpool"),
    ("Joe & The Juice", "takeaway", "60 Bold Street, Liverpool"),
]

# Categories (v11): one editable list for groceries, food and money.
# (name, kind, colour). The same name may exist under different kinds
# — UNIQUE(name, kind) in the schema — so grocery "Drinks"/"Snacks"
# and food "Drinks"/"Snacks" are four separate rows, one per kind.
CATEGORY_SEED = [
    # grocery
    ("Batter & flour", "grocery", "amber"),
    ("Eggs & dairy", "grocery", "yellow"),
    ("Rice & grains", "grocery", "brown"),
    ("Fruit & veg", "grocery", None),
    ("Meat", "grocery", None),
    ("Drinks", "grocery", None),
    ("Snacks", "grocery", None),
    ("Household", "grocery", None),
    # transaction (same order as the old TX_CATEGORIES list)
    ("Groceries", "transaction", "green"),
    ("Eating out", "transaction", "orange"),
    ("Takeaway", "transaction", "red"),
    ("Work food", "transaction", "teal"),
    ("Transport", "transaction", None),
    ("Bills", "transaction", None),
    ("Shopping", "transaction", None),
    ("Other", "transaction", None),
    # food
    ("Drinks", "food", "blue"),
    ("Snacks", "food", None),
]

# Waste reasons (v11): the user-editable "why was it wasted?" list.
# (label,) — is_active defaults to 1.
WASTE_REASON_SEED = [
    ("Past expiry date",),
    ("Gone off before the date",),
    ("Damaged / cracked",),
    ("Thrown away — didn't use it",),
    ("Other (write a note)",),
]
