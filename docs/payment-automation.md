# Payment-tracking automation (Worker D, 2026-11-30)

Local build only. Nothing here has been pushed, deployed, or posted to
the live DB — the Gmail sync was run once in **dry-run** mode only
(see "Live dry-run" below). The live DB is still user_version 7 with
11 transactions (ids 1–6, 8–12); the SpiceMarket dosa is transaction
**id 12** (old id 7 was deleted and re-created, payment_method
"Zilch", path "Zilch -> PayPal+ -> Revolut").

## What was built

| File | What it is |
|---|---|
| `scripts/payment_parsers.py` | Pure parsers (text in, payment dict out) for Gmail receipts, SMS, and push notifications, plus the dedupe rule. No I/O — fully unit-tested. |
| `scripts/gmail_payment_sync.py` | Gmail -> dashboard sync. Searches Gmail via `hatch_gws_cli`, parses, dedupes against the live DB + a state file, posts new payments via the API. **Dry-run by default; `--post` required to write anything.** |
| `tests/test_payment_sync.py` | 23 checks, all passing (stdlib unittest, no pytest needed). |
| `docs/payment-automation.md` | This file. |

## Conventions applied

- **£0.00 promo/discount** — when a receipt is £0.00 because of a
  promo or discount, `payment_method` is `"Promo / discount"`, not a
  card name (confirmed by Wenura 30 Nov 2026 for the 10 free Uber
  train tickets; also applies to the £0.00 Popeyes / Joe & The Juice
  items). The Uber parser sets it when the receipt shows a Promotion
  line covering the fare; the generic parser sets it when the body
  mentions promotion/discount/free. A £0.00 total with no promo
  visible gets no `payment_method` rather than a guessed card.
- **Self-transfers are never transactions.** Money to Wenura himself
  (Revolut "You sent £X to Wenura Nilanthige", Lloyds "payment of £X
  to WENURA NILANTHIGE") is kind `self_transfer`: listed for manual
  `POST /api/transfers`, never posted as a transaction (that would
  wrongly deduct the amount from an account balance).
- **Reward rate is never guessed.** The Zilch 2% vs 0.5% rate appears
  in no email or notification, so auto-logged rows leave
  `reward_rate` NULL.
- **Funding account is never guessed — and no spending posts
  without one.** The sync resolves the source's account label
  against `GET /api/accounts`, exact name first, then a small alias
  map (Revolut / Revolut Metal / Zilch -> Revolut Main, HSBC ->
  HSBC Advance, Monzo -> Monzo, PayPal -> PayPal). A money-out
  payment whose account does not resolve is held for review, never
  posted account-less. £0 payments (e.g. promo train tickets) move
  no money, so they post as-is.

## (a) Gmail receipts / transfers — BUILT, dry-run verified

### Gmail queries used

All scoped with `after:YYYY/MM/DD` (default window: last 3 days):

```
from:uber.com subject:receipt
from:no-reply@revolut.com
(subject:receipt OR subject:"payment confirmation")
```

### Parsers (grounded in real mail read 30 Nov 2026)

- **Uber receipt** (`noreply@uber.com`, "Uber: Your receipt"):
  `Total | £X`, `Booking number | REF`, Fare / Promotion lines, trip
  details. Real example: booking TJBR7L2C, Total £0.00, Fare £4.20 /
  Promotion −£4.20 -> Transport, £0.00, payment_method
  "Promo / discount", note carries the booking ref + travel date.
- **Revolut transfer** (`no-reply@revolut.com`): "You sent £1,995
  to Wenura Nilanthige", Reference: Salary, 30 Nov 20:26 -> self-transfer.
  A transfer to anyone else -> transaction, merchant = recipient,
  account "Revolut". Inbound ("You received £…") -> ignored (money in).
- **Generic receipt fallback**: a `Total £X` line, merchant = sender.
  Low confidence — reported, never auto-posted. Only Uber + Revolut
  are on the verified-sender list; **no PayPal, Zilch, Deliveroo or
  Just Eat receipt has been seen in this mailbox** (PayPal query
  20–30 Nov returned nothing), so those formats are unverified.

### Dedupe + idempotency

Same rule everywhere (`payment_parsers.same_payment`): same
normalised merchant + same amount to the penny + dates within 1 day
= one payment (bank + Google Pay + card notifications can land a day
apart). Different amount, different merchant, or >1 day apart = a
different payment. The sync checks, in order: state file (Gmail ids
already processed) -> live DB (`GET /api/transactions?month=…` for
each month the window touches). Either hit skips the post, so
re-runs are safe even if the state file is lost, and payments JARVIS
already logged from chat are not re-posted.

### How to run

```bash
# Dry run (default — safe, writes nothing):
python scripts/gmail_payment_sync.py --since-days 3 --max 20
# Really log the new payments:
python scripts/gmail_payment_sync.py --post --since-days 3
```

The API is reached the established way: **via SSH to the VPS by
default** (key read from `~/stacks/dashboard/.env` on the VPS, never
on this VM; ProxyCommand via `hatch-egress-proxy:3130`). `--direct`
with `DASHBOARD_API_URL` / `DASHBOARD_API_KEY` also works from inside
the tailnet. State lives in
`scripts/.gmail_payment_sync_state.json` (gitignored).

### Cron for the parent to create (NOT created by Worker D)

> **gmail-payment-sync** — every 30 min, Europe/London.
> Instructions: "In ~/workspace/dashboard-app run
> `python3 scripts/gmail_payment_sync.py --post --since-days 2 --max 20`.
> Report what was posted (merchant, amount, date), what was skipped
> as already logged, and any self-transfers or low-confidence items
> needing review. Never post anything the script flags as
> self-transfer or needs_review. If the Gmail CLI or the API is
> unreachable, report the failure and post nothing."

### Live dry-run (30 Nov 2026 ~22:45, --since-days 2)

Triaged 9 messages, parsed 8 candidates, posted nothing:

- **5× Uber £0.00 tickets — SKIP, already in dashboard** (live dedupe
  works: the tickets were already logged from chat).
- **2× self-transfers — correctly held back**: Revolut £1,995 to
  Wenura Nilanthige (30 Nov) and Revolut £3.00 to Wenura de Silva
  (the Monzo £3 move, transfer id 3 in the live DB).
- **1× would-post: Revolut £710.00 to MR D S Y SAMARADIWAKAR,
  30 Nov** — a real, unlogged payment to a third party. It was NOT
  posted (dry run). **Parent: confirm with Wenura before the first
  `--post` run, or let the first scheduled run post it — it looks
  like a genuine missed payment, but it has not been verified with
  him.**
- 1 message matched the queries but was marketing (no payment).

## (b) SMS bank texts via the S25 — DESIGNED, parser built, live channel empty

### Verified (read-only, 30 Nov 2026)

- Wenura's S25 Ultra (`7ccd2f748f7d3119`) is **online**; the `sms`
  data source is permission-granted and `emits_proactively`.
- `message.search` works: `{"query": "Revolut",
  "start_date": "2026-11-29T00:00:00Z"}` returned a well-formed empty
  result; the date must be full ISO-8601 (`…T00:00:00Z`), a bare
  date is rejected (`invalid_start_date`).
- **No bank SMS exists**: "Revolut" (29–30 Nov) and "Lloyds"
  (1–30 Nov) both returned **zero messages**. His banks alert him by
  push notification, not SMS. SMS is therefore a backstop channel,
  not a live one.

### Flow (for a cron agent — no standalone script can do this)

`message.search` is an agent device command, not a CLI, so the SMS
sync cannot be a shell script. The cron agent does, each run:

1. `device.invoke message.search` with `query` per bank sender
   ("Lloyds", "Revolut", "HSBC", "Monzo", "Zilch", "PayPal",
   "Aqua", "Curve") and `start_date`/`end_date` = since last run.
2. Parse each hit with `payment_parsers.parse_sms_payment`.
3. Dedupe with the same `same_payment` rule against
   `GET /api/transactions?month=…` (and the Gmail state file's
   posted keys — one payment may arrive by SMS *and* email).
4. Post high-confidence matches via the API; report the rest.

### What is built vs blocked

- **Built**: `parse_sms_payment` + fixtures in
  `tests/test_payment_sync.py`. It only accepts the strict shape
  "£AMOUNT … paid/sent to MERCHANT" and always returns
  confidence `low`.
- **Blocked / unverified**: every SMS format. No real bank SMS has
  been seen, so **SMS candidates must stay review-only** (never
  auto-post) until one real text per sender is captured and added as
  a REAL fixture. Exact next step: the next time a bank text arrives,
  have the cron agent (or JARVIS in chat) save its verbatim body +
  sender, add it to the test fixtures, and only then flip that sender
  to auto-post.

### Cron for the parent to create (NOT created by Worker D)

> **sms-payment-sync** — daily 08:00, Europe/London.
> Instructions: "Search Wenura's S25 SMS (`message.search`) for the
> bank senders Lloyds, Revolut, HSBC, Monzo, Zilch, PayPal, Aqua,
> Curve, for the last 24 h. Parse hits with
> `scripts/payment_parsers.py`, dedupe against the dashboard
> (`GET /api/transactions`), and REPORT any payment-like texts —
> do not auto-post SMS candidates yet (formats unverified). If a
> bank text is found, save its verbatim body + sender for fixture
> work."

## (c) Bank app push notifications (pre-selected allowlist) — VERIFIED LIVE, with a hard limit

### Verified (read-only, 30 Nov 2026)

- The S25's `notifications` data source is permission-granted and
  `emits_proactively`; `notifications.get` **works and returns other
  apps' notifications in full**: app, package, title, body,
  timestamp, key. The live call returned 6 active notifications,
  including a real bank one:

  > **Lloyds** (`com.grppl.android.shell.CMBlloydsTSB73`),
  > 30 Nov 21:18:38: *"You sent a payment of £2074.42 to WENURA
  > NILANTHIGE from your account ending 1360."*

  That is the Lloyds -> Revolut consolidation move (£2,074.42).
  `parse_lloyds_notification` handles it (self-transfer, account
  "Lloyds Bank") and correctly ignores the paired balance notice
  ("You've got £0.00 after pending transactions…"). This is
  corroborated, not just assumed: Reuters (18 Nov 2026) found Muse
  on Android reads other apps' notifications via the
  notification-access permission granted at setup.
- The allowlist is enforced in code
  (`payment_parsers.NOTIFICATION_ALLOWLIST`): only pre-selected
  bank/payment packages can become transactions; anything else
  (LinkedIn, YouTube — both live on the phone) returns None.
  **Only the Lloyds package is verified** — Revolut, Zilch, PayPal,
  Monzo, HSBC UK, Aqua, Curve, Google Pay packages are the usual
  Play Store package names and are marked unverified until a real
  notification from each is seen.

### The hard limit — active notifications only

`notifications.get` returns **currently outstanding** notifications.
There is no history/search command: once Wenura swipes a notification
away, it is gone and no later poll can recover it. A polling cron
therefore catches only notifications still sitting in the shade at
poll time. Mitigations, in order:

1. **Poll often** (every 15 min) so the window for a dismissal is small.
2. **Gmail + SMS are the backstop** — the same payment usually also
   produces an email receipt or a bank text, and both of those have
   history.
3. **Proactive delivery already exists**: the `notifications` source
   `emits_proactively`, i.e. notifications reach Muse as they arrive
   in live chat — the cron is for catching what the live flow missed,
   not the only path.

No code pretends this limit away: `parse_notification` for
unverified apps returns low-confidence candidates for review only.

### Cron for the parent to create (NOT created by Worker D)

> **notification-payment-poll** — every 15 min, Europe/London.
> Instructions: "Call `notifications.get` on Wenura's S25 Ultra.
> Keep only notifications whose `app_package` is on the allowlist in
> `scripts/payment_parsers.py` (Lloyds verified; others only if a
> real example has since been confirmed). Parse with
> `payment_parsers.parse_notification`, dedupe against the dashboard
> (`GET /api/transactions`), post high-confidence Lloyds payments
> via the API, and report everything else (self-transfers, balance
> notices, low-confidence items). Remember: only currently-active
> notifications are visible — a dismissed notification cannot be
> recovered, so Gmail/SMS cover the gaps. Never post a notification
> from an app outside the allowlist."

## What the automation CAN do now

- Gmail receipts/transfers: search, parse (Uber + Revolut grounded),
  dedupe against live DB + state, post via API — **ready to schedule**
  once the parent creates the cron and Wenura confirms the £710
  Revolut payment above.
- Notifications: read live bank notifications (Lloyds verified),
  parse, dedupe, post — **ready to schedule** as a 15-min poll, with
  the active-only limit understood.
- SMS: search works; parser + dedupe built; **review-only** until a
  real bank text is captured.

## What it CANNOT do yet (exact next step each)

1. **Auto-post PayPal / Zilch / Deliveroo / Just Eat receipts** —
   no such email has been seen. Next step: when the first one
   arrives, read its body, add a REAL fixture to
   `tests/test_payment_sync.py`, extend the parser, add the sender
   to `VERIFIED_SENDERS`.
2. **Auto-post SMS payments** — no real bank SMS exists. Next step:
   capture one verbatim bank text per sender, add as a fixture, flip
   that sender to auto-post (see (b)).
3. **Notifications from Revolut / Zilch / PayPal / Monzo / HSBC /
   Aqua / Curve / Google Pay** — package names unverified. Next step:
   confirm each package from one real `notifications.get` sighting
   and mark it verified in `NOTIFICATION_ALLOWLIST`; add a parser
   per app (only Lloyds has a real format today).
4. **Recover dismissed notifications** — impossible by design
   (active-only API). No next step; Gmail/SMS backstop is the answer.
5. **Zilch cashback rate on auto-logged rows** — the rate (2% vs
   0.5%) is in no email/notification. Next step: none available
   automatically; leave NULL or have Wenura confirm per purchase.
6. **Linking food to its purchase** (`calorie_entries.purchase_id`)
   from receipts alone — a receipt has no item breakdown. Next step:
   unchanged (photo/menu needed, as before).

## Test results (30 Nov 2026, this VM)

- `python3 tests/test_payment_sync.py` — **23/23 passing**:
  real Uber receipt (£0.00 + "Promo / discount"), real Revolut
  self-transfer (£1,995), real Lloyds notification (£2,074.42
  self-transfer) + balance-notice ignore, non-allowlisted app
  dropped, dedupe (same/next-day/different-amount/different-
  merchant/2-days-apart), decide-actions idempotency via state file
  AND via live DB, account resolution, synthetic SMS paths.
  One real bug caught: the Revolut reference regex missed the
  `**Reference**` markdown bold in the actual email — fixed.
- Live dry-run of `scripts/gmail_payment_sync.py --since-days 2`
  against real Gmail + the live API (reads only): 9 triaged, 8
  parsed, 5 skipped as already logged, 2 self-transfers held back,
  1 would-post (£710 Revolut) — **nothing posted, state untouched**.
- Existing suites untouched (no `app.py` changes): not re-run; this
  work is purely additive (`scripts/`, `tests/`, `docs/`).
