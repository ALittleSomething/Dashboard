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

Reliability (roadmap item 5, 1 Dec 2026):
- Gmail CLI calls retry transient failures (rate limit / 429 /
  connector errors / timeouts) with exponential backoff: 3 attempts,
  sleeping 30s then 60s between attempts (90s of sleep per call).
  The CLI timeout is 60s, so one call costs at most 3*60s + 90s =
  270s wall; a full run makes at most 4 CLI calls (3 searches + 1
  read), so the worst case is ~18 min — inside the 30-min cron
  interval, so a bad run can never overlap the next one. Transient
  failures normally return in seconds (no timeout), so a real
  rate-limit retry costs ~90s, not minutes. After the retries are
  exhausted the run FAILS LOUDLY (exit non-zero + ALERT line) — it
  never returns an empty success.
- The search window starts at the persisted `last_successful_run`
  (state file), widening adaptively past the --since-days backstop
  when the last success is older than that, so a Gmail outage longer
  than the window cannot silently lose receipts. Lookback is capped
  at 30 days (MAX_LOOKBACK_DAYS); hitting the cap is reported.
  `last_successful_run` advances ONLY on a successful --post run
  (Gmail search + read both succeeded and the posting phase
  completed). A dry run never touches the state file, and a failed
  run never advances it — so the next run re-searches from the last
  time Gmail actually answered.
- A failed Gmail run prints an ALERT line (stderr) naming the reason
  and the uncovered window, and exits non-zero so cron failure
  reporting fires. A successful run that finds nothing new stays
  silent (exit 0, no ALERT). If any query fails, the whole run
  fails — partial results are never posted as if complete.
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from payment_parsers import (  # noqa: E402
    ACCOUNT_ALIASES, parse_gmail_message, same_payment)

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

# --- Gmail reliability (roadmap item 5) -------------------------------
# Retry: 3 attempts, 30s then 60s backoff (90s sleep per call max).
# CLI timeout 60s -> worst case per call 3*60 + 90 = 270s; a full run
# makes <= 4 CLI calls, so worst ~18 min < the 30-min cron interval.
MAX_GMAIL_ATTEMPTS = 3
GMAIL_RETRY_DELAYS_SECONDS = (30, 60)
GMAIL_CLI_TIMEOUT_SECONDS = 60
# Never search further back than this, however old last_successful_run
# is; hitting the cap is reported, never silent.
MAX_LOOKBACK_DAYS = 30

# Substrings (lower-cased) marking a Gmail failure as transient and
# therefore worth retrying. A failure matching none of these is
# treated as permanent (bad auth, bad query, ...) and fails at once.
_TRANSIENT_MARKERS = (
    "429", "rate limit", "rate_limit", "rate-limit", "rate-limited",
    "connector_rate_limited", "too many requests", "temporarily",
    "timeout", "timed out", "connection reset", "connection refused",
    "connection error", "service unavailable", "try again",
    "deadline exceeded", "unavailable", "502", "503", "504",
)


class GmailSyncError(Exception):
    """A Gmail CLI call failed. `transient` says whether a retry
    could help; callers treat ANY GmailSyncError as a failed run."""

    def __init__(self, message, transient=False):
        super().__init__(message)
        self.message = message
        self.transient = transient


def _is_transient(text):
    """True when failure text looks like a rate limit / outage /
    timeout — the kind a retry can outlast."""
    low = (text or "").lower()
    return any(m in low for m in _TRANSIENT_MARKERS)


def _run_gmail_once(args):
    """One Gmail CLI invocation; returns parsed JSON or raises
    GmailSyncError (transient=True when a retry could help)."""
    cmd = [GMAIL_CLI, "gmail"] + args
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=GMAIL_CLI_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as e:
        raise GmailSyncError("Gmail CLI timed out after %ss: %s"
                             % (GMAIL_CLI_TIMEOUT_SECONDS, e),
                             transient=True)
    except OSError as e:
        raise GmailSyncError("Gmail CLI could not run: %s" % e,
                             transient=True)
    if out.returncode != 0:
        err = out.stderr.strip()[:300]
        raise GmailSyncError("Gmail CLI error: %s" % err,
                             transient=_is_transient(err))
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        raise GmailSyncError(
            "Gmail CLI returned non-JSON output: %s"
            % out.stdout[:200], transient=True)


def run_gmail(args, sleep=time.sleep):
    """Run hatch_gws_cli gmail <args> with retry on transient
    failures; return parsed JSON. Raises GmailSyncError when the
    call fails permanently, or after MAX_GMAIL_ATTEMPTS transient
    failures. NEVER returns None / an empty success for a failure —
    callers treat a raise as a failed run (see main). `sleep` is
    injectable so tests can assert the backoff without waiting."""
    last_error = None
    for attempt in range(1, MAX_GMAIL_ATTEMPTS + 1):
        try:
            return _run_gmail_once(args)
        except GmailSyncError as e:
            last_error = e
            if not e.transient or attempt == MAX_GMAIL_ATTEMPTS:
                raise
            delay = GMAIL_RETRY_DELAYS_SECONDS[attempt - 1]
            print("Gmail CLI transient failure (attempt %d/%d): %s — "
                  "retrying in %ss"
                  % (attempt, MAX_GMAIL_ATTEMPTS, e.message, delay),
                  file=sys.stderr)
            sleep(delay)
    raise last_error  # pragma: no cover - loop always raises/returns


def search_gmail(after, max_results):
    """Run each query; return {gmail_id: triage-row} (deduped by id).

    Raises GmailSyncError if ANY query fails (after retries). A
    partial result is never returned: a run that searched only some
    queries must fail as a whole, not post as if it saw everything.
    """
    found = {}
    for _name, template in QUERIES:
        data = run_gmail(["+triage", "--query",
                          template.format(after=after),
                          "--max", str(max_results), "--format", "json"])
        for msg in data.get("messages", []):
            found.setdefault(msg["id"], msg)
    return found


def read_gmail(ids):
    """Read full bodies for up to 20 ids in one call; return {id: msg}.

    Raises GmailSyncError on failure (after retries) — a run that
    could not read the bodies it triaged must fail, not parse
    triage rows as if they were complete.
    """
    if not ids:
        return {}
    args = ["+read", "--headers", "--format", "json"]
    for mid in ids[:20]:
        args += ["--id", mid]
    data = run_gmail(args)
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

    def list_categories(self, kind="transaction"):
        """Categories of one kind (GET /api/categories?kind=...)."""
        return self.call("GET", "/api/categories?kind=%s" % kind)

    def resolve_shop(self, merchant):
        """Resolve merchant text to a shop via the API (GET
        /api/shops/resolve — the shop_aliases table, then shop names;
        audit C2/B18). Returns {"shop_id", "match", "suggestion"} or
        None when the API is unreachable. shop_id None = no match:
        the caller posts without shop_id, never inventing a shop."""
        if not merchant:
            return None
        import urllib.parse
        return self.call(
            "GET", "/api/shops/resolve?merchant="
            + urllib.parse.quote(str(merchant), safe=""))

    def post_transaction(self, payment, account_id=None, shop_id=None,
                         category_id=None):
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
        if shop_id is not None:
            payload["shop_id"] = shop_id
        if category_id is not None:
            payload["category_id"] = category_id
        return self.call("POST", "/api/transactions", payload)


# ---------------------------------------------------------------- dedupe / decide

def load_state(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    else:
        state = {"processed_ids": [], "posted_keys": [], "last_run": None}
    # last_successful_run is the window anchor (item 5b). Older state
    # files only have last_run — that was written after a successful
    # --post run, so it means the same thing; adopt it, don't lose it.
    state.setdefault("last_successful_run", state.get("last_run"))
    state.setdefault("processed_ids", [])
    return state


def get_last_successful_run(state):
    """datetime of the last successful run, or None. Prefers
    last_successful_run; falls back to the legacy last_run key so
    state files written before item 5 still anchor the window.
    An unparseable value is ignored (falls back to --since-days)."""
    raw = state.get("last_successful_run") or state.get("last_run")
    if not raw or not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def search_window(state, since_days, today=None):
    """Work out the Gmail `after:` date for this run.

    Returns (after_str, window_start_date, capped): after_str is
    "YYYY/MM/DD" for the Gmail query; window_start_date is the
    calendar date it covers from; capped is True when the 30-day
    lookback cap cut the window short.

    The window NEVER shrinks past unsearched time: it starts at the
    earlier of (last_successful_run's date, today - since_days) —
    so an old last success widens the window adaptively, and a
    recent one never narrows it below the --since-days backstop
    (re-scanning a few already-processed days is cheap; dedupe by
    state file + live DB makes it safe). The `after:` date is the
    last-successful-run's own date, not the day after, so receipts
    that arrived later on that same day are still caught.
    """
    today = today or date.today()
    backstop = today - timedelta(days=since_days)
    start = backstop
    last_ok = get_last_successful_run(state)
    if last_ok is not None and last_ok.date() < backstop:
        start = last_ok.date()
    capped = False
    earliest = today - timedelta(days=MAX_LOOKBACK_DAYS)
    if start < earliest:
        start, capped = earliest, True
    return start.strftime("%Y/%m/%d"), start, capped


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
# The alias map lives in payment_parsers (ACCOUNT_ALIASES) and is
# imported above — the sync and FRIDAY's client share the one map,
# so a label resolves the same way everywhere. Only unambiguous
# mappings live there: the money for a Revolut or Zilch payment
# ultimately leaves Revolut Main (Zilch charges PayPal+, which he
# tops up from Main), HSBC/Monzo/PayPal are his only accounts of
# that name. Anything ambiguous — Uber Money, Curve, Aqua — stays
# unresolved and is held for review rather than guessed.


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


def resolve_category_id(payment, categories):
    """Map the payment's text category to a dashboard category id, so
    the transaction links the real category row (audit B20). Exact
    name match (case-insensitive) among transaction-kind categories.
    Returns None when the list is unavailable or the name doesn't
    match — the caller then posts the text category and lets the
    server resolve it, never inventing an id."""
    name = (payment.get("category") or "").strip().lower()
    if not name or not categories:
        return None
    for c in categories:
        if not isinstance(c, dict):
            continue
        if (c.get("name", "").strip().lower() == name
                and (c.get("kind") or "transaction") == "transaction"):
            return c.get("id")
    return None


def resolve_shop_id(api, merchant):
    """Resolve a merchant to a shop id through the API (audit C2).

    Returns (shop_id, api_failed): shop_id is None when there is no
    match; api_failed is True only when the API call itself failed
    (as opposed to no match) — the caller notes that and posts
    shop_id NULL, never inventing a shop."""
    if not merchant:
        return None, False
    try:
        res = api.resolve_shop(merchant)
    except Exception:  # noqa: BLE001 — ssh/curl failure, never fatal here
        return None, True
    if not isinstance(res, dict):
        return None, True
    return res.get("shop_id"), False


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

    # Window anchor: last successful run, widening past the
    # --since-days backstop when needed (item 5b). Loaded BEFORE
    # searching, and only advanced after a successful --post run.
    state = load_state(args.state)
    last_ok = get_last_successful_run(state)
    after, window_start, capped = search_window(state, args.since_days)
    today = date.today()
    print("Gmail payment sync — since %s (%s)%s"
          % (after, "POST" if args.post else "DRY RUN",
             " [last successful run: %s]"
             % last_ok.isoformat(timespec="seconds") if last_ok
             else " [no successful run recorded yet]"))
    if capped:
        print("WARNING: lookback capped at %d days — receipts before "
              "%s were NOT searched and will not be revisited "
              "automatically; widen the window manually if any are "
              "missing." % (MAX_LOOKBACK_DAYS,
                            window_start.strftime("%Y/%m/%d")),
              file=sys.stderr)
    try:
        triage = search_gmail(after, args.max)
        print("triaged %d messages" % len(triage))
        bodies = read_gmail(list(triage))
    except GmailSyncError as e:
        # Fail loudly, never as a quiet empty run (item 5c). The
        # number of missed receipts is unknowable — Gmail never
        # answered — so report the uncovered window instead; the
        # next run re-searches from last_successful_run, so nothing
        # in that window is lost unless the 30-day cap was hit.
        uncovered_days = (today - window_start).days
        print("ALERT: Gmail sync FAILED — %s. Uncovered window: "
              "%s to %s (%d day(s)); an unknown number of receipts "
              "in that window were NOT searched. last_successful_run "
              "is still %s, so the next run will re-search from "
              "there."
              % (e.message, after, today.strftime("%Y/%m/%d"),
                 uncovered_days,
                 last_ok.isoformat(timespec="seconds")
                 if last_ok else "unset"),
              file=sys.stderr)
        return 1
    candidates, unparsed = parse_candidates(triage, bodies)
    print("parsed %d payment candidates, %d unparsed"
          % (len(candidates), len(unparsed)))

    # Existing transactions for the months the ACTUAL window touches
    # (not just --since-days — the window may have widened), for
    # the live dedupe check.
    months = sorted({(window_start + timedelta(days=d)
                      ).strftime("%Y-%m")
                     for d in range(0, (today - window_start).days + 1)})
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
    # Categories are resolved client-side when the list is available;
    # a failure here is not fatal — the text category is posted and
    # the server resolves it (see resolve_category_id).
    try:
        categories = api.list_categories()
    except Exception as e:
        categories = None
        print("WARNING: could not list categories (%s) — posting text "
              "categories, the server will resolve them." % e,
              file=sys.stderr)
    # Normalise existing rows to the parser's shape for same_payment.
    existing_norm = [{"merchant": t.get("merchant"),
                      "amount": t.get("amount"),
                      "tx_date": t.get("tx_date")} for t in existing]

    actions = decide_actions(candidates, existing_norm, state)

    # No spending without an account: hold unresolvable money-out
    # payments for review instead of posting them account-less.
    actions["to_post"], held = split_postable(actions["to_post"],
                                              accounts)
    actions["needs_review"].extend(held)

    # Resolve shop + category through the API (audit C2/B20). A shop
    # the API cannot match stays NULL — never invented. An API failure
    # resolving the shop is noted on the payment (and printed below),
    # not silently treated as "no match".
    resolved = []
    for p in actions["to_post"]:
        aid = resolve_account_id(p, accounts)
        shop_id, shop_failed = resolve_shop_id(api, p.get("merchant"))
        if shop_failed:
            p = dict(p)
            p["note"] = ((p.get("note") or "")
                         + " [shop unresolved — API unreachable]").strip()
            print("  WARN  shop resolve failed for %s (API unreachable) "
                  "— posting without shop_id" % p["merchant"],
                  file=sys.stderr)
        cat_id = resolve_category_id(p, categories) \
            if categories is not None else None
        resolved.append((p, aid, shop_id, cat_id))

    for p, aid, shop_id, cat_id in resolved:
        print("  POST  £%.2f %-22s %s [%s] account_id=%s shop_id=%s "
              "category_id=%s"
              % (p["amount"], p["merchant"][:22], p["tx_date"],
                 p["category"], aid, shop_id, cat_id))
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
    for p, aid, shop_id, cat_id in resolved:
        try:
            row = api.post_transaction(p, account_id=aid, shop_id=shop_id,
                                       category_id=cat_id)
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
    # Gmail search + read both succeeded and the posting phase
    # completed: this run counts as successful, so advance the
    # window anchor. last_run is kept alongside for back-compat
    # with state files / readers that only know that key.
    now = datetime.now().isoformat(timespec="seconds")
    state["last_successful_run"] = now
    state["last_run"] = now
    save_state(args.state, state)
    print("Posted %d transaction(s); state saved to %s"
          % (posted, args.state))
    return 0


if __name__ == "__main__":
    sys.exit(main())
