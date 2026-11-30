#!/usr/bin/env python3
"""Configuration + structural constants (env vars, paths, enums).

User-facing *text* does not live here — see dashboard/copy.py. The
constants here are structure: field kinds, allowed values, categories,
upload limits. Seed *data* lives in dashboard/seeds.py.
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("DASHBOARD_DB", os.path.join(ROOT, "data", "dashboard.db"))
DATA_DIR = os.path.dirname(os.path.abspath(DB_PATH))
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
API_KEY = os.environ.get("DASHBOARD_API_KEY", "")
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
PORT = int(os.environ.get("PORT", "8080"))

# Donut colours for the Finance balances card, in account order
# (reused round-robin). Kept here so a visual change is one edit.
DONUT_COLORS = ["#4f46e5", "#16a34a", "#d97706", "#7c3aed",
                "#0891b2", "#dc2626", "#65a30d", "#db2777"]


CAL_NUMERIC = {"qty", "energy_kj", "kcal", "protein_g", "carbs_g", "sugars_g",
               "fat_g", "saturated_fat_g", "fibre_g", "sodium_mg", "salt_g",
               "price_listed", "discount", "amount_paid", "points_shown",
               "points_earned"}


CAL_REQUIRED = ("entry_date", "item", "kcal")


GROCERY_STATUSES = ("fresh", "used", "expired")


GROCERY_STORAGE = ("fridge", "freezer", "cupboard", "pantry", "other")


WORK_STATUSES = ("covered", "not_covered", "unknown")


CONTRACT_HOURS_DEFAULT = 37.5


AGENT_STATUSES = ("online", "working", "standby", "warning", "off")


AGENT_LEVELS = ("info", "warn", "alert")


AGENT_ICONS = {"JARVIS": "bot", "EDITH": "phone", "FRIDAY": "server",
               "DUM-E": "wrench", "U": "inbox"}


AGENT_CONNECTORS = {
    "JARVIS": ["Chat", "Calendar", "Gmail"],
    "EDITH": ["Phone"],
    "FRIDAY": ["Docker", "SSH", "Ollama", "Dashboard API"],
    "DUM-E": ["Upload queue"],
    "U": [],
}


HUB_NODE_POSITIONS = {
    "JARVIS": (380, 128),
    "FRIDAY": (118, 54),
    "EDITH": (642, 54),
    "DUM-E": (118, 210),
    "U": (642, 210),
}


HUB_EDGES = [
    ("JARVIS", "FRIDAY"), ("JARVIS", "EDITH"), ("JARVIS", "DUM-E"),
    ("JARVIS", "U"), ("FRIDAY", "DUM-E"), ("FRIDAY", "U"),
]


TASK_STATUSES = ("pending", "working", "done", "declined")


MESSAGE_KINDS = ("handoff", "note", "question", "answer", "reply")


TX_CATEGORIES = ["Transport", "Groceries", "Eating out", "Takeaway",
                 "Work food", "Bills", "Shopping", "Other"]


ACCOUNT_TYPES = ("main", "savings", "credit", "linked", "wallet")


UPLOAD_KINDS = ("food", "groceries", "receipt", "other", "auto")


UPLOAD_STATUSES = ("pending", "processing", "done", "needs_review", "failed")


ALLOWED_UPLOAD_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


MAX_UPLOAD_FILES = 10


