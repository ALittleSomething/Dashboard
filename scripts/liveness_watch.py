#!/usr/bin/env python3
"""Liveness watch (roadmap item 11) + weekly balance-reconciliation
check (roadmap item 7).

Reads only — never writes anything to the dashboard or the VPS.

What it checks (default mode):
  1. the dashboard login page answers (HTTP 200 on the VPS), and
  2. FRIDAY's `last_seen` in the agent roster is no more than
     STALE_MINUTES old (she heartbeats every 60 s, so 10 min stale
     means she is down).

With --reconcile it instead calls GET /api/accounts/reconcile and
alerts when any account's stored balance differs from the balance
derived from its history.

Silent (exit 0) when healthy; prints an ALERT line and exits 1 when
something is wrong, so the cron's failure reporting fires. The API
key is read from ~/stacks/dashboard/.env ON the VPS, via SSH —
no secret ever lives on this VM (same pattern as
scripts/gmail_payment_sync.py).

Run: python3 scripts/liveness_watch.py [--reconcile] [--verbose]
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SSH_HOST = "ubuntu@100.86.98.93"
SSH_OPTS = ["-o", "StrictHostKeyChecking=accept-new",
            "-o", "ProxyCommand=nc -X connect -x hatch-egress-proxy:3130 %h %p",
            "-i", os.path.expanduser("~/.ssh/id_ed25519")]
DASHBOARD_URL = "http://100.86.98.93:8080"

STALE_MINUTES = 10


def _ssh(remote, timeout=60):
    """Run a shell snippet on the VPS; return its stdout."""
    out = subprocess.run(["ssh"] + SSH_OPTS + [SSH_HOST, remote],
                         capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError("ssh to VPS failed: %s"
                           % out.stderr.strip()[:200])
    return out.stdout


def _api_get(path):
    """GET a key-auth API path via curl on the VPS; return parsed JSON."""
    remote = (
        "KEY=$(grep '^DASHBOARD_API_KEY=' ~/stacks/dashboard/.env "
        "| cut -d= -f2-); "
        "curl -s '%s%s' -H \"X-Api-Key: $KEY\"" % (DASHBOARD_URL, path)
    )
    return json.loads(_ssh(remote))


def _login_status():
    """HTTP status of the dashboard login page, fetched on the VPS."""
    # NB: this string IS %-formatted below, so the curl %{...} verb
    # needs %% here to survive as a literal %.
    remote = ("curl -s -o /dev/null -w '%%{http_code}' "
              "'%s/login'" % DASHBOARD_URL)
    return _ssh(remote).strip()


def _parse_seen(value):
    """Parse an agents.last_seen value (naive UTC 'YYYY-MM-DD HH:MM:SS'
    or ISO) into an aware UTC datetime; None when unparseable."""
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(str(value), fmt).replace(
                tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(str(value)).astimezone(timezone.utc)
    except ValueError:
        return None


def check_liveness(verbose=False):
    """Returns (ok, message). ok=False means the caller should alert."""
    try:
        status = _login_status()
    except Exception as exc:  # noqa: BLE001 — any failure is an alert
        return False, ("ALERT: liveness watch — dashboard login page "
                       "unreachable (%s)" % exc)
    if status != "200":
        return False, ("ALERT: liveness watch — dashboard login page "
                       "returned HTTP %s (expected 200)" % status)
    try:
        agents = _api_get("/api/agents")
    except Exception as exc:  # noqa: BLE001
        return False, ("ALERT: liveness watch — /api/agents unreadable "
                       "(%s)" % exc)
    friday = next((a for a in agents if a.get("name") == "FRIDAY"), None)
    if friday is None:
        return False, ("ALERT: liveness watch — FRIDAY missing from the "
                       "agent roster")
    seen = _parse_seen(friday.get("last_seen"))
    if seen is None:
        return False, ("ALERT: liveness watch — FRIDAY has no parseable "
                       "last_seen (%r)" % friday.get("last_seen"))
    age_min = (datetime.now(timezone.utc) - seen).total_seconds() / 60.0
    if age_min > STALE_MINUTES:
        return False, ("ALERT: liveness watch — FRIDAY last_seen is "
                       "%.1f min stale (last seen %s, threshold %d min)"
                       % (age_min, friday.get("last_seen"), STALE_MINUTES))
    if verbose:
        print("OK: dashboard login %s, FRIDAY last seen %.1f min ago"
              % (status, age_min))
    return True, ""


def check_reconcile(verbose=False):
    """Returns (ok, message). ok=False means the caller should alert."""
    try:
        rec = _api_get("/api/accounts/reconcile")
    except Exception as exc:  # noqa: BLE001
        return False, ("ALERT: reconciliation check — /api/accounts/"
                       "reconcile unreadable (%s)" % exc)
    drifted = rec.get("drifted", 0)
    total = rec.get("total_difference", 0)
    if drifted:
        bad = [(a["name"], a["difference"]) for a in rec.get("accounts", [])
               if a.get("difference")]
        return False, ("ALERT: reconciliation check — %d account(s) "
                       "drifted, total difference %s: %s"
                       % (drifted, total, bad))
    if verbose:
        print("OK: all accounts reconcile (drifted 0, total 0)")
    return True, ""


def main(argv):
    reconcile = "--reconcile" in argv
    verbose = "--verbose" in argv
    ok, msg = check_reconcile(verbose) if reconcile \
        else check_liveness(verbose)
    if not ok:
        print(msg, file=sys.stderr)
        print(msg)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
