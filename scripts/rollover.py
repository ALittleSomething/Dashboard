#!/usr/bin/env python3
"""Daily auto-rollover: move each budget's unspent for a completed day
into its rollover pot.

Calls POST /api/budgets/rollover (default day: yesterday). Idempotent
by date — re-running for the same day moves nothing twice, because
the server subtracts what already moved for that budget and day. A
pot that is short never fails silently: the server allows the
transfer and returns a warning, and a transfer that cannot be made
at all is reported with its reason so the next run retries it.

Same established path as scripts/add_transaction.py: by default it
SSHs to the VPS over Tailscale (ubuntu@100.86.98.93, key
~/.ssh/id_ed25519, egress proxy), reads DASHBOARD_API_KEY from
~/stacks/dashboard/.env ON the VPS, and curls
http://100.86.98.93:8080. No key ever lives on this VM.

Usage:
    python scripts/rollover.py                  # roll yesterday
    python scripts/rollover.py --day 2026-12-01
    DASHBOARD_API_URL=http://100.86.98.93:8080 DASHBOARD_API_KEY=<key> \
        python scripts/rollover.py --direct

Scheduling (the parent creates the cron — this script never installs
its own): run once a day after midnight, before he wakes, e.g. 00:30
Europe/London. The endpoint defaults to yesterday, so a 00:30 run
rolls the day that just ended.
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta

SSH_HOST = "ubuntu@100.86.98.93"
SSH_OPTS = ["-o", "StrictHostKeyChecking=accept-new",
            "-o", "ProxyCommand=nc -X connect -x hatch-egress-proxy:3130 %h %p",
            "-i", os.path.expanduser("~/.ssh/id_ed25519")]
DASHBOARD_URL = "http://100.86.98.93:8080"


def api_via_ssh(payload):
    """POST /api/budgets/rollover through SSH + curl on the VPS.

    Returns (status_code, parsed_json_or_None). The key is read from
    the VPS .env inside the remote command — it never crosses to here.
    """
    inner = (
        "KEY=$(grep DASHBOARD_API_KEY ~/stacks/dashboard/.env | cut -d= -f2); "
        f"curl -s -w '\\n%{{http_code}}' -X POST "
        f"-H \"X-Api-Key: $KEY\" -H 'Content-Type: application/json' "
        + (f"-d '{json.dumps(payload)}' " if payload else "")
        + f"{DASHBOARD_URL}/api/budgets/rollover"
    )
    try:
        out = subprocess.run(["ssh"] + SSH_OPTS + [SSH_HOST, inner],
                             capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"SSH failed: {e}", file=sys.stderr)
        return None, None
    if out.returncode != 0:
        print(f"SSH error: {out.stderr.strip()[:300]}", file=sys.stderr)
        return None, None
    body, _, status = out.stdout.rpartition("\n")
    try:
        return int(status), json.loads(body) if body.strip() else None
    except (ValueError, json.JSONDecodeError):
        print(f"Bad API response: {body[:300]}", file=sys.stderr)
        return None, None


def api_direct(payload):
    """POST /api/budgets/rollover directly (inside the tailnet)."""
    import urllib.request
    url = os.environ.get("DASHBOARD_API_URL", DASHBOARD_URL)
    key = os.environ.get("DASHBOARD_API_KEY", "")
    req = urllib.request.Request(
        url + "/api/budgets/rollover",
        data=json.dumps(payload).encode(),
        headers={"X-Api-Key": key, "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except Exception as e:
        print(f"API call failed: {e}", file=sys.stderr)
        return None, None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", default=None,
                        help="day to roll, YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--direct", action="store_true",
                        help="call the API directly instead of via SSH "
                        "(needs DASHBOARD_API_URL / DASHBOARD_API_KEY)")
    args = parser.parse_args()
    day = args.day or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    payload = {"day": day}
    if args.direct:
        status, data = api_direct(payload)
    else:
        status, data = api_via_ssh(payload)
    if status != 200 or not isinstance(data, dict):
        print(f"Rollover failed (HTTP {status})", file=sys.stderr)
        return 1
    print(f"Rollover {data.get('day')}:")
    problems = 0
    for r in data.get("results", []):
        if r.get("transfer_id"):
            line = (f"  {r['budget']}: moved £{r['amount']:.2f} "
                    f"(transfer {r['transfer_id']})")
            if r.get("warning"):
                line += f" — WARNING: {r['warning']}"
                problems += 1
            print(line)
        else:
            print(f"  {r['budget']}: skipped — {r.get('skipped_reason')}")
            if r.get("skipped_reason") not in (
                    "nothing left to move for this day",):
                problems += 1
    if not data.get("results"):
        print("  (no budgets with a rollover account)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
