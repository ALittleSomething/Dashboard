#!/usr/bin/env python3
"""Add one transaction to the dashboard via the API, in one command.

Same established path as scripts/gmail_payment_sync.py: by default it
SSHs to the VPS over Tailscale (ubuntu@100.86.98.93, key
~/.ssh/id_ed25519, egress proxy), reads DASHBOARD_API_KEY from
~/stacks/dashboard/.env ON the VPS, and curls
http://100.86.98.93:8080. No key ever lives on this VM.

SAFE BY DEFAULT: without --post it only prints the payload it WOULD
send (dry run). Nothing is ever written to the live DB from a dry run.

Usage:
    python scripts/add_transaction.py "SpiceMarket" 5.00 --post
    python scripts/add_transaction.py "Uber" 0.00 --date 2026-12-01 \\
        --category Transport --account-id 4 --card Zilch \\
        --path "Zilch -> PayPal+ -> Revolut Savings" --reward-rate 2 --post
    python scripts/add_transaction.py "Test" 1.00   # dry run, prints payload
    python scripts/add_transaction.py --accounts    # list accounts (id, name, balance)

    DASHBOARD_API_URL=http://100.86.98.93:8080 DASHBOARD_API_KEY=<key> \\
        python scripts/add_transaction.py "Shop" 3.50 --direct --post
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime

SSH_HOST = "ubuntu@100.86.98.93"
SSH_OPTS = ["-o", "StrictHostKeyChecking=accept-new",
            "-o", "ProxyCommand=nc -X connect -x hatch-egress-proxy:3130 %h %p",
            "-i", os.path.expanduser("~/.ssh/id_ed25519")]
DASHBOARD_URL = "http://100.86.98.93:8080"


def api_via_ssh(method, path, payload=None):
    """Call the dashboard API through SSH + curl on the VPS.

    Returns (status_code, parsed_json_or_None). The key is read from
    the VPS .env inside the remote command — it never crosses to here.
    """
    inner = (
        "KEY=$(grep DASHBOARD_API_KEY ~/stacks/dashboard/.env | cut -d= -f2); "
        f"curl -s -w '\\n%{{http_code}}' -X {method} "
        f"-H \"X-Api-Key: $KEY\" -H 'Content-Type: application/json' "
        + (f"-d '{json.dumps(payload)}' " if payload is not None else "")
        + f"{DASHBOARD_URL}{path}"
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
        print(f"API returned non-JSON: {body[:300]}", file=sys.stderr)
        return None, None


def api_direct(method, path, payload=None):
    """Call the dashboard API directly (needs DASHBOARD_API_URL +
    DASHBOARD_API_KEY in the environment)."""
    import urllib.request
    url = os.environ.get("DASHBOARD_API_URL", DASHBOARD_URL) + path
    key = os.environ.get("DASHBOARD_API_KEY", "")
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"X-Api-Key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except json.JSONDecodeError:
            return e.code, None
    except (OSError, ValueError) as e:
        print(f"API call failed: {e}", file=sys.stderr)
        return None, None


def main():
    ap = argparse.ArgumentParser(description="Add a transaction via the dashboard API")
    ap.add_argument("merchant", nargs="?", help="merchant / description")
    ap.add_argument("amount", nargs="?", type=float, help="amount in £")
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"),
                    help="transaction date YYYY-MM-DD (default: today)")
    ap.add_argument("--category", default="Other", help="category (default: Other)")
    ap.add_argument("--account", default=None, help="text account label")
    ap.add_argument("--account-id", type=int, default=None,
                    help="funding account id (deducts from its balance; see --accounts)")
    ap.add_argument("--card", default=None, dest="payment_method",
                    help="card tapped, e.g. Zilch")
    ap.add_argument("--path", default=None, dest="payment_path",
                    help="full route, e.g. 'Zilch -> PayPal+ -> Revolut Savings'")
    ap.add_argument("--reward-rate", type=float, default=None,
                    help="cashback %% that applied, e.g. 2")
    ap.add_argument("--note", default=None, help="note")
    ap.add_argument("--accounts", action="store_true",
                    help="list accounts (id, name, balance) and exit")
    ap.add_argument("--post", action="store_true",
                    help="actually send it (default is a dry run)")
    ap.add_argument("--direct", action="store_true",
                    help="call the API directly instead of via SSH "
                         "(needs DASHBOARD_API_URL + DASHBOARD_API_KEY)")
    args = ap.parse_args()
    call = api_direct if args.direct else api_via_ssh

    if args.accounts:
        status, data = call("GET", "/api/accounts")
        if status != 200 or not isinstance(data, list):
            print(f"could not list accounts (HTTP {status})", file=sys.stderr)
            return 1
        for a in data:
            print(f"{a['id']:>3}  {a['name']:<28} £{a['balance']:>10.2f}  {a['type']}")
        return 0

    if args.merchant is None or args.amount is None:
        ap.error("merchant and amount are required (or use --accounts)")
    if args.reward_rate is not None and args.reward_rate < 0:
        ap.error("reward rate cannot be negative")
    try:
        datetime.strptime(args.date, "%Y-%m-%d")
    except ValueError:
        ap.error("date must be YYYY-MM-DD")

    payload = {
        "merchant": args.merchant,
        "amount": args.amount,
        "date": args.date,
        "category": args.category,
        "account": args.account,
        "account_id": args.account_id,
        "payment_method": args.payment_method,
        "payment_path": args.payment_path,
        "reward_rate": args.reward_rate,
        "note": args.note,
    }
    payload = {k: v for k, v in payload.items() if v is not None}

    if not args.post:
        print("DRY RUN — nothing sent. Add --post to send it.")
        print(json.dumps(payload, indent=2))
        return 0
    status, data = call("POST", "/api/transactions", payload)
    if status == 201:
        print(f"added transaction id {data.get('id')}: "
              f"{data.get('merchant')} £{data.get('amount'):.2f} "
              f"on {data.get('tx_date')}")
        return 0
    print(f"failed (HTTP {status}): {data}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
