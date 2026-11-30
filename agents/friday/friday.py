#!/usr/bin/env python3
"""FRIDAY — VPS operations agent for the dashboard crew.

Runs as its own container on arc-server (see docker-compose.yml). Loop:
heartbeat the dashboard every 60 s, full check every 5 min.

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

Every SSH command FRIDAY runs is logged as an agent_event (level info,
including the command and its result), so the activity feed is the
audit trail for its terminal access.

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
  the API only (POST /api/calories, /api/transactions, /api/groceries).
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
  FRIDAY_QUEUE_ENABLED      1 = process queue items (default), 0 = watch only
  FRIDAY_DATA_DIR      default /data (dashboard data volume, read-only)
                       — FRIDAY reads upload photos from here
  OLLAMA_URL           default http://ollama:11434 (ai-core network)
  FRIDAY_VISION_MODEL  default llava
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
from datetime import datetime, timedelta

import requests

NAME = "FRIDAY"
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "http://100.86.98.93:8080").rstrip("/")
API_KEY = os.environ.get("DASHBOARD_API_KEY", "")
HEARTBEAT_SECONDS = int(os.environ.get("FRIDAY_HEARTBEAT_SECONDS", "60"))
CHECK_SECONDS = int(os.environ.get("FRIDAY_CHECK_SECONDS", "300"))
QUEUE_SECONDS = int(os.environ.get("FRIDAY_QUEUE_SECONDS", "120"))
QUEUE_ENABLED = os.environ.get("FRIDAY_QUEUE_ENABLED", "1") not in ("", "0", "false", "False")
DATA_DIR = os.environ.get("FRIDAY_DATA_DIR", "/data")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434").rstrip("/")
VISION_MODEL = os.environ.get("FRIDAY_VISION_MODEL", "llava")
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
    {{"name": "item name", "quantity": 1, "unit": "pack", "price": 1.23, "expiry_date": "YYYY-MM-DD or null", "notes": "anything visible"}}
  ],
  "total_price": 12.34,
  "receipt_date": "YYYY-MM-DD or null",
  "dish": "name of the dish if this is a cooked meal, or null",
  "calories_visible": {{"item": "name", "kcal": 123}} or null,
  "summary": "one plain line describing what you see"
}}

Rules:
- Only report what you can actually see or read in the photo. Never guess a price, expiry date or calorie number.
- calories_visible: only fill in when a calorie number is printed on packaging, a menu or a receipt in the photo.
- expiry_date: only when printed on packaging and readable.
- Numbers must be plain numbers, not strings.
- If you cannot identify anything, return confidence 0 and an empty items list."""

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

STOP = False


def _handle_signal(_signum, _frame):
    global STOP
    STOP = True


signal.signal(signal.SIGTERM, _handle_signal)
signal.signal(signal.SIGINT, _handle_signal)


def _today():
    return datetime.now().strftime("%Y-%m-%d")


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

    def event(self, level, text):
        print(f"[{NAME}] {level.upper()}: {text}", flush=True)
        return self.call("POST", "/api/agents/event",
                         {"agent": NAME, "level": level, "event": text})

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

    # Queue results are written ONLY through these API calls — FRIDAY
    # never writes the dashboard DB directly.
    def add_calories(self, entry):
        return self.call("POST", "/api/calories", entry)

    def add_transaction(self, tx):
        return self.call("POST", "/api/transactions", tx)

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
    return (expiry - datetime.utcnow()).days


def cert_days_left_openssl_output(stdout):
    """Parse `notAfter=Dec 27 23:59:59 2026 GMT` from s_client output."""
    m = re.search(r"notAfter=(.+)", stdout or "")
    if not m:
        raise ValueError("no notAfter line in openssl output")
    expiry = datetime.strptime(m.group(1).strip(), "%b %d %H:%M:%S %Y %Z")
    return (expiry - datetime.utcnow()).days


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

    # -- helpers -----------------------------------------------------

    def heartbeat(self, status, task, last_action=None):
        self.api.heartbeat(status, task, last_action)

    def log(self, level, text):
        self.api.event(level, text)

    def _restart_allowed(self, kind, name):
        """True if this service/container may be restarted once more today."""
        key = (kind, name, _today())
        return self.restarts.get(key, 0) < MAX_RESTARTS_PER_DAY

    def _note_restart(self, kind, name):
        key = (kind, name, _today())
        self.restarts[key] = self.restarts.get(key, 0) + 1
        return self.restarts[key]

    def ssh_logged(self, command, timeout=None):
        """Run one SSH command and log it as an info event (command +
        result). Returns (rc, stdout, stderr); rc None = SSH unavailable.
        """
        rc, out, err = self.ssh.run(command, timeout=timeout)
        if rc is None:
            return rc, out, err
        result = _short(out) or _short(err) or f"rc={rc}"
        self.log("info", f"SSH {command} → rc={rc} {result}")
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

    def _report_problem(self, level, problem):
        """Log a problem, with a local-LLM one-liner appended if available."""
        self.issues.append(problem)
        summary = self._maybe_summarise(problem)
        text = problem + (f" — {summary}" if summary else "")
        self.log(level, text)

    # -- individual checks (each never raises) ---------------------

    def check_host_services(self):
        """Host services via SSH systemctl. Skipped when SSH is down."""
        if not self.ssh.enabled:
            return
        for svc in HOST_SERVICES:
            rc, out, _err = self.ssh_logged(f"systemctl is-active {svc}")
            if rc == 0 and out.strip() == "active":
                continue
            state = out.strip() or "unknown"
            if not self._restart_allowed("service", svc):
                used = self.restarts.get(("service", svc, _today()), 0)
                self._report_problem(
                    "alert", f"Service {svc} is {state} and already "
                    f"restarted {used}x today — not restarting again, "
                    f"needs a human")
                continue
            rc2, _o2, _e2 = self.ssh_logged(f"systemctl restart {svc}")
            if rc2 != 0:
                self._report_problem(
                    "alert", f"Service {svc} is {state} and restart "
                    f"failed (rc={rc2}) — needs a human")
                continue
            used = self._note_restart("service", svc)
            rc3, out3, _e3 = self.ssh_logged(f"systemctl is-active {svc}")
            if rc3 == 0 and out3.strip() == "active":
                self.log("warn", f"Service {svc} was {state} — restarted "
                         f"({used}/{MAX_RESTARTS_PER_DAY} today)")
            else:
                snippet = ""
                _rc4, out4, _e4 = self.ssh_logged(
                    f"journalctl -u {svc} --since 1h --no-pager")
                lines = [l for l in (out4 or "").splitlines() if l.strip()]
                if lines:
                    snippet = " — last log: " + _short(" | ".join(lines[-3:]), 300)
                self._report_problem(
                    "alert", f"Service {svc} restarted but still "
                    f"{out3.strip() or 'not active'}{snippet}")

    def check_failed_units(self):
        """systemctl list-units --failed via SSH. Skipped when SSH is down."""
        if not self.ssh.enabled:
            return
        rc, out, _err = self.ssh_logged("systemctl list-units --failed")
        if rc != 0:
            self.log("warn", f"Failed-units check returned rc={rc}")
            return
        failed = parse_failed_units(out)
        if failed:
            self._report_problem(
                "warn", "Failed systemd units: " + ", ".join(failed))

    def check_containers(self):
        """Watched containers: Docker socket first, SSH fallback."""
        if self.docker is not None:
            for name in WATCH_CONTAINERS:
                try:
                    container = self.docker.containers.get(name)
                    running = container.attrs.get("State", {}).get("Status") == "running"
                except Exception as e:  # noqa: BLE001 — container missing etc.
                    self._report_problem(
                        "alert", f"Container {name} not found ({e})")
                    continue
                if running:
                    continue
                if not self._restart_allowed("container", name):
                    used = self.restarts.get(("container", name, _today()), 0)
                    self._report_problem(
                        "alert", f"Container {name} is down and already "
                        f"restarted {used}x today — not restarting again, "
                        f"needs a human")
                    continue
                try:
                    container.restart()
                    used = self._note_restart("container", name)
                    self.log("warn", f"Container {name} was down — restarted "
                             f"({used}/{MAX_RESTARTS_PER_DAY} today)")
                except Exception as e:  # noqa: BLE001 — restart failed
                    self._report_problem(
                        "alert", f"Container {name} is down and restart "
                        f"failed ({e})")
            return
        # No socket — fall back to SSH docker commands (whitelisted).
        if not self.ssh.enabled:
            self.log("warn", "Docker socket unavailable and no SSH — "
                     "container checks skipped this round")
            return
        rc, out, _err = self.ssh_logged("docker ps")
        if rc != 0:
            self.log("warn", f"docker ps over SSH failed (rc={rc})")
            return
        running = set()
        for line in (out or "").splitlines()[1:]:
            fields = line.split()
            if fields:
                running.add(fields[-1])
        for name in WATCH_CONTAINERS:
            if name in running:
                continue
            if not self._restart_allowed("container", name):
                used = self.restarts.get(("container", name, _today()), 0)
                self._report_problem(
                    "alert", f"Container {name} is down and already "
                    f"restarted {used}x today — not restarting again, "
                    f"needs a human")
                continue
            rc2, _o2, _e2 = self.ssh_logged(f"docker restart {name}")
            if rc2 == 0:
                used = self._note_restart("container", name)
                self.log("warn", f"Container {name} was down — restarted "
                         f"over SSH ({used}/{MAX_RESTARTS_PER_DAY} today)")
            else:
                self._report_problem(
                    "alert", f"Container {name} is down and SSH restart "
                    f"failed (rc={rc2})")

    def check_http(self):
        for label, url, expected, ignore_cert in self.health_urls:
            try:
                r = requests.get(url, timeout=10, allow_redirects=False,
                                 verify=not ignore_cert)
                if r.status_code != expected:
                    self._report_problem(
                        "warn", f"{label} returned HTTP {r.status_code} "
                        f"(expected {expected}) at {url}")
            except requests.RequestException as e:
                self._report_problem(
                    "alert", f"{label} is unreachable at {url} "
                    f"({type(e).__name__}: {e})")

    def check_host_resources(self):
        """Disk / memory / load via SSH (or locally in dry-run)."""
        rc, out, err = self.host_command("df -h")
        if self.ssh.enabled:
            self.log("info", f"SSH df -h → rc={rc} {_short(out) or _short(err)}")
        if rc == 0:
            try:
                pct = parse_df(out)
                if pct > DISK_WARN_PCT:
                    self._report_problem(
                        "warn", f"Root disk is {pct}% full "
                        f"(over {DISK_WARN_PCT}%)")
            except (ValueError, IndexError) as e:
                self.log("warn", f"Could not parse df output ({e})")
        elif rc is None:
            self.log("warn", f"Disk check unavailable ({_short(err)})")
        else:
            self.log("warn", f"df -h failed (rc={rc})")
        rc, out, err = self.host_command("free -m")
        if self.ssh.enabled:
            self.log("info", f"SSH free -m → rc={rc} {_short(out) or _short(err)}")
        if rc == 0:
            try:
                pct = parse_free(out)
                if pct > MEM_WARN_PCT:
                    self._report_problem(
                        "warn", f"Memory is {pct:.0f}% used "
                        f"(over {MEM_WARN_PCT}%)")
            except (ValueError, IndexError) as e:
                self.log("warn", f"Could not parse free output ({e})")
        elif rc is None:
            self.log("warn", f"Memory check unavailable ({_short(err)})")
        else:
            self.log("warn", f"free -m failed (rc={rc})")
        rc, out, err = self.host_command("uptime")
        if self.ssh.enabled:
            self.log("info", f"SSH uptime → rc={rc} {_short(out) or _short(err)}")
        if rc == 0:
            try:
                load = parse_uptime(out)
                if load > LOAD_WARN:
                    self._report_problem(
                        "warn", f"1-min load average is {load} "
                        f"(over {LOAD_WARN} on 4 vCPUs)")
            except (ValueError, IndexError) as e:
                self.log("warn", f"Could not parse uptime output ({e})")
        elif rc is None:
            self.log("warn", f"Load check unavailable ({_short(err)})")
        else:
            self.log("warn", f"uptime failed (rc={rc})")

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
                    "warn", f"Could not check TLS cert for {domain} ({error})")
                continue
            if days < CERT_WARN_DAYS:
                key = (domain, _today())
                if key in self.cert_warned:
                    continue
                self.cert_warned.add(key)
                self._report_problem(
                    "warn", f"TLS cert for {domain} expires in {days} "
                    f"day(s) — renew soon")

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
            return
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
        self.log("info", f"{pending} item(s) waiting in the upload queue — "
                 f"no queue worker online, holding for JARVIS")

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

    def _grocery_payload(self, it, store, purchase_id, item_id):
        """One vision item line -> a POST /api/groceries payload."""
        notes = f"From upload #{item_id} (FRIDAY vision)"
        extra = _clean_str(it.get("notes"), limit=200)
        if extra:
            notes += f" — {extra}"
        return {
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
        if store and total:
            tx = self.api.add_transaction({
                "merchant": store, "amount": total,
                "category": "Groceries", "date": _today(),
                "note": f"Shopping — upload #{item_id}"})
            if tx:
                purchase_id = tx.get("id")
        written, skipped = [], 0
        for it in named:
            row = self.api.add_grocery(
                self._grocery_payload(it, store, purchase_id, item_id))
            if row:
                written.append(row.get("name"))
            else:
                skipped += 1
        if not written:
            return ("needs_review",
                    f"Upload #{item_id}: identified {len(named)} grocery "
                    f"item(s) but none could be saved — needs a human "
                    f"look", [])
        parts = [f"Logged {len(written)} grocery item(s)"]
        if store:
            parts.append(f"from {store}")
        if purchase_id and total:
            parts.append(f"as a £{total:.2f} shopping trip")
        if skipped:
            parts.append(f"({skipped} item(s) could not be saved)")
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
        tx = self.api.add_transaction({
            "merchant": store, "amount": total, "category": category,
            "date": _clean_past_date(result.get("receipt_date")) or _today(),
            "note": f"Receipt — upload #{item_id}"})
        if not tx:
            return ("failed",
                    f"Upload #{item_id}: receipt read ({store} "
                    f"£{total:.2f}) but the transaction could not be "
                    f"saved", [])
        purchase_id = tx.get("id")
        written_g = []
        for it in named:
            row = self.api.add_grocery(
                self._grocery_payload(it, store, purchase_id, item_id))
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
            return ("needs_review",
                    f"Upload #{item_id}: identified as {dish} "
                    f"(confidence {result.get('confidence')}%) but no "
                    f"calorie figure is visible — needs JARVIS to add "
                    f"calories", [])
        store = _clean_str(result.get("store"))
        total = _clean_price(result.get("total_price"))
        purchase_id = None
        if store and total:
            tx = self.api.add_transaction({
                "merchant": store, "amount": total,
                "category": "Takeaway", "date": _today(),
                "note": f"Food — upload #{item_id}"})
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
            self.log("alert", f"Upload #{item_id}: analysed as {status} "
                     f"but the resolve call failed — item is stuck in "
                     f"processing")
            return True
        level = "info" if status == "done" else \
            "warn" if status == "needs_review" else "alert"
        self.log(level, f"Upload #{item_id}: {summary}")
        return True

    # -- full check --------------------------------------------------

    def run_check(self):
        """One full check round. Never raises; every failure is an event."""
        self.issues = []
        self.heartbeat("working", "Running scheduled checks…")
        for step, fn in (
            ("host services", self.check_host_services),
            ("failed units", self.check_failed_units),
            ("containers", self.check_containers),
            ("HTTP health", self.check_http),
            ("host resources", self.check_host_resources),
            ("certificates", self.check_certs),
            ("upload queue", self.check_queue),
        ):
            try:
                fn()
            except Exception as e:  # noqa: BLE001 — one bad check must
                # never kill the loop or the other checks
                self.log("warn", f"Check step '{step}' crashed ({e})")
        if self.issues:
            self.heartbeat(
                "warning",
                f"{len(self.issues)} issue(s) need attention — see activity feed",
                last_action=self.issues[-1])
        else:
            self.heartbeat("online", "All services healthy",
                           last_action="Scheduled checks passed — all services healthy")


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
          f"queue {QUEUE_SECONDS}s, ollama {OLLAMA_URL}, "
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
    if args.once:
        print(f"[{NAME}] --once: done", flush=True)
        return
    last_check = time.monotonic()
    last_queue = time.monotonic()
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
