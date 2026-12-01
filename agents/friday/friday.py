#!/usr/bin/env python3
"""FRIDAY — VPS operations agent for the dashboard crew.

Runs as its own container on arc-server (see docker-compose.yml). Loop:
heartbeat the dashboard every 60 s, full check every 5 min, task inbox
poll every 60 s.

PHASE 3 — THINKING OUT LOUD. Every check and action logs a thought
triple on agent_events (reason = WHY, detail = WHAT she did + WHAT
happened, event = short headline), in plain English. A healthy check
round logs exactly one calm line ("Health check: all clear — nothing
to fix") with the round's notes as its detail — the per-command SSH
lines no longer go to the feed (they stay in container stdout, the
audit trail). When she can't fix something she hands it off on the
crew conversation (agent_messages) — to JARVIS for problems, to DUM-E
when queue work is waiting. She also answers tasks from the Ask FRIDAY
inbox (POST /api/agents/tasks): restart a service/container, status,
resources, certs, queue status, "what are you doing". Requests outside
her capabilities are declined with the capability list — never a fake
success, never an invented result. Restarting docker or tailscaled is
always declined: either would cut her own connection.

ACCESS MODEL — FRIDAY has real terminal access to the host, but only
through a whitelist. It talks to the host as user `friday` over SSH
with its own keypair (`/keys/friday_key` in the container, mounted
read-only from the host). The host side forces `scripts/friday-shell`
as the command for that key: only whitelisted commands run, never an
open shell. FRIDAY can restart host services, read their logs and check
disk/memory — it cannot run anything else. See docs/agents-design.md
for the whitelist, the deploy steps and the sudoers entry that makes
`systemctl restart` work.

Checks (all read-only except restarting a watched service/container):
- Host services (jellyfin, nginx, mysql, tailscaled) via SSH
  `systemctl is-active`: restart one that is not active. Max 3 restarts
  per service per day, then alert-only — never a loop. On a failed
  restart, pull `systemctl status` + `journalctl` for the debug snippet.
- Failed systemd units via SSH `systemctl list-units --failed`.
- Containers (watch list below) via the Docker socket (fastest path);
  if the socket is unavailable, fall back to SSH `docker ps` /
  `docker restart`. Same 3-restarts-per-day cap.
- HTTP health of dashboard / Jellyfin / Cockpit / CloudPanel (the real
  user-facing signal — kept alongside the host checks).
- Host resources via SSH: `df -h` (warn over 85%), `free -m` (warn over
  90% used), `uptime` (warn if 1-min load is over 4.0 on the 4-vCPU VPS).
- TLS cert expiry for the three subdomains: via SSH
  `openssl s_client` when SSH is available, else Python ssl.
  Warn under 30 days, at most once per domain per day.
- Upload queue: FRIDAY claims one pending item at a time (every
  2 min), reads its photos from the dashboard data volume, analyses
  them with the local vision model (llava on Ollama), writes the
  resulting rows ONLY through the dashboard API and resolves the item
  (done / needs_review / failed). Anything it cannot identify with
  reasonable confidence goes to needs_review — never guessed.
- Nightly auto-expire (once a day, just after midnight, alongside
  the rollover): every batch past its expiry date gets one `expired`
  event for whatever is left, via POST /api/groceries/auto-expire
  (London dates, missed days caught up all at once). One summary
  event when something expired; never touches a batch with no expiry
  date, never touches money.

Every SSH command FRIDAY runs is printed to container stdout
(`docker logs friday` is the audit trail for its terminal access).
The activity feed shows one human-readable thought per check/action
instead — see "PHASE 3 — THINKING OUT LOUD" above.

Optional local-LLM summary: when a problem is found, one `docker exec`
into the ollama container (`ollama run dolphin-mistral`, 60 s timeout)
to summarise it in one plain line. Any failure -> skip silently and
log the plain facts instead. Never blocks the loop.

SAFETY (hard rules — there is no code path for any of these):
- NEVER touches SSH config, authorized_keys, UFW/firewall rules, MySQL
  data, CloudPanel config, or user passwords. It never installs or
  removes packages, never writes files on the host, never runs sudo
  itself (the wrapper elevates only `systemctl restart`, via a
  tightly-scoped sudoers entry — FRIDAY's commands never contain sudo).
- Only restarts services/containers from the watch lists. Never deletes
  data.
- Never writes the dashboard DB directly — queue results go through
  the API only (POST /api/calories, /api/transactions, /api/groceries,
  /api/transfers). Transactions carry payment_method / payment_path /
  reward_rate when the receipt shows them — never guessed.
  Never invents calories, prices or expiry dates: a value is only
  written when it is visible in the photo, printed on a label/menu, or
  stated by the user in the upload description.
- If the dashboard API is unreachable, retry with backoff and keep the
  last state; if SSH is unavailable (no key), host checks are skipped
  and the loop keeps running on HTTP + socket checks; it never crashes
  the loop on one failed check.

Env:
  DASHBOARD_URL        default http://100.86.98.93:8080
  DASHBOARD_API_KEY    required (from the dashboard .env)
  FRIDAY_HEARTBEAT_SECONDS  default 60
  FRIDAY_CHECK_SECONDS      default 300
  FRIDAY_QUEUE_SECONDS      default 120 (queue poll interval)
  FRIDAY_TASK_SECONDS       default 60 (task inbox poll interval)
  FRIDAY_QUEUE_ENABLED      1 = process queue items (default), 0 = watch only
  FRIDAY_DATA_DIR      default /data (dashboard data volume, read-only)
                       — FRIDAY reads upload photos from here
  OLLAMA_URL           default http://ollama:11434 (ai-core network)
  FRIDAY_VISION_MODEL  default llava:latest (pinned in
                       agents/friday/docker-compose.yml — the in-code
                       default below matches that pin)
  FRIDAY_SSH           1 = use SSH (default), 0 = disable host access
  FRIDAY_SSH_KEY       default /keys/friday_key (read-only mount)
  FRIDAY_SSH_HOST      default friday@100.86.98.93
  FRIDAY_SSH_TIMEOUT   default 30 (seconds per command)
  FRIDAY_DRY_RUN       1 = skip Docker (test mode, no socket needed)
  FRIDAY_HEALTH_URLS   JSON override for the health checks (testing)
  FRIDAY_CERT_DOMAINS  JSON override for the cert checks (testing)
  FRIDAY_DISK_PATH     default /host (mounted read-only root); falls back
                       to / when /host is not present (e.g. dry-run)

Usage:
  python friday.py [--once] [--dry-run]
  --once     run one heartbeat + one full check, then exit (testing)
  --dry-run  same as FRIDAY_DRY_RUN=1
"""
import argparse
import json
import os
import re
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib3
from datetime import date, datetime, timedelta, timezone

import requests

NAME = "FRIDAY"
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "http://100.86.98.93:8080").rstrip("/")
API_KEY = os.environ.get("DASHBOARD_API_KEY", "")
HEARTBEAT_SECONDS = int(os.environ.get("FRIDAY_HEARTBEAT_SECONDS", "60"))
CHECK_SECONDS = int(os.environ.get("FRIDAY_CHECK_SECONDS", "300"))
QUEUE_SECONDS = int(os.environ.get("FRIDAY_QUEUE_SECONDS", "120"))
TASK_SECONDS = int(os.environ.get("FRIDAY_TASK_SECONDS", "60"))
QUEUE_ENABLED = os.environ.get("FRIDAY_QUEUE_ENABLED", "1") not in ("", "0", "false", "False")
DATA_DIR = os.environ.get("FRIDAY_DATA_DIR", "/data")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434").rstrip("/")
# The vision model tag is pinned to llava:latest in
# agents/friday/docker-compose.yml (FRIDAY_VISION_MODEL), and the
# in-code default below matches that pin — local runs without the
# compose env (e.g. the test suites) use the same tag the deployed
# container does. No versioned tag beyond :latest is recorded
# anywhere in the repo (docs, README and the test stub all say
# "llava:latest", and the model was pulled as `ollama pull llava`,
# 4.7 GB) — so :latest is the only evidenced tag; do NOT "pin" this
# to llava:13b or llava:7b on a guess. To pin a digest, run
# `ollama show llava:latest` on the VPS at deploy time and record
# the digest here.
VISION_MODEL = os.environ.get("FRIDAY_VISION_MODEL", "llava:latest")
DRY_RUN = os.environ.get("FRIDAY_DRY_RUN", "") not in ("", "0", "false", "False")
SSH_ENABLED = os.environ.get("FRIDAY_SSH", "1") not in ("", "0", "false", "False")
SSH_KEY = os.environ.get("FRIDAY_SSH_KEY", "/keys/friday_key")
SSH_HOST = os.environ.get("FRIDAY_SSH_HOST", "friday@100.86.98.93")
SSH_TIMEOUT = int(os.environ.get("FRIDAY_SSH_TIMEOUT", "30"))

# Services FRIDAY may restart on the host (via the friday-shell whitelist).
HOST_SERVICES = ["jellyfin", "nginx", "mysql", "tailscaled"]
# Containers FRIDAY may restart (via the Docker socket, or SSH fallback).
WATCH_CONTAINERS = ["dashboard", "portainer", "ollama", "open-webui"]
MAX_RESTARTS_PER_DAY = 3

# (label, url, expected status, ignore cert). Cockpit/CloudPanel use
# self-signed certs, so verification is off for them only.
DEFAULT_HEALTH_URLS = [
    ("Dashboard", "http://100.86.98.93:8080/login", 200, False),
    ("Jellyfin", "https://jellyfin.mynetw0rk.com/", 302, False),
    ("Cockpit", "https://100.86.98.93:9090", 200, True),
    ("CloudPanel", "https://100.86.98.93:8443", 302, True),
]
CERT_DOMAINS = ["jellyfin.mynetw0rk.com", "cockpit.mynetw0rk.com",
                "wenz.mynetw0rk.com"]
DISK_WARN_PCT = 85
MEM_WARN_PCT = 90
LOAD_WARN = 4.0  # 1-min load average; the VPS has 4 vCPUs
CERT_WARN_DAYS = 30
OLLAMA_MODEL = "dolphin-mistral"
OLLAMA_TIMEOUT = 60

# Queue vision analysis (phase 2). llava is the local vision model on
# Ollama; CPU inference is slow, so the timeout is generous and photos
# are downscaled before sending (see _prepare_images).
VISION_TIMEOUT = 300
CONFIDENCE_MIN = 70  # below this, the item goes to needs_review, never done
VISION_MAX_IMAGES = 6
VISION_MAX_DIM = 1024
VISION_PROMPT = """You are analysing photos uploaded to a food/finance tracker. The uploader says this is: "{kind}" and wrote: "{description}".

Look at the photo(s) and reply with ONLY a JSON object, no other text, no markdown:

{{
  "type": "food | groceries | receipt | other",
  "confidence": 0-100,
  "store": "shop or restaurant name, or null",
  "items": [
    {{"name": "item name", "quantity": 1, "unit": "pack", "price": 1.23, "expiry_date": "YYYY-MM-DD or null", "barcode": "EAN/UPC barcode number printed on the packaging, or null", "notes": "anything visible"}}
  ],
  "total_price": 12.34,
  "receipt_date": "YYYY-MM-DD or null",
  "payment_method": "card or account the receipt shows was used (e.g. Zilch), or null",
  "account": "account or pot the receipt shows the money came from (e.g. Revolut Main, HSBC), or null",
  "payment_path": "full payment route if shown (e.g. Zilch -> PayPal+ -> Revolut), or null",
  "reward_rate": "cashback % if shown on the receipt, or null",
  "dish": "name of the dish if this is a cooked meal, or null",
  "calories_visible": {{"item": "name", "kcal": 123}} or null,
  "summary": "one plain line describing what you see"
}}

Rules:
- Only report what you can actually see or read in the photo. Never guess a price, expiry date or calorie number.
- calories_visible: only fill in when a calorie number is printed on packaging, a menu or a receipt in the photo.
- payment_method / payment_path / reward_rate: only fill in when the receipt or photo shows them — never guess which card was used.
- account: only when the receipt or photo shows which account or pot the money came from — never guess.
- expiry_date: only when printed on packaging and readable.
- Numbers must be plain numbers, not strings.
- If you cannot identify anything, return confidence 0 and an empty items list."""

# Account labels a receipt can name -> the dashboard account the money
# actually leaves. THE shared home is scripts/payment_parsers.py
# (ACCOUNT_ALIASES): the Dockerfile copies that module into the FRIDAY
# image at build time, so this import is the single source — the Gmail
# sync and FRIDAY can never drift apart. The fallback below is ONLY
# for running friday.py outside its image (local dev / the test
# suites, where scripts/ is not on sys.path); it must stay identical
# to the shared map. Only unambiguous mappings live here: Revolut /
# Zilch money ultimately leaves Revolut Main (Zilch charges PayPal+,
# which he tops up from Main). Anything ambiguous — Uber Money, Curve,
# Aqua — stays unresolved and is held for review rather than guessed.
try:
    from payment_parsers import ACCOUNT_ALIASES
except ImportError:  # noqa: BLE001 — outside the image, see above
    ACCOUNT_ALIASES = {
        "revolut": "Revolut Main",
        "revolut metal": "Revolut Main",
        "zilch": "Revolut Main",
        "hsbc": "HSBC Advance",
        "monzo": "Monzo",
        "paypal": "PayPal",
    }


def _resolve_account_id(result, accounts):
    """Map the account a receipt names to a dashboard account id, so
    the balance is deducted from the right pot. Tries, in order:
    the vision `account` field, the `payment_method` (a card whose
    funding account is unambiguous, e.g. Zilch), and the last leg of
    the `payment_path` (the funding account, e.g. Revolut in
    "Zilch -> PayPal+ -> Revolut"). Exact name first, then the alias
    map above. Returns None when nothing resolves — the caller must
    then hold the upload for review, never post it account-less and
    never guess a pot."""
    by_name = {a.get("name", "").lower(): a["id"] for a in accounts or []}
    labels = []
    if result.get("account"):
        labels.append(str(result.get("account")))
    if result.get("payment_method"):
        labels.append(str(result.get("payment_method")))
    path = str(result.get("payment_path") or "")
    if "->" in path:
        labels.append(path.split("->")[-1])
    for label in labels:
        key = label.strip().lower()
        if not key:
            continue
        if key in by_name:
            return by_name[key]
        target = ACCOUNT_ALIASES.get(key)
        if target and target.lower() in by_name:
            return by_name[target.lower()]
    return None


urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

STOP = False


def _handle_signal(_signum, _frame):
    global STOP
    STOP = True


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


def _today():
    return datetime.now().strftime("%Y-%m-%d")


def _last_sunday(year, month):
    """The date of the last Sunday in a month (for the BST rule)."""
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() + 1) % 7)


def _london_offset_hours(utc_dt):
    """UTC offset of Europe/London at a UTC datetime: +1 in BST, else 0.

    BST runs from 01:00 UTC on the last Sunday in March to 01:00 UTC
    on the last Sunday in October. Pure Python on purpose: the FRIDAY
    image carries no tzdata guarantee, and the dashboard service owns
    the canonical London handling — this is only for working out which
    *date* a nightly run belongs to.
    """
    year = utc_dt.year
    start = datetime(year, 3, _last_sunday(year, 3).day, 1, 0,
                     tzinfo=timezone.utc)
    end = datetime(year, 10, _last_sunday(year, 10).day, 1, 0,
                   tzinfo=timezone.utc)
    return 1 if start <= utc_dt < end else 0


def london_today(now=None):
    """Today's date in Europe/London.

    `now` is a UTC datetime (or a date, returned as-is); with no
    argument the clock is read here. The container runs on UTC, so a
    naive datetime.now() would put a run just after midnight a day out
    in summer: 23:00–23:59 UTC is already tomorrow in London, and
    00:00–00:59 UTC in winter is still yesterday there. The nightly
    jobs (auto-expire, rollover catch-up) are dated by this, not by
    the container clock.
    """
    if now is None:
        utc = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        utc = now if now.tzinfo is not None else now.replace(
            tzinfo=timezone.utc)
    else:
        return now
    return (utc + timedelta(hours=_london_offset_hours(utc))).date()


def _short(text, limit=200):
    """First line of text, truncated — for one-line event summaries."""
    line = (text or "").strip().splitlines()
    line = line[0].strip() if line else ""
    return line if len(line) <= limit else line[:limit - 3] + "..."


# ---------------------------------------------------------------- dashboard API

class DashboardAPI:
    """Thin client for the dashboard API, with retries + backoff."""

    def __init__(self, base_url, api_key):
        self.base_url = base_url
        self.api_key = api_key
        self.last_ok = True

    def call(self, method, path, payload=None, retries=3):
        """Return parsed JSON, or None after retries (never raises)."""
        url = self.base_url + path
        headers = {"X-Api-Key": self.api_key}
        delay = 2
        for attempt in range(retries):
            try:
                r = requests.request(method, url, json=payload,
                                     headers=headers, timeout=10)
                if r.status_code in (200, 201):
                    self.last_ok = True
                    return r.json()
                print(f"[{NAME}] API {method} {path} -> HTTP {r.status_code}",
                      file=sys.stderr)
                return None
            except requests.RequestException as e:
                print(f"[{NAME}] API {method} {path} failed "
                      f"(attempt {attempt + 1}/{retries}): {e}", file=sys.stderr)
                if attempt < retries - 1:
                    time.sleep(delay)
                    delay = delay * 2 + 1
        self.last_ok = False
        return None

    def heartbeat(self, status, task, last_action=None):
        payload = {"name": NAME, "status": status, "current_task": task}
        if last_action:
            payload["last_action"] = last_action
        return self.call("POST", "/api/agents/heartbeat", payload)

    def event(self, level, text, reason=None, detail=None):
        """Log one activity line, optionally with FRIDAY's thought triple.

        reason = WHY she did it (plain English), detail = what she did
        and what happened. The dashboard shows the triple; the headline
        (text) stays short.
        """
        print(f"[{NAME}] {level.upper()}: {text}", flush=True)
        payload = {"agent": NAME, "level": level, "event": text}
        if reason:
            payload["reason"] = reason
        if detail:
            payload["detail"] = detail
        return self.call("POST", "/api/agents/event", payload)

    def message(self, to_agent, kind, text):
        """Send one crew message (FRIDAY -> another agent)."""
        return self.call("POST", "/api/agents/message",
                         {"from_agent": NAME, "to_agent": to_agent,
                          "kind": kind, "message": text})

    def tasks(self, status=None):
        path = "/api/agents/tasks"
        if status:
            path += f"?status={status}"
        return self.call("GET", path)

    def task_claim(self, task_id, agent):
        return self.call("POST", f"/api/agents/tasks/{task_id}/claim",
                         {"agent": agent})

    def task_resolve(self, task_id, status, reply):
        return self.call("POST", f"/api/agents/tasks/{task_id}/resolve",
                         {"status": status, "reply": reply})

    def agents(self):
        return self.call("GET", "/api/agents") or []

    def queue_pending(self):
        data = self.call("GET", "/api/queue/pending")
        return data.get("pending") if isinstance(data, dict) else None

    def queue_list(self, status=None):
        path = "/api/queue"
        if status:
            path += f"?status={status}"
        return self.call("GET", path)

    def queue_claim(self, item_id, agent):
        return self.call("POST", f"/api/queue/{item_id}/claim",
                         {"agent": agent})

    def queue_resolve(self, item_id, status, summary):
        return self.call("POST", f"/api/queue/{item_id}/resolve",
                         {"status": status, "result_summary": summary})

    def queue_requeue(self, item_id):
        """Re-queue a stuck item: processing -> pending (dashboard
        endpoint POST /api/queue/<id>/requeue — NOT YET IMPLEMENTED
        dashboard-side, see sweep_stuck_queue). Returns the parsed
        row, or None when the endpoint is missing / the call fails
        (the API client returns None for any non-200, never raises).
        """
        return self.call("POST", f"/api/queue/{item_id}/requeue", {})

    def transfers(self):
        """All transfers (GET /api/transfers), or [] on failure —
        used only to seed the last-rolled date after a restart (see
        _seed_last_rollover_date)."""
        rows = self.call("GET", "/api/transfers")
        return rows if isinstance(rows, list) else []

    # Queue results are written ONLY through these API calls — FRIDAY
    # never writes the dashboard DB directly.
    def add_calories(self, entry):
        return self.call("POST", "/api/calories", entry)

    def add_transaction(self, tx):
        return self.call("POST", "/api/transactions", tx)

    def accounts(self):
        """All dashboard accounts (GET /api/accounts), or [] on
        failure — used to resolve an account id before posting a
        transaction (no spending without an account)."""
        rows = self.call("GET", "/api/accounts")
        return rows if isinstance(rows, list) else []

    def add_transfer(self, transfer):
        """Move money between accounts (POST /api/transfers).

        transfer: {"from_account_id", "to_account_id", "amount"
        [, "transfer_date", "note"]}. The API validates both accounts
        exist and differ; it never blocks for insufficient balance —
        a transfer that takes an account below zero goes through and
        comes back with a "warning" instead."""
        return self.call("POST", "/api/transfers", transfer)

    def rollover(self, day=None):
        """Run the daily budget rollover (POST /api/budgets/rollover).

        No day = yesterday (the endpoint's default). Returns the
        parsed {"day": ..., "results": [...]} or None on failure.
        The endpoint does ALL the work server-side — it computes each
        budget's unspent for the day and creates the transfer into
        the rollover pot, idempotently by date. FRIDAY never computes
        the rollover herself and never writes to the DB directly."""
        payload = {"day": day} if day else {}
        return self.call("POST", "/api/budgets/rollover", payload)

    def resolve_shop(self, merchant):
        """Resolve merchant text to a shop via the API (GET
        /api/shops/resolve — the shop_aliases table, then shop names;
        audit C2/B18). Returns the parsed {"shop_id", "match",
        "suggestion"} dict, or None when the API is unreachable.
        shop_id None means no match: the caller must NOT invent a
        shop — post without shop_id and let the merchant text stand."""
        if not merchant:
            return None
        from urllib.parse import quote
        return self.call(
            "GET", "/api/shops/resolve?merchant="
            + quote(str(merchant), safe=""))

    def auto_expire(self, day=None):
        """Run the nightly auto-expire for one day (POST
        /api/groceries/auto-expire). No day = today (London, per the
        endpoint). Returns {"day", "expired": [...], "count"} or
        None on failure. The endpoint does ALL the work server-side
        (only what's left, never a batch with no expiry date, never
        money) — FRIDAY only reports it."""
        path = "/api/groceries/auto-expire"
        if day:
            path += "?day=" + str(day)
        return self.call("POST", path, {})

    def lookup_barcode(self, barcode, name=None):
        """Barcode lookup, local-first then Open Food Facts, cached
        (POST /api/foods/lookup-barcode). FRIDAY never calls OFF
        directly and never duplicates the lookup logic. Returns the
        parsed result (source 'product' / 'food' /
        'open_food_facts' / 'unknown' / 'unavailable') or None when
        the API is unreachable. 'unknown' means the food was saved
        with NULL macros by the API — never 0."""
        if not barcode:
            return None
        payload = {"barcode": str(barcode).strip()}
        if name:
            payload["name"] = name
        return self.call("POST", "/api/foods/lookup-barcode", payload)

    def search_products(self, query):
        """Products matching a name (GET /api/products?q=...), exact
        first then contains — or [] on failure / no query."""
        if not query:
            return []
        from urllib.parse import quote
        rows = self.call("GET", "/api/products?q="
                         + quote(str(query), safe=""))
        return rows if isinstance(rows, list) else []

    def product(self, product_id):
        """One product with its batches' computed stock (the API
        orders batches earliest-expiry first, so the first with
        stock is the FIFO pick) — or None on failure."""
        if not product_id:
            return None
        return self.call("GET", f"/api/products/{product_id}")

    def configs(self):
        """Saved configs (GET /api/configs) — or [] on failure."""
        rows = self.call("GET", "/api/configs")
        return rows if isinstance(rows, list) else []

    def recipes(self):
        """Saved recipes (GET /api/recipes) — or [] on failure."""
        rows = self.call("GET", "/api/recipes")
        return rows if isinstance(rows, list) else []

    def recipe(self, recipe_id):
        """One recipe with its ingredient lines — or None on failure."""
        if not recipe_id:
            return None
        return self.call("GET", f"/api/recipes/{recipe_id}")

    def entries_on(self, entry_date):
        """Calorie entries for one day (GET /api/calories?date=...) —
        or [] on failure. Used for the B11 already-logged check
        before FRIDAY creates an entry from a photo."""
        if not entry_date:
            return []
        rows = self.call("GET", "/api/calories?date=" + str(entry_date))
        return rows if isinstance(rows, list) else []

    def merge_products(self, keep_id, drop_id):
        """Merge two duplicate products (POST /api/products/merge):
        batches, barcodes and recipe ingredients move to keep_id and
        drop_id is deleted. Returns the parsed result or None."""
        return self.call("POST", "/api/products/merge",
                         {"keep_id": keep_id, "drop_id": drop_id})

    def add_grocery(self, item):
        return self.call("POST", "/api/groceries", item)


# ---------------------------------------------------------------- SSH to the host

class SSHRunner:
    """Runs whitelisted commands on the host as user `friday` via SSH.

    The host side forces `scripts/friday-shell` for this key, so only
    whitelisted commands run — never an open shell. If the key file is
    missing or SSH is disabled, the runner is inert: host checks are
    skipped instead of crashing (dry-run / local testing).
    """

    def __init__(self, key_path, host, enabled=True, timeout=30):
        self.key_path = key_path
        self.host = host
        self.timeout = timeout
        self.enabled = bool(enabled and os.path.isfile(key_path))
        if enabled and not self.enabled:
            print(f"[{NAME}] SSH key not found at {key_path} — host "
                  f"checks disabled", file=sys.stderr)

    def run(self, command, timeout=None):
        """Run one whitelisted command.

        Returns (rc, stdout, stderr). rc is None when SSH is disabled,
        the command times out, or the ssh binary itself cannot be
        launched; a failed connection returns ssh's own exit code
        (e.g. 255). Never raises.
        """
        if not self.enabled:
            return None, "", "ssh disabled (no key)"
        cmd = ["ssh", "-i", self.key_path,
               "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=accept-new",
               "-o", "ConnectTimeout=10",
               self.host, command]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout or self.timeout)
            return proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            return None, "", "ssh timed out"
        except Exception as e:  # noqa: BLE001 — ssh binary missing etc.
            return None, "", str(e)


def run_local(command, timeout=30):
    """Run a command locally (dry-run stand-in for a host command).

    Returns (rc, stdout, stderr); never raises. Only used for df/free/
    uptime in dry-run, where the container sees the same host values.
    """
    try:
        proc = subprocess.run(shlex.split(command), capture_output=True,
                              text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as e:  # noqa: BLE001
        return None, "", str(e)


# ---------------------------------------------------------------- checks

def cert_days_left_python(domain):
    """Days until a domain's TLS cert expires, via Python ssl (raises)."""
    ctx = ssl.create_default_context()
    with socket.create_connection((domain, 443), timeout=10) as sock:
        with ctx.wrap_socket(sock, server_hostname=domain) as ssock:
            cert = ssock.getpeercert()
    expiry = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z")
    expiry = expiry.replace(tzinfo=timezone.utc)
    return (expiry - datetime.now(timezone.utc)).days


def cert_days_left_openssl_output(stdout):
    """Parse `notAfter=Dec 27 23:59:59 2026 GMT` from s_client output."""
    m = re.search(r"notAfter=(.+)", stdout or "")
    if not m:
        raise ValueError("no notAfter line in openssl output")
    expiry = datetime.strptime(m.group(1).strip(), "%b %d %H:%M:%S %Y %Z")
    expiry = expiry.replace(tzinfo=timezone.utc)
    return (expiry - datetime.now(timezone.utc)).days


def parse_df(stdout):
    """Used % of the `/` filesystem from `df -h` output."""
    for line in (stdout or "").splitlines():
        fields = line.split()
        if len(fields) >= 6 and fields[-1] == "/":
            return int(fields[4].rstrip("%"))
    raise ValueError("no '/' line in df output")


def parse_free(stdout):
    """Used % of memory from `free -m` output."""
    for line in (stdout or "").splitlines():
        fields = line.split()
        if fields and fields[0] == "Mem:":
            total, used = float(fields[1]), float(fields[2])
            return used / total * 100 if total else 0.0
    raise ValueError("no Mem: line in free output")


def parse_uptime(stdout):
    """1-min load average from `uptime` output."""
    m = re.search(r"load average:\s*([0-9.]+)", stdout or "")
    if not m:
        raise ValueError("no load average in uptime output")
    return float(m.group(1))


def parse_failed_units(stdout):
    """Unit names from `systemctl list-units --failed` output."""
    units = []
    for line in (stdout or "").splitlines():
        m = re.match(r"\s*(\S+\.(?:service|socket|mount|timer|target|device|scope|slice|path))\s+loaded\s+failed", line)
        if m:
            units.append(m.group(1))
    return units


# ---------------------------------------------------------------- task inbox

# Services FRIDAY may restart on request (host services via SSH).
RESTART_SERVICES = ("jellyfin", "nginx", "mysql", "tailscaled", "docker")
# Containers FRIDAY may restart on request (Docker socket / SSH fallback).
RESTART_CONTAINERS = ("dashboard", "portainer", "ollama", "open-webui")
# Restarting either of these would cut FRIDAY's own connection, so a
# request to restart one is always declined with the reason.
BLOCKED_RESTARTS = {
    "docker": "restarting docker would stop my own container",
    "tailscaled": "restarting tailscaled would cut my connection to the server",
}
# The crew, for routing task replies ("Wenura" asks in the web form, so
# his replies go to JARVIS, who talks to him in chat).
CREW = ("JARVIS", "FRIDAY", "EDITH", "DUM-E", "U")
CAPABILITY_LIST = (
    "restart a service or container (jellyfin, nginx, mysql, dashboard, "
    "portainer, ollama, open-webui); a status/health report; a disk, memory "
    "and load report; a certificate report; the upload-queue status; run "
    "the daily budget rollover; or tell you what I'm doing right now. I "
    "can't restart docker or tailscaled myself — that would cut my own "
    "connection, so a human has to do those."
)


def missed_rollover_days(now, last_rollover_date):
    """Pure computation: every day that still needs rolling, oldest first.

    `now` is a datetime (or date); `last_rollover_date` is the day
    string FRIDAY last rolled for, or None when she has never rolled
    (e.g. just restarted with no history to seed from). A day needs
    rolling once it has ended, i.e. up to yesterday — never today.

    - last rolled == yesterday (or today / in the future) -> [].
    - last rolled 3 days ago -> the 3 days since, ending yesterday.
    - last rolled is None -> [yesterday] only. With no history she
      cannot know how far back the gap goes, and backfilling unbounded
      history would be a guess; the transfers API seed (see
      _seed_last_rollover_date) supplies the history when it can.
    Returns a list of "YYYY-MM-DD" strings, oldest first. Never
    raises on a malformed last_rollover_date — that is treated as
    "never rolled".
    """
    today = now.date() if isinstance(now, datetime) else now
    yesterday = today - timedelta(days=1)
    if not last_rollover_date:
        return [yesterday.strftime("%Y-%m-%d")]
    try:
        last = datetime.strptime(str(last_rollover_date)[:10],
                                 "%Y-%m-%d").date()
    except ValueError:
        return [yesterday.strftime("%Y-%m-%d")]
    if last >= yesterday:
        return []
    days = []
    day = last + timedelta(days=1)
    while day <= yesterday:
        days.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return days


def last_rolled_date_from_transfers(transfers):
    """Pure helper: the latest day a rollover transfer was made for.

    Rollover transfers carry transfers.rollover_day = the day they
    roll (audit O4: the column is the machine fact; the note is only
    the human label). A transfer counts ONLY when rollover_day is
    set — a manual transfer whose note happens to start with
    "Rollover: " is never counted. Pre-migration-009 rows have
    rollover_day NULL and are not counted either: the guard never
    rolls that far back from a fresh seed (yesterday only), and the
    endpoint's own _rollover_due is rollover_day-based too, so
    counting them here would be the last note-match in the system.
    Returns that latest "YYYY-MM-DD", or None when no rollover
    transfer exists / nothing parses. Used to seed
    _last_rollover_date after a restart, so a multi-day outage is
    caught up even though the in-memory guard was reset.
    """
    latest = None
    for row in transfers or []:
        if not isinstance(row, dict):
            continue
        day = str(row.get("rollover_day") or "")[:10]
        if not day:
            continue
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            continue
        if latest is None or day > latest:
            latest = day
    return latest


def should_rollover(now, last_rollover_date):
    """Pure decision: the next day to roll, or None when nothing is due.

    Kept for compatibility — it is missed_rollover_days() truncated
    to the first (oldest) unrolled day. check_rollover() rolls the
    whole list, not just this one, so a multi-day outage is caught up
    day by day instead of losing every day but the last.
    """
    days = missed_rollover_days(now, last_rollover_date)
    return days[0] if days else None


def missed_auto_expire_days(now, last_auto_expire_date):
    """Pure computation: every day that still needs auto-expiring,
    oldest first — the same catch-up rule as missed_rollover_days.

    `now` is a UTC datetime (or a London date); days are Europe/London
    dates, up to yesterday — never today, because a batch only expires
    once its date has passed. With no history, yesterday only: the
    endpoint sweeps every batch with expiry before the day it is
    given, so even the yesterday-only run catches batches that expired
    days ago (their event is dated yesterday, not their actual
    expiry+1 — the waste is still recorded, only the event date is
    approximate). Never raises on a malformed last date — that is
    treated as "never run".
    """
    return missed_rollover_days(london_today(now), last_auto_expire_date)


def _norm_name(name):
    """Lower-cased, whitespace/punctuation-collapsed name for matching."""
    if not name:
        return ""
    name = re.sub(r"[^a-z0-9&+ ]", " ", str(name).lower())
    return re.sub(r"\s+", " ", name).strip()


def match_config(configs, dish):
    """Match a dish to saved configs: exact name first, then contains.

    Returns (exact, others): exact is the config dict or None; others
    are the contains matches (excluding the exact one). Never raises;
    empty input -> (None, []).
    """
    if not dish or not configs:
        return None, []
    want = _norm_name(dish)
    others = []
    for c in configs or []:
        if not isinstance(c, dict):
            continue
        name = _norm_name(c.get("name"))
        if not name:
            continue
        if name == want:
            return c, []
        if want in name or name in want:
            others.append(c)
    return None, others


def format_config_suggestion(config):
    """'Name, 595 kcal — log this config?' (kcal None is flagged,
    never shown as 0)."""
    name = config.get("name") or "saved config"
    kcal = config.get("kcal")
    if kcal is None:
        return f"{name} — log this config? (its kcal is unknown)"
    return f"{name}, {int(kcal)} kcal — log this config?"


def duplicate_entry_today(entries, dish):
    """The entry for this dish already logged on that day, or None.

    Matches on the item name (case-insensitive); the caller passes
    the day's entries (GET /api/calories?date=...). Never raises.
    """
    if not dish or not entries:
        return None
    want = _norm_name(dish)
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        if _norm_name(e.get("item")) == want:
            return e
    return None


def fifo_batch(batches):
    """First batch with stock left, from a product's batch list.

    The API orders batches earliest-expiry first, so the first with
    stock is the FIFO pick (audit B5). Never raises.
    """
    for b in batches or []:
        if not isinstance(b, dict):
            continue
        try:
            if float(b.get("qty_remaining") or 0) > 0:
                return b
        except (TypeError, ValueError):
            continue
    return None


# Upload-queue items stuck in `processing` are re-queued after this
# long without being resolved (a normal vision run takes minutes at
# most, so 30 min means FRIDAY died between claim and resolve).
STUCK_QUEUE_MINUTES = 30


def _parse_claimed_at(value):
    """A claimed_at timestamp as a naive datetime, or None.

    claimed_at is written by SQLite as "YYYY-MM-DD HH:MM:SS"
    (datetime('now')); ISO "T" separators and fractional seconds
    are tolerated too. Anything else -> None (the item is then
    never treated as stuck — safer than re-queueing on a guess).
    """
    if not value:
        return None
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def find_stuck_queue_items(items, now, stale_minutes=STUCK_QUEUE_MINUTES):
    """Pure computation: which queue rows are stuck in `processing`.

    `items` are queue dicts as returned by GET /api/queue (which
    carries claimed_at once migration 010 adds the column). A row is
    stuck only when ALL of these hold: status is exactly
    "processing", claimed_at parses, and it was claimed more than
    `stale_minutes` ago. Everything else — pending / done /
    needs_review / failed, a recent claim, a missing or unparseable
    claimed_at — is left alone. Returns the stuck rows, oldest
    claim first. Never raises.
    """
    now = now if isinstance(now, datetime) else datetime.combine(now, datetime.min.time())
    cutoff = now - timedelta(minutes=stale_minutes)
    stuck = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "") != "processing":
            continue
        claimed = _parse_claimed_at(item.get("claimed_at"))
        if claimed is None or claimed >= cutoff:
            continue
        stuck.append(item)
    stuck.sort(key=lambda it: _parse_claimed_at(it.get("claimed_at"))
               or datetime.min)
    return stuck


def parse_task_request(request):
    """Map a free-text task to (intent, target).

    Pure function (no I/O) so it can be unit-tested without a server.
    Intents: restart_service, restart_container, status, resources,
    certs, queue, rollover, doing, unknown. target is a service/container name
    for restarts, else None.
    """
    text = re.sub(r"[-_]", " ", (request or "").strip().lower())
    text = re.sub(r"\s+", " ", text)
    restart = re.search(
        r"\brestart\b.*?\b(jellyfin|nginx|mysql|tailscaled|docker|"
        r"dashboard|portainer|ollama|open webui)\b", text)
    if restart:
        target = restart.group(1).replace(" ", "-")
        if target in RESTART_SERVICES:
            return ("restart_service", target)
        return ("restart_container", target)
    if re.search(r"\bwhat are you (doing|up to|working on)\b", text):
        return ("doing", None)
    if re.search(r"\broll ?over\b", text):
        return ("rollover", None)
    if re.search(r"\b(queue|upload)\b", text):
        return ("queue", None)
    if re.search(r"\b(cert|certificate|ssl|expir)", text):
        return ("certs", None)
    if re.search(r"\b(disk|memory|ram|load|cpu|space|resource)", text):
        return ("resources", None)
    if re.search(r"\b(status|health|everything (ok|okay|alright)|all good|"
                 r"how (are|is) (you|the server|everything))\b", text):
        return ("status", None)
    return ("unknown", None)


# ---------------------------------------------------------------- vision values

def extract_vision_json(text):
    """Pull the first balanced {...} JSON object out of model output.

    llava is asked for JSON only, but it may still wrap it in prose —
    so try a plain parse first, then a balanced-brace scan.
    Returns the dict, or None when nothing parses.
    """
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(text[start:i + 1])
                    return data if isinstance(data, dict) else None
                except ValueError:
                    return None
    return None


def _clean_str(value, limit=120):
    if value is None:
        return None
    s = str(value).strip()
    return s[:limit] if s else None


def _clean_number(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _clean_price(value):
    """A price in £, or None (must be a sane positive number)."""
    n = _clean_number(value)
    return n if n is not None and n < 10000 else None


def _clean_kcal(value):
    """A calorie figure, or None (must be a sane positive number)."""
    n = _clean_number(value)
    return int(n) if n is not None and n <= 5000 else None


def _clean_reward_rate(value):
    """A cashback % (0-100), or None. 0 is a real rate (no cashback),
    so unlike _clean_number it is kept."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if 0 <= n <= 100 else None


def _payment_fields(result):
    """How a purchase was paid, from a vision result — only the keys
    the photo/receipt actually showed. The vision prompt only fills
    these in when they are visible, so an absent key means unknown,
    never guessed: the API leaves those columns NULL."""
    out = {}
    method = _clean_str(result.get("payment_method"), limit=60)
    if method:
        out["payment_method"] = method
    path = _clean_str(result.get("payment_path"), limit=200)
    if path:
        out["payment_path"] = path
    rate = _clean_reward_rate(result.get("reward_rate"))
    if rate is not None:
        out["reward_rate"] = rate
    return out


def _clean_expiry(value):
    """An expiry date (YYYY-MM-DD) within today..today+366d, else None.

    A date outside that window is almost certainly a misread — a
    readable expiry is never a year away for fresh food.
    """
    if not value:
        return None
    try:
        d = datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    today = datetime.now().date()
    if today <= d <= today + timedelta(days=366):
        return d.strftime("%Y-%m-%d")
    return None


def _clean_past_date(value):
    """A date (YYYY-MM-DD) on or before today, else None (receipt dates)."""
    if not value:
        return None
    try:
        d = datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return d.strftime("%Y-%m-%d") if d <= datetime.now().date() else None


def parse_description_food(description):
    """(dish, kcal) from a user description like 'cheeseburger, 840 kcal'.

    Both halves are user-stated facts, so FRIDAY may use them. Returns
    (None, None) when the description does not name a dish + calories.
    """
    if not description:
        return None, None
    m = re.search(r"(.{2,60}?)[,;:\-–]\s*(\d{2,4})\s*(?:kcal|calories)\b",
                  description, re.IGNORECASE)
    if not m:
        m = re.search(r"(.{2,60}?)\s+(\d{2,4})\s*(?:kcal|calories)\b",
                      description, re.IGNORECASE)
    if not m:
        return None, None
    dish = m.group(1).strip().strip(",;:-–")
    kcal = _clean_kcal(m.group(2))
    if not dish or not kcal:
        return None, None
    return dish, kcal


def _infer_storage(name):
    """Storage for obvious items only (fridge / freezer / cupboard).

    Anything else returns None (left unset) — a wrong guess here would
    put food in the wrong place on the Groceries tab.
    """
    if not name:
        return None
    n = name.lower()
    if any(w in n for w in ("frozen", "ice cream", "ice-cream")):
        return "freezer"
    if any(w in n for w in ("milk", "yoghurt", "yogurt", "cheese", "butter",
                            "cream", "chicken", "beef", "pork", "lamb",
                            "fish", "salmon", "egg", "ham", "bacon",
                            "sausage", "meat")):
        return "fridge"
    if any(w in n for w in ("bread", "pasta", "rice", "cereal", "tinned",
                            "canned", "biscuit", "crisp", "flour", "sugar",
                            "coffee", "tea")):
        return "cupboard"
    return None


class Friday:
    def __init__(self, api, docker_client, ssh, dry_run=False,
                 health_urls=None, cert_domains=None, disk_path=None,
                 ollama_url=None, vision_model=None, data_dir=None,
                 queue_enabled=None):
        self.api = api
        self.docker = docker_client
        self.ssh = ssh
        self.dry_run = dry_run
        self.health_urls = health_urls if health_urls is not None else DEFAULT_HEALTH_URLS
        self.cert_domains = cert_domains if cert_domains is not None else CERT_DOMAINS
        self.disk_path = disk_path or os.environ.get(
            "FRIDAY_DISK_PATH",
            "/host" if os.path.isdir("/host") else "/")
        self.ollama_url = ollama_url or OLLAMA_URL
        self.vision_model = vision_model or VISION_MODEL
        self.data_dir = data_dir or DATA_DIR
        self.queue_enabled = QUEUE_ENABLED if queue_enabled is None else queue_enabled
        self._vision_ok = False         # cached llava availability
        self._vision_checked_at = 0.0
        self.issues = []               # open problem lines from last check
        self.restarts = {}             # (kind, name, date) -> count
        self.cert_warned = set()       # (domain, date) already warned
        self.queue_last = (None, 0.0)  # (pending count, time) last reported
        self._round_notes = []         # short notes from the current check
        self._handoff_sent = set()    # (key, date) handoffs already sent
        self._last_rollover_date = None  # day string last rolled, or None
        self._last_auto_expire_date = None  # day string last expired, or None
        self._current_task = "keeping an eye on the server"

    # -- helpers -----------------------------------------------------

    def heartbeat(self, status, task, last_action=None):
        self._current_task = task
        self.api.heartbeat(status, task, last_action)

    def log(self, level, text):
        self.api.event(level, text)

    def think(self, level, headline, reason, action, result, handoff=None):
        """Log one thought triple: WHY, WHAT she did, WHAT happened.

        headline is the short line the feed shows; reason is plain
        English for why she acted; detail joins the action and the
        result. handoff is (to_agent, kind, message) — sent after the
        event, so the other agent sees it on the conversation feed.
        """
        detail = f"{action} {result}".strip()
        self.api.event(level, headline, reason=reason, detail=detail)
        if handoff:
            to_agent, kind, message = handoff
            self.api.message(to_agent, kind, message)

    def handoff(self, to_agent, kind, message):
        """Send one crew message (FRIDAY -> another agent)."""
        self.api.message(to_agent, kind, message)

    def handoff_once(self, key, to_agent, kind, message):
        """Send a handoff at most once per key per day (no spam when a
        problem persists across check rounds)."""
        stamp = (key, _today())
        if stamp in self._handoff_sent:
            return False
        self._handoff_sent.add(stamp)
        self.handoff(to_agent, kind, message)
        return True

    def note(self, text):
        """One short note from the current check round, for the calm
        line's detail ("Checked: ...") when everything is healthy."""
        self._round_notes.append(text)

    def _restart_allowed(self, kind, name):
        """True if this service/container may be restarted once more today."""
        key = (kind, name, _today())
        return self.restarts.get(key, 0) < MAX_RESTARTS_PER_DAY

    def _note_restart(self, kind, name):
        key = (kind, name, _today())
        self.restarts[key] = self.restarts.get(key, 0) + 1
        return self.restarts[key]

    def ssh_logged(self, command, timeout=None):
        """Run one SSH command.

        The command + result go to container stdout (the audit trail —
        `docker logs friday` shows every command she ran). They are NOT
        posted as events any more: a check round posts one human-readable
        thought instead of a wall of one-line SSH logs.
        Returns (rc, stdout, stderr); rc None = SSH unavailable.
        """
        rc, out, err = self.ssh.run(command, timeout=timeout)
        if rc is None:
            return rc, out, err
        result = _short(out) or _short(err) or f"rc={rc}"
        print(f"[{NAME}] SSH {command} → rc={rc} {result}", flush=True)
        return rc, out, err

    def host_command(self, command, timeout=None):
        """Run a host command: via SSH when available, else locally
        (dry-run only — df/free/uptime see the same host from a container).
        Returns (rc, stdout, stderr); rc None = unavailable either way.
        """
        if self.ssh.enabled:
            return self.ssh.run(command, timeout=timeout)
        return run_local(command, timeout=timeout or 30)

    def _maybe_summarise(self, problem):
        """One-line plain-language summary via local ollama, or None.

        Best-effort only: any failure (no docker, no ollama container,
        timeout, bad output) returns None and the caller logs the plain
        facts instead.
        """
        if self.docker is None:
            return None
        try:
            ollama = None
            for c in self.docker.containers.list(all=True):
                tags = c.image.tags or []
                if any("ollama" in (t or "") for t in tags):
                    ollama = c
                    break
            if ollama is None:
                return None
            prompt = ("Summarise this server problem in one plain line for "
                      "a non-technical owner, no jargon, under 20 words: "
                      + problem)
            result = {}

            def _run():
                try:
                    result["r"] = ollama.exec_run(
                        ["ollama", "run", OLLAMA_MODEL, prompt], demux=True)
                except Exception as e:  # noqa: BLE001 — best effort only
                    result["e"] = e

            t = threading.Thread(target=_run, daemon=True)
            t.start()
            t.join(timeout=OLLAMA_TIMEOUT)
            if t.is_alive() or "r" not in result:
                return None
            res = result["r"]
            if res.exit_code != 0 or not res.output:
                return None
            stdout = res.output[0] or b""
            lines = stdout.decode(errors="ignore").strip().splitlines()
            line = lines[0].strip() if lines else ""
            return line or None
        except Exception:  # noqa: BLE001 — never let this break the loop
            return None

    def _report_problem(self, level, headline, reason, action, result,
                        handoff_key=None, handoff=None):
        """Log a problem as a thought triple, with a local-LLM one-liner
        appended to the detail when one is available.

        handoff (to_agent, kind, message) is sent to another agent when
        FRIDAY can't fix it herself; handoff_key dedups it to once per
        key per day so a persistent problem doesn't spam the conversation.
        """
        self.issues.append(headline)
        summary = self._maybe_summarise(headline)
        if summary:
            result = f"{result} Plain version: {summary}"
        self.think(level, headline, reason, action, result)
        if handoff and handoff_key:
            self.handoff_once(handoff_key, *handoff)
        elif handoff:
            self.handoff(*handoff)

    # -- individual checks (each never raises) ---------------------

    def check_host_services(self):
        """Host services via SSH systemctl. Skipped when SSH is down."""
        if not self.ssh.enabled:
            return
        states = []
        for svc in HOST_SERVICES:
            rc, out, _err = self.ssh_logged(f"systemctl is-active {svc}")
            if rc == 0 and out.strip() == "active":
                states.append(svc)
                continue
            state = out.strip() or "unknown"
            if not self._restart_allowed("service", svc):
                used = self.restarts.get(("service", svc, _today()), 0)
                self._report_problem(
                    "alert", f"Service {svc} is {state} — not restarting again",
                    f"I've already restarted {svc} {used} times today and "
                    f"it keeps failing, so restarting it again would just "
                    f"loop — this needs a human.",
                    f"I left {svc} as it is.",
                    f"Still {state} — flagged for JARVIS.",
                    handoff_key=f"svc-cap-{svc}",
                    handoff=("JARVIS", "handoff",
                             f"{svc} is {state} and I've already restarted "
                             f"it {used}x today — needs a human look."))
                continue
            rc2, _o2, _e2 = self.ssh_logged(f"systemctl restart {svc}")
            if rc2 != 0:
                self._report_problem(
                    "alert", f"Service {svc} is {state} — restart failed",
                    f"The {svc} service isn't answering, so I tried "
                    f"restarting it — but the restart itself failed.",
                    f"I ran systemctl restart {svc}.",
                    f"Still {state} (restart rc={rc2}) — flagged for JARVIS.",
                    handoff_key=f"svc-restart-fail-{svc}",
                    handoff=("JARVIS", "handoff",
                             f"{svc} is {state} and its restart failed — "
                             f"needs a human look."))
                continue
            used = self._note_restart("service", svc)
            rc3, out3, _e3 = self.ssh_logged(f"systemctl is-active {svc}")
            if rc3 == 0 and out3.strip() == "active":
                states.append(svc)
                self.think(
                    "warn", f"Service {svc} was {state} — restarted",
                    f"The {svc} service had stopped, and things that "
                    f"depend on it would start failing — so I restarted it "
                    f"rather than leaving it down.",
                    f"I restarted {svc} ({used}/{MAX_RESTARTS_PER_DAY} "
                    f"today).",
                    "It's active and answering again.")
            else:
                snippet = ""
                _rc4, out4, _e4 = self.ssh_logged(
                    f"journalctl -u {svc} --since 1h --no-pager")
                lines = [l for l in (out4 or "").splitlines() if l.strip()]
                if lines:
                    snippet = " Last log: " + _short(" | ".join(lines[-3:]), 300)
                self._report_problem(
                    "alert", f"Service {svc} restarted but still not active",
                    f"I restarted {svc} but it still isn't answering — "
                    f"the logs should say why, so I read them before "
                    f"flagging it.",
                    f"I restarted {svc} and read its recent logs.{snippet}",
                    f"Still {out3.strip() or 'not active'} — flagged for "
                    f"JARVIS.",
                    handoff_key=f"svc-still-down-{svc}",
                    handoff=("JARVIS", "handoff",
                             f"{svc} restarted but still not active — "
                             f"needs a human look."))
        if states:
            self.note(f"host services active: {', '.join(states)}")

    def check_failed_units(self):
        """systemctl list-units --failed via SSH. Skipped when SSH is down."""
        if not self.ssh.enabled:
            return
        rc, out, _err = self.ssh_logged("systemctl list-units --failed")
        if rc != 0:
            self.think(
                "warn", "Failed-units check didn't run",
                "I check for failed services so a quiet failure doesn't "
                "sit unnoticed — but the check itself didn't return.",
                "I ran systemctl list-units --failed.",
                f"It returned rc={rc}, so I couldn't see the list this round.")
            return
        failed = parse_failed_units(out)
        if failed:
            self._report_problem(
                "warn", "Failed systemd units: " + ", ".join(failed),
                "Some services failed on their own — worth knowing about "
                "before they cause trouble elsewhere.",
                "I listed the failed units.",
                "Failed: " + ", ".join(failed) + " — flagged for JARVIS.",
                handoff_key="failed-units-" + "-".join(sorted(failed)),
                handoff=("JARVIS", "handoff",
                         "Failed systemd units: " + ", ".join(failed) + "."))
        else:
            self.note("no failed units")

    def check_containers(self):
        """Watched containers: Docker socket first, SSH fallback."""
        running_names = []
        if self.docker is not None:
            for name in WATCH_CONTAINERS:
                try:
                    container = self.docker.containers.get(name)
                    running = container.attrs.get("State", {}).get("Status") == "running"
                except Exception as e:  # noqa: BLE001 — container missing etc.
                    self._report_problem(
                        "alert", f"Container {name} not found",
                        f"A container I watch isn't there at all — it may "
                        f"have been removed, so I can't restart it.",
                        f"I looked for the {name} container.",
                        f"Not found ({e}) — flagged for JARVIS.",
                        handoff_key=f"container-missing-{name}",
                        handoff=("JARVIS", "handoff",
                                 f"Container {name} not found ({e}) — "
                                 f"needs a human look."))
                    continue
                if running:
                    running_names.append(name)
                    continue
                if not self._restart_allowed("container", name):
                    used = self.restarts.get(("container", name, _today()), 0)
                    self._report_problem(
                        "alert", f"Container {name} is down — not restarting again",
                        f"I've already restarted {name} {used} times today "
                        f"and it keeps going down, so restarting it again "
                        f"would just loop — this needs a human.",
                        f"I left {name} as it is.",
                        "Still down — flagged for JARVIS.",
                        handoff_key=f"container-cap-{name}",
                        handoff=("JARVIS", "handoff",
                                 f"Container {name} is down and I've already "
                                 f"restarted it {used}x today — needs a "
                                 f"human look."))
                    continue
                try:
                    container.restart()
                    used = self._note_restart("container", name)
                    running_names.append(name)
                    self.think(
                        "warn", f"Container {name} was down — restarted",
                        f"The {name} container had stopped, and the "
                        f"dashboard depends on it — so I restarted it "
                        f"rather than leaving it down.",
                        f"I restarted {name} ({used}/{MAX_RESTARTS_PER_DAY} "
                        f"today).",
                        "It's running again.")
                except Exception as e:  # noqa: BLE001 — restart failed
                    self._report_problem(
                        "alert", f"Container {name} is down — restart failed",
                        f"The {name} container had stopped, so I tried "
                        f"restarting it — but the restart itself failed.",
                        f"I restarted {name} via the Docker socket.",
                        f"Still down ({e}) — flagged for JARVIS.",
                        handoff_key=f"container-restart-fail-{name}",
                        handoff=("JARVIS", "handoff",
                                 f"Container {name} is down and its restart "
                                 f"failed — needs a human look."))
            if running_names:
                self.note(f"containers running: {', '.join(running_names)}")
            return
        # No socket — fall back to SSH docker commands (whitelisted).
        if not self.ssh.enabled:
            self.think(
                "warn", "Container checks skipped this round",
                "The Docker socket is unavailable and I have no SSH "
                "either, so I can't see whether the containers are up.",
                "I tried the Docker socket, then SSH as a fallback.",
                "Both unavailable — the containers are unchecked this round.")
            return
        rc, out, _err = self.ssh_logged("docker ps")
        if rc != 0:
            self.think(
                "warn", "Container list didn't come back",
                "I list the containers over SSH when the Docker socket "
                "isn't available — but that command failed too.",
                "I ran docker ps over SSH.",
                f"It returned rc={rc}, so I couldn't see the containers "
                f"this round.")
            return
        running = set()
        for line in (out or "").splitlines()[1:]:
            fields = line.split()
            if fields:
                running.add(fields[-1])
        for name in WATCH_CONTAINERS:
            if name in running:
                running_names.append(name)
                continue
            if not self._restart_allowed("container", name):
                used = self.restarts.get(("container", name, _today()), 0)
                self._report_problem(
                    "alert", f"Container {name} is down — not restarting again",
                    f"I've already restarted {name} {used} times today "
                    f"and it keeps going down — this needs a human.",
                    f"I left {name} as it is.",
                    "Still down — flagged for JARVIS.",
                    handoff_key=f"container-cap-{name}",
                    handoff=("JARVIS", "handoff",
                             f"Container {name} is down and I've already "
                             f"restarted it {used}x today — needs a human "
                             f"look."))
                continue
            rc2, _o2, _e2 = self.ssh_logged(f"docker restart {name}")
            if rc2 == 0:
                used = self._note_restart("container", name)
                running_names.append(name)
                self.think(
                    "warn", f"Container {name} was down — restarted over SSH",
                    f"The {name} container had stopped and the Docker "
                    f"socket wasn't available, so I restarted it over SSH.",
                    f"I ran docker restart {name} over SSH "
                    f"({used}/{MAX_RESTARTS_PER_DAY} today).",
                    "It's running again.")
            else:
                self._report_problem(
                    "alert", f"Container {name} is down — SSH restart failed",
                    f"The {name} container had stopped and the Docker "
                    f"socket wasn't available, so I tried restarting it "
                    f"over SSH — that failed too.",
                    f"I ran docker restart {name} over SSH.",
                    f"Still down (rc={rc2}) — flagged for JARVIS.",
                    handoff_key=f"container-restart-fail-{name}",
                    handoff=("JARVIS", "handoff",
                             f"Container {name} is down and its SSH restart "
                             f"failed — needs a human look."))
        if running_names:
            self.note(f"containers running: {', '.join(running_names)}")

    def check_http(self):
        for label, url, expected, ignore_cert in self.health_urls:
            try:
                r = requests.get(url, timeout=10, allow_redirects=False,
                                 verify=not ignore_cert)
                if r.status_code != expected:
                    self._report_problem(
                        "warn", f"{label} answered HTTP {r.status_code} "
                        f"(expected {expected})",
                        f"The {label} page answered, but with the wrong "
                        f"status — something is off even though the server "
                        f"is reachable.",
                        f"I loaded {url}.",
                        f"HTTP {r.status_code} instead of {expected}.")
                else:
                    self.note(f"{label} {r.status_code}")
            except requests.RequestException as e:
                self._report_problem(
                    "alert", f"{label} is unreachable",
                    f"{label} isn't answering at all — that's a page you "
                    f"actually use, so it matters more than a slow one.",
                    f"I tried to load {url}.",
                    f"Unreachable ({type(e).__name__}: {e}) — flagged for "
                    f"JARVIS.",
                    handoff_key=f"http-down-{label}",
                    handoff=("JARVIS", "handoff",
                             f"{label} is unreachable at {url} — needs a "
                             f"human look."))

    def check_host_resources(self):
        """Disk / memory / load via SSH (or locally in dry-run).

        Healthy numbers are round notes for the calm line, not events —
        only problems get a thought of their own.
        """
        rc, out, err = self.host_command("df -h")
        if rc == 0:
            try:
                pct = parse_df(out)
                self.note(f"disk {pct}% used")
                if pct > DISK_WARN_PCT:
                    self._report_problem(
                        "warn", f"Root disk is {pct}% full",
                        "The disk is filling up — if it fills completely, "
                        "the dashboard and Jellyfin will stop working.",
                        "I checked disk usage.",
                        f"{pct}% used (over the {DISK_WARN_PCT}% line) — "
                        f"flagged for JARVIS.",
                        handoff_key="disk-full",
                        handoff=("JARVIS", "handoff",
                                 f"Root disk is {pct}% full — needs a "
                                 f"clean-up."))
            except (ValueError, IndexError) as e:
                self.think("warn", "Disk reading didn't parse",
                           "I checked the disk but the numbers came back in "
                           "a shape I couldn't read.",
                           "I ran df -h.",
                           f"Parse failed ({e}).")
        elif rc is None:
            self.think("warn", "Disk check unavailable",
                       "I couldn't run the disk check at all, so I don't "
                       "know how full the disk is.",
                       "I tried df -h.",
                       f"Unavailable ({_short(err)}).")
        else:
            self.think("warn", f"Disk check failed (rc={rc})",
                       "The disk check itself failed, so I don't know how "
                       "full the disk is.",
                       "I ran df -h.",
                       f"It returned rc={rc}.")
        rc, out, err = self.host_command("free -m")
        if rc == 0:
            try:
                pct = parse_free(out)
                self.note(f"memory {pct:.0f}% used")
                if pct > MEM_WARN_PCT:
                    self._report_problem(
                        "warn", f"Memory is {pct:.0f}% used",
                        "Memory is nearly full — the server will start "
                        "slowing down or killing things if it runs out.",
                        "I checked memory usage.",
                        f"{pct:.0f}% used (over the {MEM_WARN_PCT}% line) — "
                        f"flagged for JARVIS.",
                        handoff_key="memory-full",
                        handoff=("JARVIS", "handoff",
                                 f"Memory is {pct:.0f}% used — needs a "
                                 f"human look."))
            except (ValueError, IndexError) as e:
                self.think("warn", "Memory reading didn't parse",
                           "I checked memory but the numbers came back in "
                           "a shape I couldn't read.",
                           "I ran free -m.",
                           f"Parse failed ({e}).")
        elif rc is None:
            self.think("warn", "Memory check unavailable",
                       "I couldn't run the memory check at all.",
                       "I tried free -m.",
                       f"Unavailable ({_short(err)}).")
        else:
            self.think("warn", f"Memory check failed (rc={rc})",
                       "The memory check itself failed.",
                       "I ran free -m.",
                       f"It returned rc={rc}.")
        rc, out, err = self.host_command("uptime")
        if rc == 0:
            try:
                load = parse_uptime(out)
                self.note(f"load {load}")
                if load > LOAD_WARN:
                    self._report_problem(
                        "warn", f"1-min load average is {load}",
                        "The server is busier than usual — if the load "
                        "stays high, things will feel slow.",
                        "I checked the load average.",
                        f"1-min load {load} (over {LOAD_WARN} on 4 vCPUs) — "
                        f"flagged for JARVIS.",
                        handoff_key="load-high",
                        handoff=("JARVIS", "handoff",
                                 f"1-min load average is {load} — needs a "
                                 f"human look."))
            except (ValueError, IndexError) as e:
                self.think("warn", "Load reading didn't parse",
                           "I checked the load but the numbers came back in "
                           "a shape I couldn't read.",
                           "I ran uptime.",
                           f"Parse failed ({e}).")
        elif rc is None:
            self.think("warn", "Load check unavailable",
                       "I couldn't run the load check at all.",
                       "I tried uptime.",
                       f"Unavailable ({_short(err)}).")
        else:
            self.think("warn", f"Load check failed (rc={rc})",
                       "The load check itself failed.",
                       "I ran uptime.",
                       f"It returned rc={rc}.")

    def check_certs(self):
        for domain in self.cert_domains:
            days = None
            error = None
            if self.ssh.enabled:
                rc, out, err = self.ssh_logged(
                    f"openssl s_client -connect {domain}:443 "
                    f"-servername {domain}")
                if rc == 0:
                    try:
                        days = cert_days_left_openssl_output(out)
                    except ValueError as e:
                        error = str(e)
                else:
                    error = _short(err) or f"rc={rc}"
            else:
                try:
                    days = cert_days_left_python(domain)
                except Exception as e:  # noqa: BLE001 — handshake/DNS failed
                    error = f"{type(e).__name__}: {e}"
            if days is None:
                self._report_problem(
                    "warn", f"Could not check the TLS cert for {domain}",
                    "I couldn't read the certificate, so I can't tell "
                    "when it expires — and an expired certificate locks "
                    "everyone out of the site.",
                    "I tried to read the certificate.",
                    f"Check failed ({error}) — flagged for JARVIS.",
                    handoff_key=f"cert-check-fail-{domain}",
                    handoff=("JARVIS", "handoff",
                             f"Could not check the TLS cert for {domain} "
                             f"({error})."))
                continue
            if days < CERT_WARN_DAYS:
                key = (domain, _today())
                if key in self.cert_warned:
                    continue
                self.cert_warned.add(key)
                self._report_problem(
                    "warn", f"TLS cert for {domain} expires in {days} day(s)",
                    "The certificate runs out soon — if it expires, the "
                    "site will show a security warning and nobody will be "
                    "able to open it.",
                    "I checked the certificate expiry.",
                    f"Expires in {days} day(s) — flagged for JARVIS to renew.",
                    handoff_key=f"cert-expiry-{domain}",
                    handoff=("JARVIS", "handoff",
                             f"TLS cert for {domain} expires in {days} "
                             f"day(s) — flagging for renewal."))
            else:
                self.note(f"{domain} cert {days}d")

    def check_queue(self):
        """Queue watch (5-min check).

        When FRIDAY itself processes the queue, this only notes the
        count — the processor logs its own events per item. When
        processing is disabled, it holds items for JARVIS as before.
        """
        pending = self.api.queue_pending()
        if pending is None:
            return  # API unreachable — already logged by the API client
        if pending == 0:
            self.queue_last = (0, time.time())
            self.note("queue empty")
            return
        self.note(f"queue: {pending} pending")
        if self.queue_enabled:
            return  # the queue processor (below) handles these
        agents = self.api.agents()
        worker_online = any(
            a.get("name") in ("DUM-E", "U")
            and a.get("status") in ("online", "working")
            for a in agents)
        if worker_online:
            return  # a queue worker exists — FRIDAY stays out of the way
        last_count, last_time = self.queue_last
        if pending == last_count and time.time() - last_time < 3600:
            return  # already reported this count within the hour
        self.queue_last = (pending, time.time())
        self.think(
            "info", f"{pending} item(s) waiting in the upload queue",
            "There are uploads waiting and no queue worker is online, "
            "so nobody is going to pick them up unless someone is told.",
            "I checked the queue and who's online.",
            "Holding them for DUM-E — flagged on the conversation feed.",
            handoff=("DUM-E", "handoff",
                     f"{pending} item(s) waiting in the upload queue — "
                     f"no queue worker online."))

    # -- queue processing (phase 2) ----------------------------------

    def vision_available(self):
        """True when Ollama answers and the vision model is present.

        Cached for an hour; any failure means vision is unavailable
        (the caller resolves needs_review instead of guessing).
        """
        now = time.time()
        if self._vision_checked_at and now - self._vision_checked_at < 3600:
            return self._vision_ok
        self._vision_checked_at = now
        self._vision_ok = False
        try:
            r = requests.get(self.ollama_url + "/api/tags", timeout=10)
            if r.status_code == 200:
                models = r.json().get("models", [])
                self._vision_ok = any(
                    str(m.get("name", "")).startswith(self.vision_model)
                    for m in models)
        except requests.RequestException:
            self._vision_ok = False
        return self._vision_ok

    def _prepare_images(self, paths):
        """Downscale photos and base64 them for the vision model.

        CPU inference on llava is slow; a 1024px JPEG is plenty to read
        a label or recognise a dish. Returns (b64_list, truncated) —
        truncated is True when more photos exist than were sent.
        """
        import base64
        from io import BytesIO
        images = []
        for path in paths[:VISION_MAX_IMAGES]:
            try:
                with open(path, "rb") as f:
                    raw = f.read()
            except OSError:
                continue
            try:
                from PIL import Image
                img = Image.open(BytesIO(raw)).convert("RGB")
                img.thumbnail((VISION_MAX_DIM, VISION_MAX_DIM))
                buf = BytesIO()
                img.save(buf, format="JPEG", quality=80)
                images.append(base64.b64encode(buf.getvalue()).decode())
            except Exception:  # noqa: BLE001 — fall back to the raw bytes
                images.append(base64.b64encode(raw).decode())
        return images, len(paths) > VISION_MAX_IMAGES

    def analyse_with_vision(self, paths, kind, description):
        """Send photos + description to llava. Returns the parsed dict,
        or None when Ollama is unreachable, the model errors, or the
        reply is not usable JSON."""
        images, truncated = self._prepare_images(paths)
        if not images:
            return None
        prompt = VISION_PROMPT.format(kind=kind or "auto",
                                      description=description or "(none)")
        try:
            r = requests.post(self.ollama_url + "/api/generate",
                              json={"model": self.vision_model,
                                    "prompt": prompt,
                                    "images": images, "stream": False,
                                    "options": {"temperature": 0.1,
                                                "num_predict": 1500}},
                              timeout=VISION_TIMEOUT)
        except requests.RequestException as e:
            print(f"[{NAME}] Ollama generate failed: {e}", file=sys.stderr)
            return None
        if r.status_code != 200:
            print(f"[{NAME}] Ollama generate HTTP {r.status_code}",
                  file=sys.stderr)
            return None
        text = (r.json() or {}).get("response", "")
        data = extract_vision_json(text)
        if data is None:
            print(f"[{NAME}] vision reply was not JSON: {text[:300]!r}",
                  file=sys.stderr)
            return None
        if truncated:
            data["_images_truncated"] = True
        return data

    def analyse_item(self, item):
        """Analyse one claimed queue item.

        Returns (status, summary, wrote) where status is done /
        needs_review / failed and wrote is the list of things written.
        Never raises.
        """
        item_id = item["id"]
        kind = (item.get("kind") or "auto").lower()
        description = item.get("description") or ""
        files = item.get("files") or []
        paths = []
        for rel in files:
            p = os.path.join(self.data_dir, str(rel))
            if os.path.isfile(p):
                paths.append(p)
        if not paths:
            return ("needs_review",
                    f"Upload #{item_id}: no readable photos found "
                    f"({len(files)} file(s) listed, none readable under "
                    f"{self.data_dir}) — needs a human look",
                    [])
        if not self.vision_available():
            return ("needs_review",
                    f"Upload #{item_id}: vision model unavailable "
                    f"({self.vision_model} not on Ollama, or Ollama "
                    f"unreachable) — needs a human look",
                    [])
        result = self.analyse_with_vision(paths, kind, description)
        if result is None:
            return ("needs_review",
                    f"Upload #{item_id}: the vision model returned "
                    f"nothing usable — needs a human look",
                    [])
        return self.record_analysis(item, result)

    def record_analysis(self, item, result):
        """Turn a vision result into DB rows (API only) + a resolution.

        The confidence rule is hard: below CONFIDENCE_MIN, or whenever
        the type/kind clash at low confidence, the item goes to
        needs_review with what WAS found — never a guessed row.
        """
        item_id = item["id"]
        kind = (item.get("kind") or "auto").lower()
        conf_raw = _clean_number(result.get("confidence"))
        conf = int(conf_raw) if conf_raw is not None else 0
        rtype = str(result.get("type") or "other").lower()
        if rtype not in ("food", "groceries", "receipt", "other"):
            rtype = "other"
        model_summary = _clean_str(result.get("summary"), limit=300)
        # Uploader kind vs model type: a confident model wins; a clash
        # at low confidence means a human should look.
        if kind in ("food", "groceries", "receipt") and kind != rtype \
                and conf < 90:
            return ("needs_review",
                    f"Upload #{item_id}: you said {kind} but the photos "
                    f"look like {rtype} (confidence {conf}%) — needs a "
                    f"human look",
                    [])
        if conf < CONFIDENCE_MIN:
            found = model_summary or "nothing recognisable"
            return ("needs_review",
                    f"Upload #{item_id}: could only make out {found} "
                    f"(confidence {conf}%) — needs a human look",
                    [])
        if rtype == "groceries":
            return self._record_groceries(item, result)
        if rtype == "receipt":
            return self._record_receipt(item, result)
        if rtype == "food":
            return self._record_food(item, result)
        return ("needs_review",
                f"Upload #{item_id}: "
                f"{model_summary or 'nothing identifiable'} — needs a "
                f"human look",
                [])

    def _resolve_shop_id(self, merchant):
        """shop_id for a merchant via the API (shop_aliases table),
        or None when there is no match / the API is unreachable.
        Never invents a shop — the caller posts without shop_id."""
        if not merchant:
            return None
        try:
            res = self.api.resolve_shop(merchant)
        except Exception:  # noqa: BLE001 — API client never raises,
            # but a stub in tests might; never let it kill the loop
            return None
        if not isinstance(res, dict):
            return None
        return res.get("shop_id")

    def _config_suggestion(self, dish):
        """A saved-config suggestion for a dish, or None.

        Exact name match first, then a single contains match (audit
        §12b: smart defaults). Suggest-only: the caller includes the
        text in its result; nothing is ever auto-logged from a config
        here. Several contains matches -> no suggestion (FRIDAY
        doesn't pick between them)."""
        try:
            configs = self.api.configs()
        except Exception:  # noqa: BLE001 — never let a lookup kill the log
            return None
        exact, others = match_config(configs, dish)
        pick = exact or (others[0] if len(others) == 1 else None)
        if pick is None:
            return None
        return "Saved config: " + format_config_suggestion(pick)

    def _already_logged_flag(self, dish, entry_date):
        """'Already logged today at 19:30 — log again?' for a dish, or
        None. The B11 guard for photo logs: the caller routes a
        duplicate to needs_review instead of silently double-logging.
        (Wording matches dashboard/copy.FLAG_ALREADY_LOGGED; FRIDAY
        can't import the dashboard's copy module.)"""
        try:
            entries = self.api.entries_on(entry_date)
        except Exception:  # noqa: BLE001 — never let a lookup kill the log
            return None
        dup = duplicate_entry_today(entries, dish)
        if not dup:
            return None
        return ("Already logged today at "
                f"{dup.get('time_eaten') or '?'} — log again?")

    def _recipe_match(self, dish):
        """The saved recipe with this exact dish name, or None."""
        try:
            recipes = self.api.recipes()
        except Exception:  # noqa: BLE001 — never let a lookup kill the log
            return None
        want = _norm_name(dish)
        for r in recipes or []:
            if isinstance(r, dict) and _norm_name(r.get("name")) == want:
                return r
        return None

    def _deduction_suggestion(self, recipe_id, servings=1):
        """Suggest-don't-apply (audit B5/B27): for each ingredient
        line, the amount the recipe uses and the FIFO batch
        pre-selected (earliest-expiring batch with stock, from the
        API's computed stock). Returns a list of plain-English lines,
        or [] when the recipe has no ingredients. Nothing is ever
        deducted here — the caller only includes the lines in its
        result for a human to confirm."""
        try:
            recipe = self.api.recipe(recipe_id)
        except Exception:  # noqa: BLE001 — never let a lookup kill the log
            return []
        if not isinstance(recipe, dict):
            return []
        makes = recipe.get("servings") or 1
        scale = (servings or 1) / makes if makes else 1
        lines = []
        for line in recipe.get("ingredients") or []:
            if not isinstance(line, dict):
                continue
            qty = round((line.get("qty") or 0) * scale, 2)
            unit = line.get("unit") or ""
            pname = line.get("product_name") or "ingredient"
            batch = None
            if line.get("product_id"):
                try:
                    prod = self.api.product(line["product_id"])
                except Exception:  # noqa: BLE001
                    prod = None
                if isinstance(prod, dict):
                    batch = fifo_batch(prod.get("batches"))
            if batch:
                desc = (f"{batch.get('product_name') or pname} (batch "
                        f"{batch.get('id')}, {batch.get('qty_remaining')} "
                        f"{batch.get('unit')} left")
                if batch.get("expiry_date"):
                    desc += f", expires {batch['expiry_date']}"
                desc += ")"
                lines.append(f"You used {qty} {unit} {pname} — deduct "
                             f"from {desc}?")
            else:
                lines.append(f"You used {qty} {unit} {pname} — no batch "
                             f"in stock to deduct from.")
        return lines

    def _resolve_grocery_item(self, it):
        """One vision item line -> (extra, status, note).

        extra is the payload additions for the batch (product_id when
        the line matched an existing product). status is 'ok',
        'ambiguous' or 'unknown_barcode'. note is plain English for
        the summary, or None.

        Barcode first (audit B7): looked up through the API only —
        never OFF directly, never guessed. Unknown -> the API saved
        the food with NULL macros and the line is flagged for review,
        never stored as 0 (audit B2/B12). OFF unreachable -> the line
        still logs by name; the lookup is retried next scan, not
        faked. Then exact name, then a single contains match. Two
        products matching one line -> ambiguous, never auto-picked.
        Two products with the same normalised name are true
        duplicates: they are merged via the API into the earliest id
        instead of creating a third (audit B7/B23).
        """
        name = _clean_str(it.get("name"))
        barcode = _clean_str(it.get("barcode"), limit=40)
        if barcode:
            try:
                res = self.api.lookup_barcode(barcode, name)
            except Exception:  # noqa: BLE001
                res = None
            if isinstance(res, dict):
                source = res.get("source")
                if source == "unknown":
                    return {}, "unknown_barcode", (
                        f"barcode {barcode} is unknown — saved with no "
                        f"nutrition, needs a human look (never 0 kcal)")
                if source == "product" and isinstance(
                        res.get("product"), dict):
                    return {"product_id": res["product"].get("id")}, \
                        "ok", None
                if source in ("food", "open_food_facts") and isinstance(
                        res.get("food"), dict):
                    # A food, not a product: use its name so the batch
                    # lands on the matching product (or a new one).
                    if res["food"].get("name"):
                        name = res["food"]["name"]
                elif source == "unavailable":
                    note = (f"barcode {barcode} could not be looked up "
                            f"(food data unreachable) — logged by name")
                    return self._resolve_by_name(name, note)
        return self._resolve_by_name(name)

    def _resolve_by_name(self, name, prefix_note=None):
        """Name matching for a grocery line (audit B7): exact first,
        then a single contains match. Returns (extra, status, note)
        like _resolve_grocery_item."""
        try:
            found = self.api.search_products(name) if name else []
        except Exception:  # noqa: BLE001
            found = []
        found = [p for p in found if isinstance(p, dict)]
        exact = [p for p in found
                 if _norm_name(p.get("name")) == _norm_name(name)]
        if len(exact) >= 2:
            # True duplicates: same normalised name twice. Merge them
            # into the earliest id instead of creating a third.
            keep = min(exact, key=lambda p: p.get("id") or 0)
            merged = []
            for dup in exact:
                if dup is keep:
                    continue
                try:
                    if self.api.merge_products(keep.get("id"),
                                               dup.get("id")):
                        merged.append(dup.get("name"))
                except Exception:  # noqa: BLE001 — a failed merge
                    # never blocks the log; the line still resolves
                    # to the surviving product below
                    pass
            note = (f"merged duplicate product(s) "
                    f"{', '.join(merged)} into '{keep.get('name')}'"
                    if merged else None)
            if prefix_note and note:
                note = prefix_note + "; " + note
            elif prefix_note:
                note = prefix_note
            return {"product_id": keep.get("id")}, "ok", note
        if len(exact) == 1:
            extra = {"product_id": exact[0].get("id")}
            return extra, "ok", prefix_note
        if len(found) == 1:
            return {"product_id": found[0].get("id")}, "ok", prefix_note
        if len(found) >= 2:
            names = ", ".join(f"'{p.get('name')}'" for p in found[:4])
            return {}, "ambiguous", (
                f"'{name}' matches {len(found)} products ({names}) — "
                f"needs a human look, never auto-picked")
        return {}, "ok", prefix_note

    def _grocery_payload(self, it, store, purchase_id, item_id, extra=None):
        """One vision item line -> a POST /api/groceries payload.

        `extra` carries the product match from _resolve_grocery_item
        (product_id when the line matched an existing product). The
        legacy shape (name, quantity, store, price) still works —
        the API resolves it search-then-create — but a matched
        product_id is exact, so it wins."""
        notes = f"From upload #{item_id} (FRIDAY vision)"
        extra_note = _clean_str(it.get("notes"), limit=200)
        if extra_note:
            notes += f" — {extra_note}"
        payload = {
            "name": _clean_str(it.get("name")),
            "quantity": _clean_number(it.get("quantity")),
            "unit": _clean_str(it.get("unit"), limit=20),
            "store": store,
            "price": _clean_price(it.get("price")),
            "expiry_date": _clean_expiry(it.get("expiry_date")),
            "storage": _infer_storage(_clean_str(it.get("name"))),
            "purchase_id": purchase_id,
            "notes": notes,
        }
        if extra and extra.get("product_id"):
            payload["product_id"] = extra["product_id"]
        return payload

    def _record_groceries(self, item, result):
        item_id = item["id"]
        store = _clean_str(result.get("store"))
        total = _clean_price(result.get("total_price"))
        raw_items = result.get("items") or []
        named = [it for it in raw_items
                 if isinstance(it, dict) and _clean_str(it.get("name"))]
        if not named:
            return ("needs_review",
                    f"Upload #{item_id}: looks like groceries but no "
                    f"item names are readable — needs a human look", [])
        purchase_id = None
        spend_unlogged = None
        shop_id = self._resolve_shop_id(store)
        if store and total:
            # No spending without an account: if the receipt does not
            # say which account paid, skip the transaction (the
            # grocery items below are still real and get logged) and
            # flag the upload for review so the spend is not lost.
            account_id = _resolve_account_id(result, self.api.accounts())
            if account_id is None:
                spend_unlogged = total
            else:
                tx = {"merchant": store, "amount": total,
                      "category": "Groceries", "date": _today(),
                      "account_id": account_id,
                      "note": f"Shopping — upload #{item_id}",
                      **_payment_fields(result)}
                if shop_id is not None:
                    tx["shop_id"] = shop_id
                tx = self.api.add_transaction(tx)
                if tx:
                    purchase_id = tx.get("id")
        written, skipped = [], 0
        notes = []
        flagged = []
        for it in named:
            extra, status, note = self._resolve_grocery_item(it)
            if note:
                notes.append(note)
            if status == "ambiguous":
                # Never auto-pick between two products (audit B7):
                # the line stays unlogged and the upload goes to
                # review with the candidates shown.
                flagged.append(note)
                skipped += 1
                continue
            if status == "unknown_barcode":
                # The batch is still real (stock doesn't depend on
                # nutrition — audit B2), so it is logged; the upload
                # goes to review because the nutrition is unknown
                # (NULL, never 0).
                flagged.append(note)
            row = self.api.add_grocery(
                self._grocery_payload(it, store, purchase_id, item_id,
                                      extra))
            if row:
                written.append(row.get("name"))
            else:
                skipped += 1
        if not written:
            msg = (f"Upload #{item_id}: identified {len(named)} grocery "
                   f"item(s) but none could be saved")
            if flagged:
                # Every line was ambiguous / unknown — say why, with
                # the candidates, instead of the generic line.
                msg += " — needs a human look: " + "; ".join(flagged)
            else:
                msg += " — needs a human look"
            return ("needs_review", msg, [])
        parts = [f"Logged {len(written)} grocery item(s)"]
        if store:
            parts.append(f"from {store}")
        if purchase_id and total:
            parts.append(f"as a £{total:.2f} shopping trip")
        if skipped:
            parts.append(f"({skipped} item(s) could not be saved)")
        if notes:
            parts.append("Notes: " + "; ".join(notes))
        if flagged or spend_unlogged:
            # Something needs a human look (an ambiguous line, an
            # unknown barcode, or unlogged spend) — the items that
            # were logged stay logged; the upload is review, not done.
            why_parts = list(flagged)
            if spend_unlogged:
                why_parts.append(
                    f"the £{spend_unlogged:.2f} spend was NOT logged: "
                    f"the account that paid isn't readable")
            return ("needs_review",
                    f"Upload #{item_id}: " + " ".join(parts) +
                    " — needs a human look: " + "; ".join(why_parts),
                    written)
        return ("done", f"Upload #{item_id}: " + " ".join(parts) + ".",
                written)

    def _record_receipt(self, item, result):
        item_id = item["id"]
        store = _clean_str(result.get("store"))
        total = _clean_price(result.get("total_price"))
        if not store or not total:
            missing = "the shop name" if not store else "the total"
            return ("needs_review",
                    f"Upload #{item_id}: receipt found but {missing} "
                    f"isn't readable — needs a human look", [])
        raw_items = result.get("items") or []
        named = [it for it in raw_items
                 if isinstance(it, dict) and _clean_str(it.get("name"))]
        kind = (item.get("kind") or "auto").lower()
        category = "Takeaway" if kind == "food" else \
            "Groceries" if named else "Other"
        # No spending without an account: if the receipt does not say
        # which account paid, hold for review instead of posting a
        # spend that moves no pot.
        account_id = _resolve_account_id(result, self.api.accounts())
        if account_id is None:
            return ("needs_review",
                    f"Upload #{item_id}: receipt from {store} "
                    f"£{total:.2f} but the account that paid isn't "
                    f"readable — needs a human look", [])
        tx = {"merchant": store, "amount": total, "category": category,
              "date": _clean_past_date(result.get("receipt_date")) or _today(),
              "account_id": account_id,
              "note": f"Receipt — upload #{item_id}",
              **_payment_fields(result)}
        shop_id = self._resolve_shop_id(store)
        if shop_id is not None:
            tx["shop_id"] = shop_id
        tx = self.api.add_transaction(tx)
        if not tx:
            return ("failed",
                    f"Upload #{item_id}: receipt read ({store} "
                    f"£{total:.2f}) but the transaction could not be "
                    f"saved", [])
        purchase_id = tx.get("id")
        written_g = []
        notes = []
        flagged = []
        for it in named:
            extra, status, note = self._resolve_grocery_item(it)
            if note:
                notes.append(note)
            if status == "ambiguous":
                # Never auto-pick between two products (audit B7).
                flagged.append(note)
                continue
            if status == "unknown_barcode":
                flagged.append(note)
            row = self.api.add_grocery(
                self._grocery_payload(it, store, purchase_id, item_id,
                                      extra))
            if row:
                written_g.append(row.get("name"))
        written_c = []
        cal = result.get("calories_visible") or {}
        if isinstance(cal, dict) and _clean_kcal(cal.get("kcal")) \
                and _clean_str(cal.get("item")):
            row = self.api.add_calories({
                "entry_date": _clean_past_date(result.get("receipt_date"))
                or _today(),
                "item": _clean_str(cal.get("item")),
                "kcal": _clean_kcal(cal.get("kcal")),
                "data_confidence": "Visible on receipt",
                "nutrition_basis": "Calories printed on the receipt "
                                   f"(upload #{item_id})",
                "entry_source": f"Upload #{item_id} (FRIDAY vision)",
                "purchase_id": purchase_id})
            if row:
                written_c.append(row.get("item"))
        summary = f"Logged receipt: {store} £{total:.2f}"
        if written_g:
            summary += f" + {len(written_g)} grocery item(s)"
        if written_c:
            summary += f" + {len(written_c)} food item(s)"
        if notes:
            summary += ". Notes: " + "; ".join(notes)
        if flagged:
            # An ambiguous line or an unknown barcode: the receipt
            # itself is logged, but a human needs to look at the line.
            return ("needs_review",
                    f"Upload #{item_id}: {summary} — needs a human "
                    f"look: " + "; ".join(flagged),
                    written_g + written_c)
        return ("done", f"Upload #{item_id}: {summary}.",
                written_g + written_c)

    def _record_food(self, item, result):
        item_id = item["id"]
        description = item.get("description") or ""
        dish = _clean_str(result.get("dish"))
        if not dish:
            items = result.get("items") or []
            if items and isinstance(items[0], dict):
                dish = _clean_str(items[0].get("name"))
        desc_dish, desc_kcal = parse_description_food(description)
        kcal = None
        kcal_source = None
        cal = result.get("calories_visible") or {}
        if isinstance(cal, dict) and _clean_kcal(cal.get("kcal")):
            kcal = _clean_kcal(cal.get("kcal"))
            kcal_source = "printed on packaging/menu in the photo"
        if desc_kcal:
            # user-stated calories win over a model read
            kcal = desc_kcal
            kcal_source = "from your description"
        if not dish:
            dish = desc_dish
        if not dish:
            return ("needs_review",
                    f"Upload #{item_id}: looks like food but the dish "
                    f"isn't identifiable — needs a human look", [])
        if not kcal:
            # NULL kcal is flagged, never stored as 0 (audit B2/B12):
            # the meal is real but its calories are unknown, so a
            # human fills them in instead of the day silently
            # counting it as nothing.
            return ("needs_review",
                    f"Upload #{item_id}: identified as {dish} "
                    f"(confidence {result.get('confidence')}%) but no "
                    f"calorie figure is visible — needs JARVIS to add "
                    f"calories", [])
        # B11: already logged today? Flag it — never silently double-log.
        dup_flag = self._already_logged_flag(dish, _today())
        if dup_flag:
            return ("needs_review",
                    f"Upload #{item_id}: identified as {dish} ({kcal} "
                    f"kcal) but {dup_flag}", [])
        # Saved config? Suggest it, never auto-apply (audit §12b).
        config_note = self._config_suggestion(dish)
        # Saved recipe? Link it, and suggest the stock deduction
        # (ingredients + FIFO batch pre-selected) — never apply it
        # (manual-only stock, audit B5/B27).
        recipe = self._recipe_match(dish)
        deduction_lines = (self._deduction_suggestion(recipe["id"])
                           if recipe else [])
        store = _clean_str(result.get("store"))
        total = _clean_price(result.get("total_price"))
        purchase_id = None
        spend_unlogged = None
        if store and total:
            # No spending without an account: if the receipt does not
            # say which account paid, skip the transaction (the food
            # below is still real and gets logged) and flag the upload
            # for review so the spend is not lost.
            account_id = _resolve_account_id(result, self.api.accounts())
            if account_id is None:
                spend_unlogged = total
            else:
                tx = {"merchant": store, "amount": total,
                      "category": "Takeaway", "date": _today(),
                      "account_id": account_id,
                      "note": f"Food — upload #{item_id}",
                      **_payment_fields(result)}
                shop_id = self._resolve_shop_id(store)
                if shop_id is not None:
                    tx["shop_id"] = shop_id
                tx = self.api.add_transaction(tx)
                if tx:
                    purchase_id = tx.get("id")
        entry = {
            "entry_date": _today(),
            "item": dish,
            "kcal": kcal,
            "data_confidence": "User-provided"
            if kcal_source == "from your description"
            else "Visible on packaging/menu",
            "nutrition_basis": f"Calories {kcal_source}; dish identified "
                               f"by FRIDAY vision from upload #{item_id}",
            "entry_source": f"Upload #{item_id} (FRIDAY vision)",
            "notes": ((description + " — ") if description else "")
                     + (_clean_str(result.get("summary"), limit=200) or ""),
            "purchase_id": purchase_id,
        }
        if recipe:
            entry["recipe_id"] = recipe["id"]
        if store:
            entry["outlet"] = store
        if total:
            entry["price_listed"] = total
        row = self.api.add_calories(entry)
        if not row:
            return ("failed",
                    f"Upload #{item_id}: identified {dish} ({kcal} kcal) "
                    f"but the calorie entry could not be saved", [])
        summary = f"Logged {dish}, {kcal} kcal (calories {kcal_source})"
        if purchase_id and total:
            summary += f", bought at {store} for £{total:.2f}"
        if config_note:
            summary += f". {config_note}"
        if deduction_lines:
            summary += (". Stock suggestion (not applied): "
                        + "; ".join(deduction_lines))
        if spend_unlogged:
            # The food is logged but the money is not — surface it as
            # needs_review so a human records the spend.
            return ("needs_review",
                    f"Upload #{item_id}: {summary} — but the "
                    f"£{spend_unlogged:.2f} spend was NOT logged: the "
                    f"account that paid isn't readable — needs a human "
                    f"look", [dish])
        return ("done", f"Upload #{item_id}: {summary}.", [dish])

    def process_one_queue_item(self):
        """Claim one pending item and analyse it.

        Returns True when an item was processed, False when the queue
        was empty, the claim lost a race, or the API was unreachable.
        Never raises.
        """
        if not self.queue_enabled:
            return False
        try:
            items = self.api.queue_list(status="pending")
        except Exception as e:  # noqa: BLE001 — API client never raises,
            # but a stub in tests might; never let it kill the loop
            print(f"[{NAME}] queue list failed: {e}", file=sys.stderr)
            return False
        if not items:
            return False
        item = items[0]
        item_id = item["id"]
        try:
            # NOTE on claimed_at: the claim endpoint (dashboard
            # routes/api.py: api_queue_claim) reads only `agent` from
            # the body and does not accept or store a claimed_at, so
            # there is nothing FRIDAY can pass here to stamp it — the
            # dashboard side must set claimed_at = now in the claim
            # UPDATE itself once migration 010 adds the column. The
            # sweeper (sweep_stuck_queue) reads claimed_at back via
            # GET /api/queue, so it works as soon as that lands.
            claimed = self.api.queue_claim(item_id, NAME)
        except Exception as e:  # noqa: BLE001
            print(f"[{NAME}] queue claim failed: {e}", file=sys.stderr)
            return False
        if not claimed:
            return False  # already claimed by someone else / API error
        self.heartbeat("working", f"Analysing upload #{item_id}…")
        try:
            status, summary, _wrote = self.analyse_item(claimed)
        except Exception as e:  # noqa: BLE001 — a bad item must never
            # kill the loop; resolve it as failed so it doesn't retry forever
            status = "failed"
            summary = (f"Upload #{item_id}: FRIDAY hit an error while "
                       f"analysing it ({e})")
        resolved = self.api.queue_resolve(item_id, status, summary)
        if not resolved:
            self.think(
                "alert", f"Upload #{item_id}: analysed but stuck",
                f"I analysed the upload but the dashboard wouldn't "
                f"accept the result, so the item is stuck in 'processing' "
                f"and would wait forever.",
                "I analysed the photos and tried to mark the item as "
                f"{status}.",
                "The resolve call failed — flagged for JARVIS.",
                handoff=("JARVIS", "handoff",
                         f"Upload #{item_id} analysed as {status} but the "
                         f"resolve call failed — item stuck in processing."))
            return True
        level = "info" if status == "done" else \
            "warn" if status == "needs_review" else "alert"
        if status == "done":
            self.think(
                level, f"Upload #{item_id} analysed",
                "A new upload came in, and it's my job to work out what "
                "it is before it reaches the log.",
                f"I looked at the photos with {self.vision_model}.",
                summary)
        elif status == "needs_review":
            self.think(
                level, f"Upload #{item_id} needs a human look",
                "I looked at the photos but I'm not confident enough to "
                "log them as fact — guessing would put wrong food or "
                "money in the log.",
                f"I looked at the photos with {self.vision_model}.",
                f"{summary} — flagged for JARVIS instead of guessing.",
                handoff=("JARVIS", "handoff",
                         f"Upload #{item_id} needs a human look: "
                         f"{summary}"))
        else:
            self.think(
                level, f"Upload #{item_id} failed to analyse",
                "Something went wrong while I was analysing the upload, "
                "so I marked it failed rather than leaving it stuck.",
                "I tried to analyse the photos.",
                f"{summary} — flagged for JARVIS.",
                handoff=("JARVIS", "handoff",
                         f"Upload #{item_id} failed to analyse: {summary}"))
        return True

    # -- full check --------------------------------------------------

    # -- stuck upload-queue sweeper ------------------------------

    def sweep_stuck_queue(self, now=None):
        """Re-queue upload items stuck in `processing` for too long.

        Runs on the 5-min check cycle (no new threads). If FRIDAY is
        killed between claim and resolve (container restart, OOM, a
        crash after the 300 s vision timeout), the item would sit in
        `processing` forever — nothing else ever looks at it. This
        finds such rows (claimed_at older than STUCK_QUEUE_MINUTES,
        via find_stuck_queue_items) and re-queues each one
        (processing -> pending, clearing processed_by) so it gets
        processed again. Only `processing` rows with a stale
        claimed_at are ever touched; done / needs_review / failed /
        pending rows and freshly claimed rows are left alone, and a
        row with no usable claimed_at is never re-queued on a guess.

        DASHBOARD-SIDE GAP (not yet implemented — see the report):
        the re-queue needs POST /api/queue/<id>/requeue and the claim
        endpoint needs to stamp claimed_at when it claims (migration
        010 adds the column; the claim handler currently reads only
        `agent` and ignores any claimed_at FRIDAY passes, so FRIDAY
        cannot stamp it from here). Until those land, queue_requeue()
        returns None (404) and this logs one warn event + a
        once-per-day handoff to JARVIS saying exactly what is
        missing, instead of silently dropping the stuck item. The
        sweeper itself is complete and tested against a stub API
        implementing the endpoint, so it starts working as soon as
        the dashboard side lands — no FRIDAY change needed then.
        Returns the list of item ids actually re-queued. Never raises.
        """
        now = now or datetime.now()
        try:
            items = self.api.queue_list(status="processing")
        except Exception as e:  # noqa: BLE001 — API client never
            # raises, but a stub in tests might; never kill the loop
            print(f"[{NAME}] stuck-queue sweep failed: {e}", file=sys.stderr)
            return []
        if not items:
            return []
        stuck = find_stuck_queue_items(items, now)
        if not stuck:
            return []
        requeued, failed = [], []
        for item in stuck:
            try:
                ok = self.api.queue_requeue(item["id"])
            except Exception:  # noqa: BLE001 — see above
                ok = None
            (requeued if ok else failed).append(item["id"])
        if requeued:
            ids = ", ".join(f"#{i}" for i in requeued)
            self.think(
                "info", f"Re-queued {len(requeued)} stuck upload(s): {ids}",
                "Those uploads were claimed a while ago but never "
                "resolved, so nobody was ever going to pick them up "
                "again — re-queueing them gives them another chance.",
                "I checked the upload queue for items stuck in "
                f"processing for over {STUCK_QUEUE_MINUTES} minutes.",
                f"Re-queued {ids} back to pending.")
            self.note(f"Re-queued stuck upload(s): {ids}")
        if failed:
            ids = ", ".join(f"#{i}" for i in failed)
            self._report_problem(
                "warn", f"Stuck upload(s) {ids} could not be re-queued",
                "Those uploads are stuck in processing and I tried to "
                "put them back in the queue — but the dashboard has no "
                "re-queue endpoint yet, so they are still stuck.",
                "I found the stuck items and tried to re-queue them.",
                "The dashboard has no POST /api/queue/<id>/requeue "
                "endpoint (and the claim endpoint does not stamp "
                "claimed_at yet) — flagged for JARVIS.",
                handoff_key="queue-requeue-missing",
                handoff=("JARVIS", "handoff",
                         f"Upload(s) {ids} are stuck in processing and "
                         f"FRIDAY cannot re-queue them: the dashboard "
                         f"needs POST /api/queue/<id>/requeue "
                         f"(processing -> pending, clearing "
                         f"processed_by) and the claim endpoint needs "
                         f"to stamp claimed_at on claim (migration "
                         f"010 adds the column)."))
        return requeued

    # -- daily budget rollover ------------------------------------

    @staticmethod
    def _rollover_outcome(data):
        """Summarise one rollover endpoint response, no I/O.

        Returns (moved_total, warnings, retryable, lines): moved is
        the £ moved across budgets; warnings are endpoint warnings
        (e.g. a short pot — the transfer still went through);
        retryable is True when a budget failed in a way the next run
        should retry (no transfer and not simply 'nothing left');
        lines are plain-English per-budget lines."""
        moved = 0.0
        warnings = []
        retryable = False
        lines = []
        for r in data.get("results", []):
            if r.get("transfer_id"):
                moved += r.get("amount") or 0.0
                line = (f"{r['budget']}: moved "
                        f"£{r['amount']:.2f} to the rollover pot")
                if r.get("warning"):
                    warnings.append(r["warning"])
                    line += f" — {r['warning']}"
                lines.append(line)
            elif (r.get("skipped_reason")
                    == "nothing left to move for this day"):
                lines.append(f"{r['budget']}: nothing left to move")
            else:
                retryable = True
                lines.append(f"{r['budget']}: couldn't move it — "
                             f"{r.get('skipped_reason') or 'unknown reason'}")
        return moved, warnings, retryable, lines

    def _apply_rollover_outcome(self, data, day):
        """Log one rollover outcome and mark the day done when safe.

        Marks the day rolled unless a budget failed in a way the next
        run should retry — then the warning stays visible and the
        next check cycle retries it (the endpoint is idempotent, so
        the budgets that already moved compute £0 and skip). Returns
        the plain-English summary lines."""
        moved, warnings, retryable, lines = self._rollover_outcome(data)
        day = data.get("day") or day
        detail = "; ".join(lines) if lines else "No budgets have a rollover pot."
        if retryable:
            self._report_problem(
                "warn", f"Budget rollover for {day} partly failed",
                "Yesterday's unspent should have moved into the "
                "rollover pot, and part of it didn't.",
                f"I ran the rollover for {day}.",
                detail + " — I'll try the failed part again on the "
                "next check.",
                handoff_key=f"rollover-fail-{day}",
                handoff=("JARVIS", "handoff",
                         f"FRIDAY's budget rollover for {day} partly "
                         f"failed: {detail}"))
        else:
            # Only ever advance the guard forward: a day is marked
            # rolled only when its own roll succeeded, and days are
            # rolled oldest-first, so a later success must never
            # paper over an earlier day that still needs retrying.
            if (self._last_rollover_date is None
                    or day > self._last_rollover_date):
                self._last_rollover_date = day
            summary = (f"moved £{moved:.2f} into the rollover pot"
                       if moved > 0 else "nothing was left to move")
            if warnings:
                # Money moved — the warning (e.g. a short pot) is
                # worth a warn-level event in the feed, but it is not
                # a failed round: the rollover itself succeeded, so
                # the check round stays healthy and the calm line
                # still fires.
                self.think(
                    "warn", f"Budget rollover for {day}: {summary}",
                    "Yesterday's unspent should have moved into the "
                    "rollover pot, so I ran it.",
                    f"I ran the rollover for {day}.",
                    detail)
            else:
                self.think(
                    "info", f"Budget rollover for {day}: {summary}",
                    "Yesterday's unspent should have moved into the "
                    "rollover pot, so I ran it.",
                    f"I ran the rollover for {day}.",
                    detail)
            self.note(f"Rollover {day}: {summary}")
        return lines

    def _seed_last_rollover_date(self):
        """Seed the in-memory rollover guard from rollover history.

        On a fresh start _last_rollover_date is None, which on its own
        would only ever catch up yesterday — a multi-day outage that
        spans a restart would still lose the older days. The dashboard
        keeps the history: every rollover writes a transfer with
        rollover_day = the day it rolls. So read the transfer list
        once and take the latest such day. Safe to be wrong: the
        rollover endpoint is idempotent, so re-rolling an already
        rolled day moves £0. Any failure (API down, no transfers yet)
        leaves the guard unset and check_rollover() falls back to
        rolling yesterday only.
        """
        try:
            rows = self.api.transfers()
        except Exception:  # noqa: BLE001 — API client never raises,
            # but a stub in tests might; never let it kill the loop
            rows = None
        if not rows:
            return
        day = last_rolled_date_from_transfers(rows)
        if day:
            self._last_rollover_date = day

    def check_rollover(self, now=None):
        """Daily budget rollover, on the 5-min check cycle.

        Rolls EVERY unrolled day since the last rolled date, oldest
        first — not just yesterday. A multi-day FRIDAY outage is
        caught up day by day on the next check (the endpoint accepts
        an explicit day and is idempotent, so re-rolling a day moves
        £0). The in-memory guard stops a day being rolled twice in
        one process; after a restart it is re-seeded from the
        rollover transfers (see _seed_last_rollover_date).

        Stops at the first day that fails: on an API failure the day
        is NOT marked rolled, a warn event + a once-per-day handoff
        to JARVIS stay open, and the next cycle retries that day
        first. A day whose budgets partly failed (retryable) is
        likewise left unmarked and retried — and no later day is
        rolled past it, so the guard always means "every day up to
        here is done". Quiet when nothing is due.
        """
        now = now or datetime.now()
        if self._last_rollover_date is None:
            self._seed_last_rollover_date()
        days = missed_rollover_days(now, self._last_rollover_date)
        for day in days:
            data = self.api.rollover(day)
            if data is None:
                self._report_problem(
                    "warn", f"Budget rollover for {day} failed",
                    f"It's a new day and {day}'s unspent should have "
                    f"moved into the rollover pot, so I tried to run it.",
                    f"I called the dashboard's rollover for {day}.",
                    "The dashboard didn't answer — I'll try again on "
                    "the next check.",
                    handoff_key=f"rollover-fail-{day}",
                    handoff=("JARVIS", "handoff",
                             f"FRIDAY's budget rollover for {day} failed: "
                             f"the dashboard didn't answer."))
                return
            self._apply_rollover_outcome(data, day)
            if self._last_rollover_date != day:
                # _apply_rollover_outcome left the day unmarked: a
                # budget failed in a retryable way. It already logged
                # the warn event + handoff; stop here so no later day
                # is rolled past the failed one — the next cycle
                # retries this day first.
                return

    def check_auto_expire(self, now=None):
        """Nightly auto-expire, on the 5-min check cycle.

        Runs EVERY unexpired day since the last run, oldest first —
        the same catch-up pattern as the rollover: a multi-day FRIDAY
        outage expires all missed days at once on the next check.
        Days are Europe/London dates (the service expires by London
        date, so this passes London days, not container-UTC days).
        The endpoint does the work server-side — only what's left,
        never a batch with no expiry date, never a batch already
        used/expired, never money — and FRIDAY only reports it. One
        summary event per run, only when something expired; quiet (a
        round note) when nothing did. Stops at the first day that
        fails: the day stays unmarked and the next cycle retries it.
        """
        now = now or datetime.now(timezone.utc)
        days = missed_auto_expire_days(now, self._last_auto_expire_date)
        if not days:
            self.note("auto-expire: nothing due")
            return
        expired_all = []
        for day in days:
            data = self.api.auto_expire(day)
            if data is None:
                self._report_problem(
                    "warn", f"Auto-expire for {day} failed",
                    f"Batches past their expiry date should have been "
                    f"marked expired for {day}, so I tried to run it.",
                    f"I called the dashboard's auto-expire for {day}.",
                    "The dashboard didn't answer — I'll try again on "
                    "the next check.",
                    handoff_key=f"auto-expire-fail-{day}",
                    handoff=("JARVIS", "handoff",
                             f"FRIDAY's auto-expire for {day} failed: "
                             f"the dashboard didn't answer."))
                return
            for e in data.get("expired") or []:
                expired_all.append((day, e))
            if (self._last_auto_expire_date is None
                    or day > self._last_auto_expire_date):
                self._last_auto_expire_date = day
        if not expired_all:
            self.note("auto-expire: nothing past date")
            return
        shown = expired_all[:5]
        lines = []
        for _day, e in shown:
            name = e.get("product") or f"batch {e.get('batch_id')}"
            lines.append(f"{name} ({e.get('qty')} {e.get('unit')})")
        headline = (f"Auto-expired {len(expired_all)} batch(es): "
                    + "; ".join(lines))
        if len(expired_all) > 5:
            headline += f" and {len(expired_all) - 5} more"
        full = "; ".join(
            f"{e.get('product') or 'batch ' + str(e.get('batch_id'))} "
            f"({e.get('qty')} {e.get('unit')}, expired {day})"
            for day, e in expired_all)
        self.think(
            "info", headline,
            "Those batches passed their expiry date with stock left, "
            "so the waste needs recording — the nightly job does that "
            "instead of leaving them sitting as fresh.",
            f"I ran the dashboard's auto-expire for "
            f"{days[0]}–{days[-1]}.",
            f"Expired: {full}. Money untouched.")
        self.note(headline)

    def run_check(self):
        """One full check round. Never raises; every failure is an event.

        When nothing is wrong, the round logs exactly one calm line
        ("All four host services are up — nothing to fix"), with the
        round's notes as its detail — not a wall of per-check lines.
        """
        self.issues = []
        self._round_notes = []
        self.heartbeat("working", "Running scheduled checks…")
        for step, fn in (
            ("host services", self.check_host_services),
            ("failed units", self.check_failed_units),
            ("containers", self.check_containers),
            ("HTTP health", self.check_http),
            ("host resources", self.check_host_resources),
            ("certificates", self.check_certs),
            ("upload queue", self.check_queue),
            ("stuck queue sweep", self.sweep_stuck_queue),
            ("budget rollover", self.check_rollover),
            ("auto-expire", self.check_auto_expire),
        ):
            try:
                fn()
            except Exception as e:  # noqa: BLE001 — one bad check must
                # never kill the loop or the other checks
                self.issues.append(f"Check step '{step}' crashed")
                self.think(
                    "warn", f"Check step '{step}' crashed",
                    f"The '{step}' check itself broke — I still don't "
                    f"know whether that part of the server is healthy.",
                    f"I ran the '{step}' check.",
                    f"It crashed ({e}) — flagged for JARVIS.",
                    handoff=("JARVIS", "handoff",
                             f"FRIDAY's '{step}' check crashed ({e})."))
        if self.issues:
            self.heartbeat(
                "warning",
                f"{len(self.issues)} issue(s) need attention — see activity feed",
                last_action=self.issues[-1])
        else:
            detail = "Checked: " + "; ".join(self._round_notes) \
                if self._round_notes else "Everything I watch is healthy."
            self.think(
                "info", "Health check: all clear — nothing to fix",
                "I ran the full round of checks and nothing needs "
                "attention, so there's nothing to do — just the calm line.",
                "I ran the scheduled checks.",
                detail)
            self.heartbeat("online", "All services healthy",
                           last_action="Scheduled checks passed — all services healthy")

    # -- task inbox (phase 3) --------------------------------------

    def _restart_service(self, name):
        """Restart a host service via SSH and verify it. Returns
        (ok, reply) — the reply is plain English for the requester."""
        if not self.ssh.enabled:
            return False, (f"I can't restart {name} — I have no SSH "
                           f"access to the server right now.")
        rc, _o, _e = self.ssh_logged(f"systemctl restart {name}")
        if rc != 0:
            return False, (f"I tried to restart {name} but the restart "
                           f"failed (rc={rc}).")
        rc, out, _e = self.ssh_logged(f"systemctl is-active {name}")
        if rc == 0 and out.strip() == "active":
            used = self._note_restart("service", name)
            return True, (f"{name} is back up and active (restart {used} "
                          f"of {MAX_RESTARTS_PER_DAY} today).")
        return False, (f"I restarted {name} but it still isn't active "
                       f"({out.strip() or 'unknown'}).")

    def _restart_container(self, name):
        """Restart a container (Docker socket first, SSH fallback).
        Returns (ok, reply)."""
        if self.docker is not None:
            try:
                self.docker.containers.get(name).restart()
                used = self._note_restart("container", name)
                return True, (f"{name} is running again (restart {used} "
                              f"of {MAX_RESTARTS_PER_DAY} today).")
            except Exception as e:  # noqa: BLE001 — missing / restart failed
                return False, (f"I tried to restart {name} but it failed "
                               f"({e}).")
        if self.ssh.enabled:
            rc, _o, _e = self.ssh_logged(f"docker restart {name}")
            if rc == 0:
                used = self._note_restart("container", name)
                return True, (f"{name} is running again (restart {used} "
                              f"of {MAX_RESTARTS_PER_DAY} today).")
            return False, (f"I tried to restart {name} over SSH but it "
                           f"failed (rc={rc}).")
        return False, (f"I can't restart {name} — the Docker socket and "
                       f"SSH are both unavailable.")

    def _resources_report(self):
        """Plain-English disk / memory / load numbers, or why they
        couldn't be read."""
        parts = []
        rc, out, err = self.host_command("df -h")
        if rc == 0:
            try:
                parts.append(f"disk {parse_df(out)}% used")
            except (ValueError, IndexError):
                parts.append("disk reading didn't parse")
        else:
            parts.append(f"disk check unavailable ({_short(err) or rc})")
        rc, out, err = self.host_command("free -m")
        if rc == 0:
            try:
                parts.append(f"memory {parse_free(out):.0f}% used")
            except (ValueError, IndexError):
                parts.append("memory reading didn't parse")
        else:
            parts.append(f"memory check unavailable ({_short(err) or rc})")
        rc, out, err = self.host_command("uptime")
        if rc == 0:
            try:
                parts.append(f"1-min load {parse_uptime(out)}")
            except (ValueError, IndexError):
                parts.append("load reading didn't parse")
        else:
            parts.append(f"load check unavailable ({_short(err) or rc})")
        return "Right now: " + ", ".join(parts) + "."

    def _certs_report(self):
        """Plain-English certificate expiry for every watched domain."""
        parts = []
        for domain in self.cert_domains:
            days = None
            if self.ssh.enabled:
                rc, out, _e = self.ssh_logged(
                    f"openssl s_client -connect {domain}:443 "
                    f"-servername {domain}")
                if rc == 0:
                    try:
                        days = cert_days_left_openssl_output(out)
                    except ValueError:
                        days = None
            else:
                try:
                    days = cert_days_left_python(domain)
                except Exception:  # noqa: BLE001 — handshake/DNS failed
                    days = None
            parts.append(f"{domain}: {days} day(s) left"
                         if days is not None
                         else f"{domain}: couldn't check")
        return "Certificates — " + "; ".join(parts) + "."

    def handle_task(self, task):
        """Claim one task, do it, reply. Returns True when handled.

        Every outcome ends in a task reply, a thought-triple event and
        a message to the requester — never a fake success, never an
        invented result.
        """
        task_id = task.get("id")
        request = (task.get("request") or "").strip()
        requested_by = task.get("requested_by") or "Wenura"
        if not self.api.task_claim(task_id, NAME):
            return False  # claimed by someone else / API error
        doing_now = self._current_task  # what she was doing before this task
        self.heartbeat("working", f"Asked: {request[:80]}")
        reply_to = requested_by if requested_by in CREW else "JARVIS"
        intent, target = parse_task_request(request)
        status = "done"
        if intent == "unknown":
            status = "declined"
            reply = ("I can't do that one — here's what I can do: "
                     + CAPABILITY_LIST)
            reason = ("The request didn't match anything I know how to "
                      "do, and I'd rather say so than guess.")
            action = ("I read the request and checked it against my "
                      "capabilities.")
        elif target in BLOCKED_RESTARTS:
            status = "declined"
            reply = (f"I can't restart {target} — "
                     f"{BLOCKED_RESTARTS[target]}, so I'd cut myself off. "
                     f"A human has to do that one.")
            reason = (f"You asked me to restart {target}, but "
                      f"{BLOCKED_RESTARTS[target]}.")
            action = "I checked whether the restart was safe to do."
        elif intent == "restart_service":
            if not self._restart_allowed("service", target):
                used = self.restarts.get(("service", target, _today()), 0)
                status = "declined"
                reply = (f"I've already restarted {target} {used} times "
                         f"today, so I'm not restarting it again — it "
                         f"keeps failing and needs a human.")
                reason = (f"{target} keeps failing even after restarts, "
                          f"so another restart would just loop.")
                action = "I checked how many times I've restarted it today."
            else:
                ok, reply = self._restart_service(target)
                reason = (f"You asked me to restart {target}, and it's "
                          f"one of the services I'm allowed to restart.")
                action = f"I restarted {target} and checked it came back."
                if not ok:
                    self.handoff_once(
                        f"task-restart-fail-{target}", "JARVIS", "handoff",
                        f"Task restart of {target} failed: {reply}")
        elif intent == "restart_container":
            if not self._restart_allowed("container", target):
                used = self.restarts.get(("container", target, _today()), 0)
                status = "declined"
                reply = (f"I've already restarted {target} {used} times "
                         f"today, so I'm not restarting it again — it "
                         f"keeps failing and needs a human.")
                reason = (f"{target} keeps failing even after restarts, "
                          f"so another restart would just loop.")
                action = "I checked how many times I've restarted it today."
            else:
                ok, reply = self._restart_container(target)
                reason = (f"You asked me to restart {target}, and it's "
                          f"one of the containers I'm allowed to restart.")
                action = f"I restarted {target} and checked it came back."
                if not ok:
                    self.handoff_once(
                        f"task-restart-fail-{target}", "JARVIS", "handoff",
                        f"Task restart of {target} failed: {reply}")
        elif intent == "status":
            self.run_check()
            if self.issues:
                reply = ("Not all clear — " + "; ".join(self.issues)
                         + ". I've flagged each one on the activity feed.")
            else:
                reply = ("All clear — " + "; ".join(self._round_notes)
                         + "." if self._round_notes
                         else "All clear — everything I watch is healthy.")
            reason = "You asked how the server is doing, so I ran the full round of checks."
            action = "I ran the scheduled checks."
        elif intent == "resources":
            reply = self._resources_report()
            reason = "You asked for the server's numbers, so I read them live."
            action = "I checked disk, memory and load."
        elif intent == "certs":
            reply = self._certs_report()
            reason = "You asked about the certificates, so I checked when each one expires."
            action = "I read the certificate expiry for every site."
        elif intent == "queue":
            pending = self.api.queue_pending()
            if pending is None:
                reply = "I couldn't reach the dashboard to count the queue — try again in a minute."
            elif pending == 0:
                reply = "The upload queue is empty — nothing waiting."
            else:
                reply = (f"{pending} item(s) waiting in the upload queue"
                         + (" — I'm working through them."
                            if self.queue_enabled
                            else " — queue processing is off, so they're "
                            "waiting for someone to pick them up."))
            reason = "You asked about the upload queue, so I counted what's waiting."
            action = "I checked the queue."
        elif intent == "rollover":
            data = self.api.rollover()
            if data is None:
                reply = ("I couldn't reach the dashboard to run the "
                         "rollover — try again in a minute.")
                reason = ("You asked me to roll the budgets over, but "
                          "the dashboard didn't answer.")
                action = "I tried the dashboard's rollover."
            else:
                day = data.get("day") or "yesterday"
                moved, _warnings, retryable, lines = \
                    self._rollover_outcome(data)
                if not retryable:
                    self._last_rollover_date = day
                detail = ("; ".join(lines) if lines
                          else "no budgets have a rollover pot")
                reply = f"Rollover for {day}: {detail}."
                reason = ("You asked me to roll the budgets over, so I "
                          "ran it.")
                action = "I ran the dashboard's rollover."
        else:  # intent == "doing"
            reply = f"Right now I'm {doing_now}."
            reason = "You asked what I'm doing, so I checked my current task."
            action = "I looked at what I'm working on."
        self.api.task_resolve(task_id, status, reply)
        self.think("info" if status == "done" else "warn",
                   f"Task: {request[:80]}",
                   reason, action, f"Result: {reply}")
        self.api.message(reply_to, "reply",
                         f"Re: '{request[:80]}' — {reply}")
        if self.issues:
            self.heartbeat(
                "warning",
                f"{len(self.issues)} issue(s) need attention — see activity feed")
        else:
            self.heartbeat("online", "All services healthy")
        return True

    def poll_tasks(self):
        """Poll the task inbox and handle each pending task. Never raises."""
        tasks = self.api.tasks("pending")
        if not tasks:
            return
        for task in tasks:
            try:
                self.handle_task(task)
            except Exception as e:  # noqa: BLE001 — one bad task must
                # never kill the loop
                print(f"[{NAME}] task {task.get('id')} crashed ({e})",
                      file=sys.stderr)


def build_docker_client(dry_run):
    """Return a docker client, or None (dry-run / no socket). Never raises."""
    if dry_run:
        print(f"[{NAME}] dry-run: Docker checks skipped", flush=True)
        return None
    try:
        import docker
        client = docker.from_env()
        client.ping()
        return client
    except Exception as e:  # noqa: BLE001 — no socket / daemon down
        print(f"[{NAME}] Docker unavailable ({e}) — container checks "
              f"will be skipped", file=sys.stderr)
        return None


def main():
    ap = argparse.ArgumentParser(description="FRIDAY — VPS operations agent")
    ap.add_argument("--once", action="store_true",
                    help="run one heartbeat + one full check, then exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="skip Docker (test mode)")
    args = ap.parse_args()

    if not API_KEY:
        print(f"[{NAME}] ERROR: DASHBOARD_API_KEY is not set", file=sys.stderr)
        sys.exit(1)

    dry_run = DRY_RUN or args.dry_run
    health_urls = None
    cert_domains = None
    if os.environ.get("FRIDAY_HEALTH_URLS"):
        try:
            health_urls = [
                (label, url, int(code), bool(ig))
                for label, url, code, ig in json.loads(
                    os.environ["FRIDAY_HEALTH_URLS"])
            ]
        except (ValueError, TypeError) as e:
            print(f"[{NAME}] bad FRIDAY_HEALTH_URLS, using defaults: {e}",
                  file=sys.stderr)
    if os.environ.get("FRIDAY_CERT_DOMAINS"):
        try:
            cert_domains = json.loads(os.environ["FRIDAY_CERT_DOMAINS"])
        except ValueError as e:
            print(f"[{NAME}] bad FRIDAY_CERT_DOMAINS, using defaults: {e}",
                  file=sys.stderr)

    api = DashboardAPI(DASHBOARD_URL, API_KEY)
    ssh = SSHRunner(SSH_KEY, SSH_HOST, enabled=SSH_ENABLED,
                    timeout=SSH_TIMEOUT)
    friday = Friday(api, build_docker_client(dry_run), ssh, dry_run=dry_run,
                    health_urls=health_urls, cert_domains=cert_domains)

    print(f"[{NAME}] starting — dashboard {DASHBOARD_URL}, "
          f"heartbeat {HEARTBEAT_SECONDS}s, check {CHECK_SECONDS}s, "
          f"queue {QUEUE_SECONDS}s, tasks {TASK_SECONDS}s, "
          f"ollama {OLLAMA_URL}, "
          f"SSH {'enabled' if ssh.enabled else 'disabled'}",
          flush=True)
    if not os.path.isdir(friday.data_dir):
        friday.log("warn", f"Data volume not mounted at "
                   f"{friday.data_dir} — queue photos will be unreadable "
                   f"until the dashboard_data volume is mounted "
                   f"(see docker-compose.yml)")
    friday.heartbeat("online", "Starting up…")
    friday.run_check()
    friday.process_one_queue_item()
    friday.poll_tasks()
    if args.once:
        print(f"[{NAME}] --once: done", flush=True)
        return
    last_check = time.monotonic()
    last_queue = time.monotonic()
    last_task = time.monotonic()
    while not STOP:
        time.sleep(HEARTBEAT_SECONDS)
        if STOP:
            break
        if time.monotonic() - last_queue >= QUEUE_SECONDS:
            try:
                friday.process_one_queue_item()
            except Exception as e:  # noqa: BLE001 — never kill the loop
                print(f"[{NAME}] queue poll crashed ({e})", file=sys.stderr)
            last_queue = time.monotonic()
        if time.monotonic() - last_task >= TASK_SECONDS:
            try:
                friday.poll_tasks()
            except Exception as e:  # noqa: BLE001 — never kill the loop
                print(f"[{NAME}] task poll crashed ({e})", file=sys.stderr)
            last_task = time.monotonic()
        if time.monotonic() - last_check >= CHECK_SECONDS:
            friday.run_check()
            last_check = time.monotonic()
        else:
            if friday.issues:
                friday.heartbeat(
                    "warning",
                    f"{len(friday.issues)} issue(s) need attention — "
                    f"see activity feed")
            else:
                friday.heartbeat("online", "All services healthy")
    print(f"[{NAME}] stopping", flush=True)


if __name__ == "__main__":
    main()
