# Copy audit — generic, stable, short (2026-11-30)

Rule: dashboard copy is **generic and stable, important info only** —
nothing that names a date, a one-off event, or a specific personal
anecdote, so a future update never needs a text change that goes stale.
And **less text, more organised info**: short labels, columns and
structure over paragraphs of prose. All user-facing text lives in
`dashboard/copy.py` (`TEMPLATE` for rendered copy, `ERR_*` for error
strings) and is injected into every template as `copy`; changing copy
is a data edit, not a code edit. Copy that is *not* in `copy.py` is
deliberate: template copy that stays inline in a partial is still the
copy layer for that partial (rendered HTML), and dynamic strings
(period labels, "Due 1st of every month · YPP Lettings") are data,
not prose.

## What changed (audit)

Seed notes (`app.py` + `migrations/migrate.py` — the two carry the same
literal seed rows; keep them in sync):

| Account | Before | After |
|---|---|---|
| Revolut Personal Budget | "Own food at work, £2.50/day" | "Food at work" (rate duplicates the budget's `daily_target`) |
| Revolut Savings | "…everything consolidated here 30 Nov 2026" | "Council tax, rent and leftover shopping money" |
| Revolut Combined Budget | "Groceries, restaurants and online food orders, £5/day" | "Groceries, restaurants and online food orders" |
| Revolut Combined Extra | "Rollover of unspent Combined daily budget — guilt-free extra spending" | "Unspent daily budget rolls over here" |
| Revolut Joint | "Shared joint account — emptied into Revolut Savings 30 Nov 2026" | "Shared joint account" |
| Lloyds Bank | "Linked bank account — emptied into Revolut Savings 30 Nov 2026" | "Linked bank account" |
| Aqua Credit Card | "Credit card — balance cleared 30 Nov 2026" | "Credit card" |

- `AGENT_SEED` FRIDAY task: "Not running yet — deploy the FRIDAY
  service" → "Not running".
- Payslip hint / empty state: dropped the "first one due 28 Dec 2026"
  date ("Payslips arrive on the 28th of every month" /
  "No payslip yet — add it when it arrives.").
- Settings finance note shortened to "Edit daily targets and bill
  amounts from their cards on the Finance tab."
- `workday_form.html` ticket-ref placeholder: "e.g. CX5496LN" (a real
  personal booking ref) → "e.g. AB12CD34".

Less-text shortenings (same rule, applied in the template split):

- Hints: Groceries "What you bought, and when it expires"; Agents
  "Live status, talk and thoughts"; FRIDAY health "Live from FRIDAY's
  events"; Conversation / Queue "Newest first"; Graph "Lines glow when
  messages pass"; Uploads "Food, groceries or receipts"; Work "…tickets
  still needed".
- Empty states: "Nothing expiring in the next 7 days."; "No entries
  yet — add one above."; "No messages yet."; "No activity yet.";
  "Nothing uploaded yet — add photos above." (and the same in the
  Agents-hub JS poller, so server and JS agree).
- Settings panels: one line each ("Contract hours — weeks compare
  against this."; "Server every 5 min · queue every 2 min · inbox every
  1 min."; "Up to 10 photos · JPG / PNG / WebP / GIF · unsure items go
  to review, never guessed.").
- Modals: "Log a payment, or move money between pots."; "What you
  bought, and when it expires."; "Food, groceries or receipts.";
  login "Sign in to view the dashboard."; Ask FRIDAY placeholder
  "Ask FRIDAY… e.g. restart jellyfin, how's the disk?".

## Deliberately NOT changed

- **PayPal points note** ("1 point per £1; 10,000 points = £10 off.
  Funded from Revolut; charged by Zilch."): not in code anywhere — it
  lived only in the live DB and was fixed there via API. It was NOT
  added to the seed: routing now lives on transactions as
  `payment_path`, and a points note in the seed would go stale.
- **WORK_SEED first-day note** ("First day — no ticket record found"):
  kept. It is a data-quality note explaining why that one historical
  row's transport is `unknown` — true forever for that row, not an
  anecdote.
- **`requested_by or 'Wenura'` fallback** in the Ask FRIDAY form: kept
  (tests assert `requested_by == "Wenura"`; it is a sender label, not
  dashboard copy).
- **BUDGET_SEED / bill notes** ("Own food at work", "Monthly rent",
  "Monthly council tax"): already generic.
- **Migration comments** mentioning dates/consolidation: kept — they
  are a historical record of what the migration did, not user-facing.
- **Bills seed data**: Rent + Council Tax only. The Lebara £1.48 and
  Revolut Metal £14.99 subscriptions are NOT seeded — the Bills &
  Subscriptions section is data-driven and those bills are added via
  the API by the later worker that builds its full CRUD.
- **Dynamic / computed strings** (period labels like "30 Nov – 27 Dec
  2026 (salary 28th)", "Due 1st of every month · YPP Lettings",
  "Shifts default to 09:00–17:30 with a 1-hour break"): kept inline —
  they are data rendered from the row, not prose.
