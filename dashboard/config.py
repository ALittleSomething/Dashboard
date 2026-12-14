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
# Private screenshot files (never under static/): organised
# screenshots/YYYY/MM/DD/<AGENT>/job-<id>.<ext>, auto-deleted
# after JOB_SCREENSHOT_RETENTION_SECONDS; metadata row is kept.
SCREENSHOT_DIR = os.environ.get(
    "DASHBOARD_SCREENSHOT_DIR", os.path.join(DATA_DIR, "screenshots"))
API_KEY = os.environ.get("DASHBOARD_API_KEY", "")
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
PORT = int(os.environ.get("PORT", "8080"))

# Jobs queue agent auth: SHA-256 hex digests of agent tokens ONLY —
# a plain token never appears in code, config or the DB. Either a
# JSON map {"EDITH": "<sha256hex>", ...} in
# DASHBOARD_AGENT_TOKEN_HASHES, or the single-agent fallback
# EDITH_AGENT_TOKEN_HASH (used only when EDITH is absent from the
# JSON map). Generate a hash with:
#   printf %s "$TOKEN" | sha256sum
AGENTS_UI_ENABLED = os.environ.get(
    "DASHBOARD_AGENTS_UI", "1").strip().lower() not in (
        "0", "false", "no", "off")
AGENT_TOKEN_HASHES = os.environ.get("DASHBOARD_AGENT_TOKEN_HASHES", "")
EDITH_AGENT_TOKEN_HASH = os.environ.get("EDITH_AGENT_TOKEN_HASH", "")

# Donut colours for the Finance balances card, in account order
# (reused round-robin). Kept here so a visual change is one edit.
DONUT_COLORS = ["#2dd4bf", "#8b5cf6", "#f59e0b", "#34d399",
                "#f472b6", "#38bdf8", "#a78bfa", "#fb7185"]


CAL_REQUIRED = ("entry_date", "item", "kcal")


# Units (audit R2 — a closed set that belongs in code, not a table).
# Each unit maps to (base unit, factor to base): g<->kg and ml<->L
# convert through the factor; every other unit converts only to
# itself. Eggs never convert to grams (no density is stored).
UNITS = {
    "pack": ("pack", 1),
    "carton": ("carton", 1),
    "item": ("item", 1),
    "egg": ("egg", 1),
    "g": ("g", 1),
    "kg": ("g", 1000),
    "ml": ("ml", 1),
    "L": ("ml", 1000),
    "bottle": ("bottle", 1),
    "slice": ("slice", 1),
    "tsp": ("tsp", 1),
    "other": ("other", 1),
}


def convert_qty(qty, from_unit, to_unit):
    """Convert qty from one unit to another, or None when there is no
    conversion path (eggs to grams, packs to ml, ...). g<->kg and
    ml<->L convert; everything else only converts to itself."""
    if from_unit == to_unit:
        return qty
    f_base, f_factor = UNITS.get(from_unit, (None, None))
    t_base, t_factor = UNITS.get(to_unit, (None, None))
    if f_base is None or t_base is None or f_base != t_base:
        return None
    return qty * f_factor / t_factor


# Computed batch statuses (from the grocery_batch_stock view):
# fresh / partially_used / used / expired. There is no stored
# status anywhere — these are the values the view can return.
GROCERY_STATUSES = ("fresh", "partially_used", "used", "expired")


GROCERY_STORAGE = ("fridge", "freezer", "cupboard", "pantry", "other")


WORK_STATUSES = ("covered", "not_covered", "unknown")


CONTRACT_HOURS_DEFAULT = 37.5


AGENT_STATUSES = ("online", "working", "standby", "warning", "off")


AGENT_LEVELS = ("info", "warn", "alert")


# AGENT_ICONS / AGENT_CONNECTORS live only in seeds.py (the single
# home for agent seed data) — the copies that used to be here were
# never imported and have been removed, so the two cannot drift apart.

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


# Tickets tab: railcard kinds per passenger, discount modes for the
# finder, and the most passengers one search covers.
TICKET_RAILCARDS = ("none", "26-30")


TICKET_DISCOUNT_MODES = ("none", "first-only", "per-purchase")


TICKET_MAX_PASSENGERS = 6


UPLOAD_STATUSES = ("pending", "processing", "done", "needs_review", "failed")


ALLOWED_UPLOAD_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


MAX_UPLOAD_FILES = 10


# Jobs queue (v13): work handed to an agent (EDITH on the PC) over
# HTTP long-poll. Types/statuses are closed sets; the limits below
# are the queue contract — payload/result caps, expiry window,
# stale-claim requeue and the long-poll ceiling.
JOB_TYPES = ("health", "screenshot", "antigravity", "powershell",
             "uia", "mouse", "keyboard")

JOB_STATUSES = ("awaiting_approval", "pending", "running",
                "completed", "failed", "expired")

JOB_EVENT_TYPES = ("created", "approved", "claimed", "completed",
                   "failed", "expired", "requeued")

JOB_PAYLOAD_MAX_BYTES = 64 * 1024
JOB_RESULT_MAX_BYTES = 3 * 1024 * 1024
JOB_DEFAULT_TTL_SECONDS = 60 * 60          # expires_at default: 1 h
JOB_MAX_TTL_SECONDS = 7 * 24 * 60 * 60     # expires_at ceiling: 7 d
JOB_DEFAULT_TIMEOUT_SECONDS = 300
# Long-running types get a longer default: a flat 300 s meant an
# antigravity job still working at 300+180 s was stale-requeued
# (and could then run twice). Explicit timeout_seconds still wins,
# clamped to JOB_MAX_TIMEOUT_SECONDS.
JOB_TYPE_TIMEOUT_DEFAULTS = {
    "antigravity": 3600,   # coding/audit runs routinely exceed 5 min
    "powershell": 900,
    "uia": 900,
}
JOB_MAX_TIMEOUT_SECONDS = 2 * 60 * 60
# Quota alert thresholds (% remaining): at/below -> level.
QUOTA_ALERT_THRESHOLDS = ((5, "critical"), (20, "warning"),
                          (50, "notice"))
# Knowledge hub v1: Markdown vault baked into the image from the
# repo (knowledge/); proposals land in the data volume inbox and
# are promoted into the vault by git, never written in place.
KNOWLEDGE_DIR = os.environ.get(
    "DASHBOARD_KNOWLEDGE_DIR", os.path.join(ROOT, "knowledge"))
KNOWLEDGE_INBOX_DIR = os.environ.get(
    "DASHBOARD_KNOWLEDGE_INBOX_DIR",
    os.path.join(DATA_DIR, "knowledge-inbox"))
KNOWLEDGE_FOLDERS = ("people", "projects", "system", "runbooks",
                     "skills", "commands", "decisions", "inbox")
JOB_MAX_ATTEMPTS = 3
JOB_STALE_GRACE_SECONDS = 180  # requeue at claimed + timeout + 180 s
JOB_LONG_POLL_MAX_SECONDS = 25
JOB_DEFAULT_AGENT = "EDITH"
JOB_SCREENSHOT_RETENTION_SECONDS = 3 * 24 * 60 * 60  # 3 days
JOB_SCREENSHOT_MAX_BYTES = 2 * 1024 * 1024


