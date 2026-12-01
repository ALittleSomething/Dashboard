#!/usr/bin/env python3
"""Gmail -> dashboard payment sync.

Searches wenuradsilva@gmail.com for payment receipts and bank transfer
emails, parses them with scripts/payment_parsers.py, dedupes against
the live dashboard AND a local state file, and logs new payments via
the dashboard API (POST /api/transactions).

SAFE BY DEFAULT: without --post it only prints what it WOULD do
(--dry-run is the default). Nothing is ever written to the live DB
from a dry run, and the state file is only updated after a real post.

Idempotency (safe to run repeatedly):
1. Gmail message ids already in the state file are skipped.
2. A candidate matching an existing dashboard transaction (same
   normalised merchant + same amount to the penny + date within 1 day
   — see payment_parsers.same_payment) is skipped, even if the state
   file was lost. This also covers payments JARVIS already logged
   from chat.
3. Self-transfers (money to Wenura himself) are NEVER posted as
   transactions — they are listed for manual POST /api/transfers.
4. Low-confidence parses (generic-receipt fallback, unverified
   senders) are reported, never auto-posted.

Gmail queries used (all scoped with after:YYYY/MM/DD):
- Uber receipts:        from:uber.com subject:receipt
- Revolut transfers:    from:no-reply@revolut.com
- Generic discovery:    subject:receipt OR subject:"payment confirmation"
  (small --max; anything it finds that no specific parser claims is
  reported, not posted, unless the sender is on VERIFIED_SENDERS)

How the API is reached (same established path as the other tooling):
- Default --via-ssh: ssh to the VPS over Tailscale
  (ubuntu@100.86.98.93, key ~/.ssh/id_ed25519, egress proxy
  ProxyCommand "nc -X connect -x hatch-egress-proxy:3130 %h %p"),
  reading DASHBOARD_API_KEY from ~/stacks/dashboard/.env ON the VPS
  and curling http://100.86.98.93:8080. No key ever lives on this VM.
- Or --api-url/--api-key (env DASHBOARD_API_URL / DASHBOARD_API_KEY)
  for a direct call, e.g. from inside the tailnet.

Usage:
    python scripts/gmail_payment_sync.py [--since-days 3] [--max 20]
    python scripts/gmail_payment_sync.py --post [--since-days 3]
    python scripts/gmail_payment_sync.py --post --via-ssh   # default
    DASHBOARD_API_URL=http://100.86.98.93:8080 DASHBOARD_API_KEY=... \
        python scripts/gmail_payment_sync.py --post --direct

Scheduling: see docs/payment-automation.md for the cron definition
(the parent creates it — this script never installs its own cron).
"""
import argparse
import base64
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from payment_parsers import parse_gmail_message, same_payment  # noqa: E402

GMAIL_CLI = "/opt/hatch/bin/hatch_gws_cli"
SSH_HOST = "ubuntu@100.86.98.93"
SSH_OPTS = ["-o", "StrictHostKeyChecking=accept-new",
            "-o", "ProxyCommand=nc -X connect -x hatch-egress-proxy:3130 %h %p",
            "-i", os.path.expanduser("~/.ssh/id_ed25519")]
DASHBOARD_URL = "http://100.86.98.93:8080"
DEFAULT_STATE = os.path.join(HERE, ".gmail_payment_sync_state.json")

# Senders whose receipts may be auto-posted on a HIGH-confidence parse.
# Uber + Revolut are grounded in real mail (30 Nov 2026). Anything else
# stays report-only until one real example is captured as a fixture.
VERIFIED_SENDERS = ("uber.com", "revolut.com")

QUERIES = [
    ("uber", "from:uber.com subject:receipt after:{after}"),
    ("revolut", "from:no-reply@revolut.com after:{after}"),
    ("generic", "(subject:receipt OR subject:\"payment confirmation\") "
                "after:{after}"),
]


# ---------------------------------------------------------------- Gmail

def run_gmail(args):
    """Run hatch_gws_cli gmail <args>; return parsed JSON (or None)."""
    cmd = [GMAIL_CLI, "gmail"] + args
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        print("Gmail CLI failed: %s" % e, file=sys.stderr)
        return None
    if out.returncode != 0:
        print("Gmail CLI error: %s" % out.stderr.strip()[:300],
              file=sys.stderr)
        return None
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        print("Gmail CLI returned non-JSON output", file=sys.stderr)
        return None


def search_gmail(after, max_results):
    """Run each query; return {gmail_id: triage-row} (deduped by id)."""
    found = {}
    for _name, template in QUERIES:
        data = run_gmail(["+triage", "--query",
                          template.format(after=after),
                          "--max", str(max_results), "--format", "json"])
        if not data:
            continue
        for msg in data.get("messages", []):
            found.setdefault(msg["id"], msg)
    return found


def read_gmail(ids):
    """Read full bodies for up to 20 ids in one call; return {id: msg}."""
    if not ids:
        return {}
    args = ["+read", "--headers", "--format", "json"]
    for mid in ids[:20]:
        args += ["--id", mid]
    data = run_gmail(args)
    if not data:
        return {}
    return {m["id"]: m for m in data.get("messages", [])}


def message_date(msg):
    """YYYY-MM-DD of the message, from its sent timestamp."""
    sent = (msg.get("message_sent_at") or {}).get("user_local") or ""
    if sent:
        return sent[:10]
    raw = msg.get("date") or ""
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S"):
        try:
            return datetime.strptime(raw[:31], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return date.today().strftime("%Y-%m-%d")


def parse_candidates(triage, bodies):
    """Parse every triaged message; return (payments, unparsed_ids)."""
    payments, unparsed = [], []
    for mid, row in triage.items():
        full = bodies.get(mid, row)
        sender = (full.get("from") or {})
        if isinstance(sender, dict):
            email = sender.get("email", "")
            name = sender.get("name", "")
        else:
            email, name = str(sender), ""
        parsed = parse_gmail_message(
            email, name, full.get("subject", ""),
            full.get("body_text", "") or "",
            message_date(full), mid)
        if parsed is None:
            unparsed.append(mid)
        else:
            payments.append(parsed)
    return payments, unparsed


# ---------------------------------------------------------------- dashboard API

class DashboardAPI:
    """Minimal API client: direct HTTP, or curl-over-SSH (default)."""

    def __init__(self, via_ssh=True, api_url=None, api_key=None):
        self.via_ssh = via_ssh
        self.api_url = (api_url or os.environ.get("DASHBOARD_API_URL")
                        or DASHBOARD_URL).rstrip("/")
        self.api_key = api_key or os.environ.get("DASHBOARD_API_KEY", "")

    def _ssh_curl(self, method, path, payload=None):
        """Run curl on the VPS; the key is read from the VPS .env there,
        so no secret crosses to this VM. Payload goes base64-encoded."""
        remote = (
            "KEY=$(grep '^DASHBOARD_API_KEY=' ~/stacks/dashboard/.env"
            " | cut -d= -f2-); "
        )
        if payload is None:
            remote += ("curl -s -X %s 'http://100.86.98.93:8080%s' "
                       "-H \"X-Api-Key: $KEY\"" % (method, path))
        else:
            b64 = base64.b64encode(
                json.dumps(payload).encode()).decode()
            remote += ("echo %s | base64 -d | curl -s -X %s "
                       "'http://100.86.98.93:8080%s' "
                       "-H \"X-Api-Key: $KEY\" "
                       "-H 'Content-Type: application/json' -d @-"
                       % (b64, method, path))
        out = subprocess.run(["ssh"] + SSH_OPTS + [SSH_HOST, remote],
                             capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            raise RuntimeError("ssh to VPS failed: %s"
                               % out.stderr.strip()[:200])
        try:
            return json.loads(out.stdout)
        except json.JSONDecodeError:
            raise RuntimeError("API returned non-JSON: %s"
                               % out.stdout[:200])

    def _direct(self, method, path, payload=None):
        import urllib.request
        req = urllib.request.Request(
            self.api_url + path, method=method,
            data=json.dumps(payload).encode() if payload is not None
            else None,
            headers={"X-Api-Key": self.api_key,
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)

    def call(self, method, path, payload=None):
        if self.via_ssh:
            return self._ssh_curl(method, path, payload)
        return self._direct(method, path, payload)

    def list_transactions(self, month):
        return self.call("GET", "/api/transactions?month=%s" % month)

    def list_accounts(self):
        return self.call("GET", "/api/accounts")

    def post_transaction(self, payment, account_id=None):
        payload = {
            "merchant": payment["merchant"],
            "amount": payment["amount"],
            "date": payment["tx_date"],
            "category": payment["category"],
            "account": payment.get("account"),
            "note": payment.get("note"),
            "payment_method": payment.get("payment_method"),
            "payment_path": payment.get("payment_path"),
            "reward_rate": payment.get("reward_rate"),
        }
        if account_id is not None:
            payload["account_id"] = account_id
        return self.call("POST", "/api/transactions", payload)


# ---------------------------------------------------------------- dedupe / decide

def load_state(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {"processed_ids": [], "posted_keys": [], "last_run": None}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def decide_actions(candidates, existing_transactions, state):
    """Pure decision step (testable without Gmail or the API).

    Returns dict with:
      to_post: high-confidence transactions not seen before
      skipped_seen: matched an existing dashboard transaction
      skipped_state: Gmail id already processed
      self_transfers: kind == self_transfer (never posted)
      ignored: kind == ignore
      needs_review: low-confidence parses (reported, never posted)
    """
    out = {"to_post": [], "skipped_seen": [], "skipped_state": [],
           "self_transfers": [], "ignored": [], "needs_review": []}
    seen_ids = set(state.get("processed_ids", []))
    for p in candidates:
        if p.get("source_id") in seen_ids:
            out["skipped_state"].append(p)
            continue
        if p.get("kind") == "self_transfer":
            out["self_transfers"].append(p)
            continue
        if p.get("kind") == "ignore":
            out["ignored"].append(p)
            continue
        if p.get("confidence") != "high":
            out["needs_review"].append(p)
            continue
        if any(same_payment(p, tx) for tx in existing_transactions):
            out["skipped_seen"].append(p)
            continue
        out["to_post"].append(p)
    return out


# Source labels never match the dashboard account names exactly
# ("Revolut" the app vs "Revolut Main" the pot), so resolve through
# aliases. Only unambiguous mappings live here: the money for a
# Revolut or Zilch payment ultimately leaves Revolut Main (Zilch
# charges PayPal+, which he tops up from Main), HSBC/Monzo/PayPal
# are his only accounts of that name. Anything ambiguous — Uber
# Money, Curve, Aqua — stays unresolved and is held for review
# rather than guessed.
ACCOUNT_ALIASES = {
    "revolut": "Revolut Main",
    "revolut metal": "Revolut Main",
    "zilch": "Revolut Main",
    "hsbc": "HSBC Advance",
    "monzo": "Monzo",
    "paypal": "PayPal",
}


def resolve_account_id(payment, accounts):
    """Map the account the SOURCE names to a dashboard account id, so
    the balance is deducted from the right pot. Exact name first,
    then the alias map above. Returns None when the source names no
    account or it does not resolve — the caller must then hold the
    payment for review (no spending without an account), never post
    it account-less and never guess a pot."""
    name = (payment.get("account") or "").strip()
    if not name:
        return None
    by_name = {a.get("name", "").lower(): a["id"] for a in accounts}
    key = name.lower()
    if key in by_name:
        return by_name[key]
    target = ACCOUNT_ALIASES.get(key)
    if target and target.lower() in by_name:
        return by_name[target.lower()]
    return None


def split_postable(to_post, accounts):
    """No spending without an account: money-out payments whose
    account cannot be resolved are held for review instead of
    posting. £0 payments (e.g. promo train tickets) move no money,
    so they post as-is."""
    postable, held = [], []
    for p in to_post:
        if (p.get("amount") or 0) > 0 and \
                resolve_account_id(p, accounts) is None:
            p = dict(p)
            p["note"] = ((p.get("note") or "") + " [no account found]"
                         ).strip()
            held.append(p)
        else:
            postable.append(p)
    return postable, held


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since-days", type=int, default=3,
                    help="how far back to search Gmail (default 3)")
    ap.add_argument("--max", type=int, default=20,
                    help="max results per Gmail query (default 20)")
    ap.add_argument("--post", action="store_true",
                    help="actually post to the dashboard (default: dry run)")
    ap.add_argument("--direct", action="store_true",
                    help="call the API directly instead of via SSH")
    ap.add_argument("--state", default=DEFAULT_STATE,
                    help="state file (default scripts/.gmail_payment_sync_state.json)")
    args = ap.parse_args(argv)

    after = (date.today() - timedelta(days=args.since_days)
             ).strftime("%Y/%m/%d")
    print("Gmail payment sync — since %s (%s)"
          % (after, "POST" if args.post else "DRY RUN"))
    triage = search_gmail(after, args.max)
    print("triaged %d messages" % len(triage))
    bodies = read_gmail(list(triage))
    candidates, unparsed = parse_candidates(triage, bodies)
    print("parsed %d payment candidates, %d unparsed"
          % (len(candidates), len(unparsed)))

    # Existing transactions for the months the window touches, for
    # the live dedupe check.
    months = sorted({(date.today() - timedelta(days=d)
                      ).strftime("%Y-%m")
                     for d in range(0, args.since_days + 1)})
    api = DashboardAPI(via_ssh=not args.direct)
    existing = []
    try:
        for m in months:
            existing += api.list_transactions(m)
        accounts = api.list_accounts()
    except Exception as e:
        print("API read failed (%s) — aborting, nothing posted."
              % e, file=sys.stderr)
        return 1
    # Normalise existing rows to the parser's shape for same_payment.
    existing_norm = [{"merchant": t.get("merchant"),
                      "amount": t.get("amount"),
                      "tx_date": t.get("tx_date")} for t in existing]

    state = load_state(args.state)
    actions = decide_actions(candidates, existing_norm, state)

    # No spending without an account: hold unresolvable money-out
    # payments for review instead of posting them account-less.
    actions["to_post"], held = split_postable(actions["to_post"],
                                              accounts)
    actions["needs_review"].extend(held)

    for p in actions["to_post"]:
        aid = resolve_account_id(p, accounts)
        print("  POST  £%.2f %-22s %s [%s] account_id=%s"
              % (p["amount"], p["merchant"][:22], p["tx_date"],
                 p["category"], aid))
    for p in actions["skipped_seen"]:
        print("  SKIP (already in dashboard) £%.2f %s %s"
              % (p["amount"], p["merchant"], p["tx_date"]))
    for p in actions["skipped_state"]:
        print("  SKIP (already processed) %s" % p["source_id"])
    for p in actions["self_transfers"]:
        print("  SELF-TRANSFER (log via /api/transfers, not posted) "
              "£%.2f -> %s %s"
              % (p["amount"], p["merchant"], p["tx_date"]))
    for p in actions["needs_review"]:
        print("  REVIEW (low confidence, not posted) £%.2f %s %s — %s"
              % (p["amount"], p["merchant"], p["tx_date"],
                 (p.get("note") or "")[:100]))
    for p in actions["ignored"]:
        print("  IGNORE %s" % (p.get("note") or "")[:100])
    if unparsed:
        print("  %d messages matched the queries but parsed as no payment "
              "(marketing etc.)" % len(unparsed))

    if not args.post:
        print("Dry run — nothing posted, state untouched. "
              "Re-run with --post to log the %d new payment(s)."
              % len(actions["to_post"]))
        return 0

    posted = 0
    for p in actions["to_post"]:
        aid = resolve_account_id(p, accounts)
        try:
            row = api.post_transaction(p, account_id=aid)
        except Exception as e:
            print("  FAILED to post %s: %s" % (p["merchant"], e),
                  file=sys.stderr)
            continue
        posted += 1
        state.setdefault("processed_ids", []).append(p["source_id"])
        print("  posted id=%s £%.2f %s"
              % (row.get("id"), p["amount"], p["merchant"]))
    # Mark everything we looked at as processed so re-runs stay quiet.
    for p in (candidates):
        if p["source_id"] not in state.setdefault("processed_ids", []):
            state["processed_ids"].append(p["source_id"])
    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    save_state(args.state, state)
    print("Posted %d transaction(s); state saved to %s"
          % (posted, args.state))
    return 0


if __name__ == "__main__":
    sys.exit(main())
