# Dashboard — self-hosted calories + finance + groceries + work tracker

A single-container web app. One page, seven tabs: **Overview**,
**Calories**, **Finance**, **Groceries**, **Work**, **Agents**, **Uploads**.
Data lives in a SQLite file on the VPS only.

## Stack

- Python 3.12 + Flask, served by Waitress (single container, no build step)
- SQLite (`sqlite3` stdlib) — tables: `calorie_entries`, `transactions`,
  `grocery_items`, `settings`, `bills` (see `schema.sql`); WAL mode enabled
  on every connection; indexes on the filtered columns
- No JavaScript framework, no external assets — plain server-rendered pages
  with a small amount of vanilla JS (tab switching, live search, theme
  toggle). Inline SVG icons only, so it works offline on the VPS.

## Data model (v7)

- **calorie_entries** — food eaten. `purchase_id` (nullable FK to
  `transactions`) links the food to the purchase that bought it: buy a
  burger (transaction) → eat it (calorie entry linked to that purchase).
  Shown both ways in the UI: the food entry shows its purchase, and the
  transaction shows the food eaten from it.
- **transactions** — money out. Category `Groceries` marks a shopping trip;
  grocery items and calorie entries link back to it via `purchase_id`.
  `account_id` (nullable FK to `accounts`, v6) records which account paid;
  creating a transaction with a known `account_id` deducts its amount
  from that account's balance (a negative amount adds). The TEXT `account`
  column is kept as the human label alongside it. Deleting a transaction
  gives the money back to the account that paid. **How it was paid (v7):**
  `payment_method` (TEXT, e.g. "Zilch" — the card tapped), `payment_path`
  (TEXT, e.g. "Zilch → PayPal+ → Revolut Savings" — the full route the
  money took) and `reward_rate` (REAL, the cashback % that applied, e.g.
  0.5 or 2.0; NULL = not recorded). Cards are NOT accounts — the accounts
  stay as the money pots; these three fields just record how a payment
  was made, so a later effective-price-after-rewards calculation is
  possible. The transactions list shows them as a "How paid" column and,
  where a rate is set, the earned amount (`amount × rate / 100`).
- **accounts** — one row per place money lives: `name` (UNIQUE), `type`
  (`main` / `savings` / `credit` / `linked` / `wallet`), `balance`,
  `currency` (default GBP), `notes`. Seeded with Wenura's real balances
  as of 2026-11-30 — he consolidated everything into the one Savings
  pot that evening (£2,195.71 = £120.72 old pots + £2,074.42 Lloyds +
  £0.28 main + £0.29 joint), so every other account seeds at £0.00
  except PayPal (£1.54). Seeded balances are already post-spend —
  existing transactions are never deducted again.
- **budgets** — one row per daily budget: `name` (UNIQUE), `categories`
  (comma-separated transaction categories), `daily_target` (£/day),
  `pot_account_id` (nullable FK to `accounts` — the savings pot the
  money comes from), `rollover_account_id` (nullable FK — where unspent
  daily budget rolls over to), `period_start` / `period_end`. Seeded:
  Personal Budget (£2.50/day on "Work food", pot Revolut Personal
  Budget) and Combined Budget (£5.00/day on "Groceries,Eating out,
  Takeaway", pot Revolut Combined Budget, rollover Revolut Combined
  Extra), first period 2026-11-30 → 2026-12-27.
- **transfers** — money moved between accounts (pot → main before paying
  by card): `from_account_id`, `to_account_id`, `amount`,
  `transfer_date`, `note`. Creating one updates both balances
  atomically; the from-account must hold at least the amount. Starts
  empty — the planned top-ups (£67.50 Savings → Personal Budget,
  £135.00 Savings → Combined Budget) are recorded through the form/API,
  not pre-applied.
- **grocery_items** — individual grocery items: `name`, `quantity`, `unit`,
  `purchase_id` (the shopping trip), `store`, `price`, `expiry_date`,
  `storage` (fridge / freezer / cupboard / pantry / other), `status`
  (`fresh` / `used` / `expired`), `notes`. Groceries start empty; JARVIS
  adds them from photos the user sends in chat.
- **work_days** — one row per shift: `work_date` (UNIQUE), `weekday`,
  `start_time`, `end_time`, `break_minutes`, `work_minutes` (computed
  server-side: end − start − break), `transport_status` (`covered` /
  `not_covered` / `unknown`), `ticket_ref` (train booking ref),
  `purchase_id` (nullable FK to `transactions` — the finance row for
  that ticket), `notes`. Seeded with the 10 real shifts so far
  (25–28 Nov + 1–5, 7 Dec 2026, all 09:00–17:30, 60 min break).
- **payslips** — one row per pay month: `pay_month` (UNIQUE, `YYYY-MM`),
  `pay_date`, `gross_pay`, `tax`, `national_insurance`, `pension`,
  `other_deductions`, `net_pay`, `hours_paid`, `notes`. All money fields
  nullable — the structure exists now, figures arrive with the payslip
  (first one due 28 Dec 2026).
- **settings** — `daily_calorie_target`, `monthly_budget`,
  `category_budgets` (JSON), `contract_hours_per_week` (37.5 — the
  hours target the Work tab measures weeks against),
  `budget_anchor_day` (28 — salary date), `budget_period_start`
  (`2026-11-30`) and `budget_period_end` (`2026-12-27`).
- **bills** — recurring bills & subscriptions with name, payee, due day,
  amount and `payment_method` (how it is paid, e.g. "Zilch card").
  Full CRUD via the API (`GET` / `POST` / `PATCH` / `DELETE /api/bills`)
  and the Add / Edit modals on the Finance tab — a bill never needs a
  database command. Seed data holds only Rent + Council Tax; the section
  is data-driven, never hardcoded.
- **agents** — the personified-agent roster (JARVIS / EDITH / FRIDAY /
  DUM-E / U): `role`, `host`, `status` (`online` / `working` / `standby` /
  `warning` / `off`), `current_task`, `last_action`, `last_seen`. Agents
  heartbeat their own row via `POST /api/agents/heartbeat`.
- **agent_events** — the activity feed: `agent`, `level` (`info` / `warn` /
  `alert`), `event` (one plain line), `reason` (why she did it),
  `detail` (what she did + what happened), `created_at`. Latest 20 on
  the Agents tab, shown as thought cards. A healthy FRIDAY check round
  logs one calm line ("Health check: all clear — nothing to fix").
- **agent_messages** — the crew's conversation: `from_agent`,
  `to_agent`, `kind` (`handoff` / `note` / `question` / `answer`),
  `message`, `created_at`. Only real messages — nothing is seeded.
- **agent_tasks** — the Ask FRIDAY inbox: `agent`, `request`,
  `requested_by`, `status` (`pending` / `working` / `done` /
  `declined`), `reply`, `created_at`, `updated_at`. FRIDAY polls it
  every 60 s and answers from her whitelisted capabilities.
- **upload_queue** — items waiting to be processed into the DB: `kind`
  (`food` / `groceries` / `receipt` / `other` / `auto`), `description`,
  `files` (JSON array of relative paths — photos live on disk under
  `<data-dir>/uploads/<queue-id>/`), `result_summary`, `status`
  (`pending` / `processing` / `done` / `needs_review` / `failed`),
  `processed_by`. FRIDAY claims one pending item at a time, analyses
  its photos with the local vision model (llava) and writes the results
  through the API.

## Work tracking (v5)

The **Work** tab (after Groceries, before Agents) tracks shifts, hours
against the contract, train-ticket cover, and payslips.

**Hours math.** Every work day is 09:00–17:30 with a 60-minute break:
on site 8.5 h, break 1.0 h, work 7.5 h (`work_minutes` = end − start −
break, computed server-side, never stored from the client). The contract
is 37.5 h/week (5 × 7.5), stored as the `contract_hours_per_week`
setting so it can change without a migration. The summary
(`GET /api/work-days/summary?month=YYYY-MM`) returns days worked,
total on-site / break / work-only hours for the month, plus a per-ISO-
week breakdown, each week with the 37.5 h target and the short/over
difference. Seeded weeks check out exactly: 25–28 Nov (week 48) is
30.0 h work / 4.0 h break / 34.0 h on site (−7.5 h vs contract — a
4-day first week); 1–5 Dec (week 49) is 37.5 h work, exactly the
contract (0.0 difference); 7 Dec (week 50) is 7.5 h (−30.0 h, a
1-day week).

**Transport coverage.** Each work day has a `transport_status`:
`covered` (ticket bought), `not_covered` (still needs one), `unknown`
(no record). New days default by date: today or later → `not_covered`
(so they show up in **Needs a ticket**), past → `unknown`. The tab
shows a "Needs a ticket" panel listing upcoming uncovered work days,
and a transport card (upcoming days covered x/y). Covered days link to
their finance transaction (`purchase_id`, matched by booking ref in
the transaction note) — the six December tickets are linked to their
£0.00 Uber (Merseyrail) transactions; the three November tickets have
no finance rows, so they stay unlinked.

**The 25 Nov caveat.** The first day (Wed 25 Nov 2026) has **no ticket
record at all** — its transport is `unknown`, with the note "First day
— no ticket record found". It is never shown or counted as covered,
and no ticket was invented for it. If a record for that day ever turns
up, set the status and ref on the day itself.

**Payslips.** Payslips arrive on the 28th of every month. The tab shows the empty state "No payslip yet — add it when it arrives." until one is added. One
payslip per month (`pay_month` UNIQUE — a duplicate gets 400).

## Budgets + balances (v6)

The **Finance** tab now holds Wenura's money system: balances, daily
budgets, and transfers — not just the transaction list.

**The flow.** He transfers from the relevant savings pot to his main
account BEFORE paying by card, so every transaction records which
account paid for it (`account_id`, with the pot name shown as "Paid
from"). Creating a transaction deducts its amount from that account;
deleting one gives the money back.

**Budget periods.** Periods are anchored to the salary date, the 28th
(`budget_anchor_day` setting). The first period is a stub:
**30 Nov → 27 Dec 2026 (28 days)** — he started budgeting on the 30th,
so day 1 is 30 Nov. Later periods run 28th → 27th. The summary
(`GET /api/budgets/summary`, optional `?today=YYYY-MM-DD` for testing)
uses the budget row's stored period while today is inside it, then
rolls to the anchor-day period containing today.

**The two daily budgets.**
- **Personal Budget — £2.50/day** on category `Work food` (his own food
  at work). Pot: Revolut Personal Budget. No rollover.
- **Combined Budget — £5.00/day** on `Groceries`, `Eating out`,
  `Takeaway`. Pot: Revolut Combined Budget. **Rollover (automatic,
  daily):** for each completed day in the period (period start ..
  yesterday), unspent budget — `max(0, £5.00 − spent that day)` — is
  actually MOVED into Revolut Combined Extra by the daily job
  (`scripts/rollover.py`, `POST /api/budgets/rollover`, runs after
  midnight), one transfer per budget per day, noted "Rollover:
  Combined Budget". He mirrors the move in his bank app later. The
  job is idempotent by date — re-running for the same day moves
  nothing twice — and `rollover_due` in the summary is what is still
  outstanding (days already moved are subtracted). Guilt-free extra
  spending that doesn't touch the budget.

**Worked example (30 Nov 2026).** The dosa batter (£5.00, Groceries,
transaction 7) is the first transaction of the period, so Combined
reads £5.00 spent of £5.00 today, £0.00 left, rollover £0 (no completed
day yet). The two top-ups he planned — £67.50 Savings → Personal
Budget and £135.00 Savings → Combined Budget (27 days × £2.50 / £5.00
for 1–27 Dec) — are recorded as transfers, leaving Savings at
£1,993.21. Rent (£929, due 1 Dec) and council tax (£198, due 17 Dec)
come out of Savings in the same period.

**Balances.** Ten accounts, seeded with the consolidated balances of
30 Nov 2026: Revolut Savings £2,195.71 holds everything; Revolut Main,
Credit Budget, Personal Budget, Combined Budget, Combined Extra, Joint
and Lloyds Bank all £0.00; PayPal £1.54; Aqua Credit Card £0.00
(cleared 30 Nov). **Balances are never edited by hand** — there is no
balance edit box anywhere in the UI, the old web `POST
/accounts/<id>` route is gone, and the API `PATCH /api/accounts/<id>`
rejects a `balance` field outright (400). Balances only move when a
transaction or a transfer is recorded, so they stay in step with real
life. If a balance is genuinely wrong, correct it by posting a
transfer (or a transaction) for the difference, with a note saying
what it corrects — the history then shows why the balance moved.
An account can only be deleted when no transaction or transfer
references it (400 otherwise). **No spending without an account:**
a money-out transaction (amount > 0) needs an `account_id` — the API
and the web form both reject one without it (400); £0 rows (e.g.
promo tickets) need no account. Transfers need the two accounts to
differ; they are never blocked for insufficient balance — this is a
spending tracker, not a money manager — but a transfer that takes an
account below zero comes back with a `warning` (API) saying how far
below zero it went. Spending transactions never block on balance.

## Payment method + rewards (v7)

Cards are **not** accounts on the dashboard — Wenura said adding every
card would make it too complicated. The accounts stay as the money pots
(Revolut pots, Lloyds, PayPal, Aqua). What each transaction records
instead is **how it was paid**:

- **Card** (`payment_method`) — the card tapped, e.g. Zilch, Aqua,
  Curve, Revolut Metal. The Add-record Payment tab has a Card field
  with a datalist of cards used before, so repeat cards are one tap.
- **Path** (`payment_path`) — the full route, e.g.
  "Zilch → PayPal+ → Revolut Savings". His usual chain is Zilch (2%
  back when enabled in the app and eligible, 0.5% otherwise) charging
  PayPal+ (1 point per £1, 10,000 points = £10 off), topped up from
  Revolut, which draws from its savings pots.
- **Cashback / rewards %** (`reward_rate`) — the percentage that
  applied to *this* purchase, e.g. 0.5 or 2.0. It is per-transaction
  because the Zilch rate depends on the purchase. NULL means no rate
  was recorded.

The transactions list shows a **"How paid"** column (card + path) and,
where a rate is set, the earned amount — `amount × rate / 100`, e.g.
"Rewards £2.00 (2%)" on a £100 shop. That is the savings tracking for
now; the full effective-price-after-rewards calculation is NOT built
yet. The funding account (`account_id`, "Paid from") is separate and
unchanged — it is the pot/main the money actually left.

Migration note: `migrations/migrate.py` now stamps user_version 7 and
its post-migration accounts check is `>= 10`, not `== 10` — accounts
can be added later via the API (HSBC Advance was added on 30 Nov 2026,
so the live DB holds 11 accounts against the 10 seeded).

## Interaction patterns (UI redesign, v6 — no data-model change)

The dashboard is a **spending tracker**: he moves money between pots
in Revolut himself; the dashboard only records what happened. The same
display + edit-panel pattern runs across all seven tabs:

- **Daily remaining is the hero (Finance).** Two big hero cards at the
  top of the Finance tab show, for today, what's left to spend from
  Combined Budget (£5/day) and Personal Budget (£2.50/day) — the amount
  in large type, a spent-of-target progress bar, the pot balance and
  days left in the period, plus rollover when anything is due. Below
  them, a balances section: a summary strip (total, savings pots,
  main & wallets), a stacked allocation bar with a legend, and one
  card per account type with the group total, its share of the total,
  and the accounts inside it (zero-balance accounts shown dimmed).
- **Add record pop-up (Finance).** The transfer form and the
  add-transaction form are NOT on the main screen. One prominent
  "Add record" button opens a single modal with two tabs — **Payment**
  (merchant, amount, date, category, "Paid from" dropdown, note) and
  **Transfer** (from → to, amount, date, note). Both submit to the
  same web routes as before (`/transactions/add`, `/transfers/add`).
- **Settings pop-up.** Settings live in ONE modal with sub-panels
  grouped by page — Overview (monthly budget), Calories (daily calorie
  target), Finance (category budgets, salary date), Groceries / Agents
  / Uploads (notes — nothing to set), Work (contract hours per week).
  Every tab header has a small gear button that opens the pop-up
  straight to that page's panel; the form posts to `/settings` and
  returns to the tab it was opened from.
- **Display-only cards, edit in a panel.** Budgets and bills show as
  read-only cards — no open text boxes on the main screen. Each card
  has an Edit button that opens an edit panel (budget: daily target +
  notes via `POST /budgets/<id>`; bill: every field — name, payee, due
  day, amount, how paid, notes — via `POST /bills/<id>`, filled from the
  card by `_scripts.html`, same pattern as the transaction edit modal).
  New bills come from an "Add bill" modal (`POST /bills/add`). The same
  pattern covers the other add forms: calorie entries, groceries, work
  days and payslips are all added from modal buttons ("Add entry",
  "Add item", "Add work day", "Add payslip") instead of inline cards,
  and photos from an "Upload photos" modal.
- **Scrollable lists.** Every list — calorie entries, transactions,
  groceries, work days, payslips, agent events/messages/thoughts,
  queue, transfers, bills — sits in a fixed-height scroll container
  (`.scroll-list`, sticky table headers), newest first, so pages never
  grow long.
- Modals share one CSS/JS system in `templates/_styles.html` +
  `templates/dashboard.html`: `.modal-overlay` (backdrop blur, fade),
  `.modal` (rise animation), `[data-open-modal]` / `[data-close-modal]`
  wiring, overlay-click + Escape to close, body scroll locked while
  open, first field focused. The Agents hub poller only replaces
  innerHTML, so its scroll classes persist across refreshes.

## Agents

Five personified agents share this app's DB + API as their brainboard
(full design: `docs/agents-design.md`). JARVIS (orchestrator, in Muse
chat), EDITH (phone — not built), **FRIDAY (VPS operations — built)**,
DUM-E (worker — not built), U (role TBD, candidate queue manager — not
built). The Agents tab shows each agent's live status from its own
heartbeat, plus the activity feed. Agents that aren't built yet say so.

FRIDAY (`agents/friday/`) is a separate container: it heartbeats every
60 s and every 5 min checks the watched containers (`dashboard`,
`portainer`, `ollama`, `open-webui` — restarts a down one, max 3/day),
HTTP health of the dashboard / Jellyfin / Cockpit / CloudPanel, root
disk usage, TLS cert expiry, and the upload queue. It never touches SSH,
firewall, MySQL, CloudPanel or passwords, and never deletes data.
Deploy from `~/stacks/dashboard/` on the VPS (after `git pull` and
running migrations 002 + 003):

```
docker compose -f agents/friday/docker-compose.yml up -d --build
```

FRIDAY also processes the upload queue (every 2 min): it claims one
pending item, reads its photos from the dashboard data volume, analyses
them with the local vision model (**llava** on Ollama — pull it first:
`docker exec ollama ollama pull llava`), writes the resulting rows
through the API only, and resolves the item (`done` / `needs_review` /
`failed`). Anything it cannot identify with reasonable confidence goes
to `needs_review` — it never guesses calories, prices or expiry dates.
FRIDAY joins Ollama's `ai-core_ai-core` network and mounts the
dashboard data volume read-only; full flow + safety rules in
`docs/agents-design.md` (Phase 2).

**Phase 3 — thought logs, crew talk, Ask FRIDAY, Agents hub.** FRIDAY
logs every check/action as a thought triple (why / what she did / what
happened, in plain English) on `agent_events`; a healthy round logs one
calm line. Agents talk on `agent_messages` — FRIDAY hands off to JARVIS
when she can't fix something, to DUM-E when queue work is waiting. The
Agents tab is a mission-control hub: five agent cards with connector
chips, FRIDAY health gauges (computed live, nothing faked), a node
graph whose edges glow when a message passes between two agents, an
"Ask FRIDAY" box (she polls the `agent_tasks` inbox every 60 s and
answers restarts, status, disk/memory/load, certs, queue status, or
what she's doing — anything else gets a polite decline listing what
she CAN do), and two columns below: the live conversation feed and
FRIDAY's thought log. The tab polls `GET /api/hub` every 10 s and
updates in place. Full design + deploy steps in
`docs/agents-design.md` (Phase 3); migration 004.

## Files

| File | What it is |
|---|---|
| `app.py` | Thin shim — re-exports `app` from the `dashboard/` package so `python app.py` and `import app` (tests) keep working |
| `dashboard/` | The app, as a package (see [Layout](#layout-modular-refactor) below) |
| `dashboard/config.py` | Env vars, paths, enums, limits, donut colours |
| `dashboard/copy.py` | **All** user-facing text: seed notes, template copy (`TEMPLATE`), error strings (`ERR_*`) |
| `dashboard/seeds.py` | Seed rows (accounts, budgets, agents, work days) — notes referenced from `copy.py` |
| `dashboard/db.py` | SQLite connect / init / settings / existence checks |
| `dashboard/util.py` | Number/date/time formatting helpers |
| `dashboard/services/` | Business logic: `finance.py` (budgets, transactions, transfers), `work.py`, `calories.py`, `groceries.py`, `agents.py` |
| `dashboard/auth.py` | Session login + API-key auth + `api_error` |
| `dashboard/routes/web.py` | Session UI routes (`/dashboard`, form posts, edit pages) |
| `dashboard/routes/api.py` | JSON API routes (`/api/*`, key auth) |
| `dashboard/flask_app.py` | Creates the Flask app, teardown, context processor (`copy`, `donut_colors`) |
| `seed.py` | Imports `calories-log.xlsx` into the DB (openpyxl) |
| `schema.sql` | Table definitions, shared by app + seed (v7 schema) |
| `migrations/001_link_purchases_groceries.sql` | v1 → v2 migration (idempotent) |
| `migrations/002_agents_queue.sql` | v2 → v3 migration: agents, agent_events, upload_queue (idempotent) |
| `migrations/003_upload_queue_files.sql` | v3 → v4 migration: upload_queue description/files/result_summary columns (idempotent) |
| `migrations/004_agent_talk.sql` | v3 → v4 migration: agent_messages + agent_tasks, agent_events reason/detail (idempotent) |
| `migrations/005_work_tracking.sql` | v4 → v5 migration: work_days + payslips (idempotent) |
| `migrations/006_budgets_balances.sql` | v5 → v6 migration: accounts + budgets + transfers, transactions.account_id (idempotent) |
| `migrations/007_payment_method.sql` | v6 → v7 migration: transactions.payment_method, payment_path, reward_rate (idempotent) |
| `migrations/migrate.py` | Runner for the migrations (guards + verification) |
| `docs/copy-audit.md` | Content audit: the generic-copy rule, what changed, what was deliberately not changed |
| `docs/agents-design.md` | The five-agent design: roster, brainboard, FRIDAY, safety rules |
| `agents/friday/` | FRIDAY service: `friday.py`, `Dockerfile`, `docker-compose.yml`, `requirements.txt` |
| `templates/` | `login.html`, `dashboard.html` (thin shell — head, topbar, tab nav, includes), `tabs/_overview.html`, `tabs/_calories.html`, `tabs/_finance.html`, `tabs/_finance_balances.html`, `tabs/_finance_bills.html`, `tabs/_groceries.html`, `tabs/_work.html`, `tabs/_agents.html`, `tabs/_uploads.html`, `modals/_add_record.html`, `modals/_settings.html`, `modals/_add_entry.html`, `modals/_add_grocery.html`, `modals/_add_workday.html`, `modals/_add_payslip.html`, `modals/_upload.html`, `modals/_edit_budget.html`, `modals/_edit_transaction.html`, `_scripts.html` (inline JS), `_styles.html` (design system), `_icons.html` (inline SVG icons); plus the standalone edit pages `edit_entry.html`, `entry_form.html`, `workday_form.html`, `edit_workday.html`, `payslip_form.html`, `edit_payslip.html` |
| `requirements.txt` | Flask, Waitress, openpyxl |
| `Dockerfile` | `python:3.12-slim` image, serves on 8080 |
| `docker-compose.yml` | Deploy copy for `~/stacks/dashboard/` on the VPS |
| `.env.example` | Env vars to fill in (never commit a real `.env`) |

**No secrets in this repo.** API key, web password and session secret come
from env vars only. **No user data in this repo either** — the SQLite DB and
the `.xlsx` live only in the container volume / on the machine that runs the
seed; `.gitignore` excludes `*.db`, `*.xlsx`, `.env` and `data/`.

## Layout (modular refactor)

The app is a package, not a monolith, so a change touches one small file:

- **Copy:** change text in `dashboard/copy.py` only (`TEMPLATE` for
  rendered copy, `ERR_*` for error strings — web strings end with a
  period and are capitalised, API strings are lowercase without one).
  Templates reference it as `{{ copy.<key> }}`; the context processor
  in `flask_app.py` injects `copy` (and `donut_colors`) into every
  template. Copy rule: generic and stable, important info only, less
  text / more organised info — see `docs/copy-audit.md`.
- **A route:** add the handler in `dashboard/routes/web.py` (session
  UI) or `dashboard/routes/api.py` (JSON API) — both decorate the
  shared `app` imported from `flask_app.py`; importing
  `dashboard.routes` registers everything. No blueprints (they would
  change `url_for` endpoint names). Business logic goes in
  `dashboard/services/`, never in a route.
- **A tab or modal:** one partial per tab under `templates/tabs/`,
  one per modal under `templates/modals/`; `templates/dashboard.html`
  is only the shell (head, topbar, nav, includes). Jinja `{% include %}`
  shares context, so partials see the same variables.
- **Replaceable components:** the Finance balances section is
  `templates/tabs/_finance_balances.html` (scoped classes
  `.bal-*`), and Bills & Subscriptions is
  `templates/tabs/_finance_bills.html` — cards **plus** their edit
  panels, so the whole section can be redesigned without touching
  anything else. The bills section is data-driven; no personal bills
  are hardcoded (see `docs/copy-audit.md`).
- **Design tokens:** `templates/_styles.html` `:root` holds colours,
  spacing (`--space-1`…`--space-6`), radii (`--r-*`, `--pill`),
  shadows and `--card-pad`. A visual change is one token edit; values
  are identical across light/dark unless the dark block overrides them.
- **Seeds:** `dashboard/seeds.py` holds the seed rows, but
  `migrations/migrate.py` carries its own literal copy of the same
  seed (it must work standalone) — keep the two in sync by hand.

## Configuration (env vars)

| Var | Required | Purpose |
|---|---|---|
| `DASHBOARD_API_KEY` | yes | Key for all `/api/*` calls (`X-Api-Key` header) |
| `DASHBOARD_PASSWORD` | yes | Password for the web UI login page |
| `DASHBOARD_SECRET_KEY` | **required** | Flask session secret — the app refuses to start without it (it used to fall back to a random per-start secret, silently resetting every login on restart) |
| `DASHBOARD_DB` | no | SQLite path (default `/data/dashboard.db` in Docker, `./data/dashboard.db` locally) |
| `PORT` | no | Listen port (default `8080`) |

Generate values with: `openssl rand -hex 32`

## Deploy on the VPS

Use the deploy script — it backs up the live DB first (SQLite
`.backup` API, so the copy is consistent), then pulls, rebuilds
**before** migrating (the migration code is baked into the image),
migrates, and smoke-tests (`/login` 200, `/api/summary` 200,
`PRAGMA user_version`). On any failure it rolls back to the backup
plus the previous git commit and re-runs the smoke test.

```bash
# on the VPS, in ~/stacks/dashboard/
./scripts/deploy.sh [label]   # label defaults to "deploy"; the backup
                              # is /data/dashboard.db.bak-<date>-<label>
```

The manual steps below are what the script does; prefer the script.
First-time setup only:

```bash
# on the VPS, in ~/stacks/dashboard/
cp .env.example .env    # first time only, then edit .env with real values
docker compose up -d --build
```

The app is reachable **only over Tailscale**: http://100.86.98.93:8080
(plain HTTP over the private tailnet; the port is bound to the Tailscale
IP, never to the public interface). Sign in with `DASHBOARD_PASSWORD`.

### Auth hardening (first tier)

- Session cookies are `HttpOnly`, `SameSite=Lax`; `Secure` stays off
  because the dashboard is plain HTTP over the Tailscale tailnet only
  — `Secure` would stop the cookie being sent at all. TLS on the
  tailnet is the future fix for sniffing.
- `DASHBOARD_SECRET_KEY` is required at startup (see the env table).
- Login is rate-limited: 5 failed attempts per IP per 15 minutes,
  then 429; the window always expires, so nobody is locked out for good.
- Every web form carries a per-session CSRF token, checked on
  browser POSTs to web routes. The JSON API (`X-Api-Key`) is not in
  scope for CSRF. Non-browser clients (no `Origin`/`Referer` header,
  e.g. curl and the older test suites) are allowed through token-less;
  strict token-always enforcement is the follow-up once those suites
  fetch the token from a rendered form.
- SQLite connections set `busy_timeout=30000` (30 s) and Waitress
  runs with an explicit `threads=8` — enough for one user plus FRIDAY
  and the sync scripts; SQLite serialises writers, so more threads
  would only queue on the DB lock.

### Seed the calorie log (one-off)

The Excel log is user data and is not in the repo. Copy
`calories-log.xlsx` onto the VPS (any path, e.g. `/tmp/`), then:

```bash
docker compose exec dashboard python seed.py /tmp/calories-log.xlsx
```

This imports the 3 entries from 29 Nov 2026 (1,599 kcal total) with all
their detail, and seeds the Rent (YPP Lettings, due 1st) and Council Tax
(due 17th) bills with amounts unset. Re-running the seed is safe — it skips
the import if entries already exist (`--force` to re-import). Groceries
start empty.

### Upgrade a live v1 database to v2 (migration)

The live DB (created by v1) needs migration 001. **Back up first** —
the new image contains the migration files, so build first, then migrate
against the running container:

```bash
cd ~/stacks/dashboard
git pull
docker cp dashboard:/data/dashboard.db ./dashboard.db.bak-20261130
docker compose up -d --build      # new image (contains migrations/)
docker compose exec dashboard python migrations/migrate.py
docker compose exec dashboard python -c "
import sqlite3; c = sqlite3.connect('/data/dashboard.db')
print('entries:', c.execute('SELECT COUNT(*) FROM calorie_entries').fetchone()[0])
print('groceries:', c.execute('SELECT COUNT(*) FROM grocery_items').fetchone()[0])
print('version:', c.execute('PRAGMA user_version').fetchone()[0])"
```

No restart is needed after the migration (the app opens a fresh DB
connection per request). If anything looks wrong, restore the backup:

```bash
docker compose stop dashboard
docker cp ./dashboard.db.bak-20261130 dashboard:/data/dashboard.db
docker compose up -d
```

`migrate.py` is idempotent and verifies itself: it skips steps already
applied, stamps `PRAGMA user_version = 1`, and asserts the row counts of
`calorie_entries`, `transactions`, `bills` and `settings` are unchanged.
Re-running it after a successful migration prints "Already at v2".

## Run locally (development / testing)

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
export DASHBOARD_DB=$PWD/data/dashboard.db
export DASHBOARD_API_KEY=dev-api-key-change-me DASHBOARD_PASSWORD=dev-password-change-me DASHBOARD_SECRET_KEY=dev-secret-change-me
python seed.py /path/to/calories-log.xlsx   # optional, seeds the 3 entries
python app.py                               # http://127.0.0.1:8080
```

## Web UI

- **Login** — single user, `DASHBOARD_PASSWORD`, session cookie.
  Unauthenticated requests to `/dashboard` redirect to `/login`.
- **Overview** — latest day (kcal, macros, £ listed / £ paid, vs target),
  groceries in stock, **Expiring soon** panel (expired / today / tomorrow /
  this week), recent-days kcal chart, money spent this month vs monthly
  budget, recent transactions, recurring bills. Light/dark theme toggle
  (top right, remembered per browser).
- **Calories** — log grouped by day with day totals; each entry expands to
  full detail (macros, extras, allergens, source notes) plus the linked
  purchase when set; search box filters entries; add (via the "Add
  entry" pop-up) / edit / delete, with a "Linked purchase" dropdown on
  the form. Time eaten only — no order number, no order time (per the
  user's rule).
- **Finance** — **daily-remaining hero cards** (Combined £5/day and
  Personal £2.50/day: left today in large type, spent-of-target bar,
  pot balance, days left, rollover due), a **balances card** with a
  pot-allocation donut and a per-account list (no balance editing —
  balances only move via recorded transactions and transfers),
  **Budget cards** for the current period ("30 Nov – 27 Dec 2026
  (salary 28th)": today spent vs daily target, period spent, days
  left, rollover due) each with an Edit button that opens an edit
  panel, **Transfers** (recent list, scrollable), the transaction list
  with a **Paid from** column, an edit icon per row (one shared edit
  panel; amount/account changes refund the old deduction and apply the
  new one, so balances stay in step) and delete (deleting gives the
  money back to the account that paid; scrollable, newest first); each transaction
  shows the food eaten from it and the grocery items bought on it;
  budgets by category, and bills as display cards with an Edit button
  per bill. New records go through the **"Add record"** pop-up (Payment
  and Transfer tabs); settings live in the **Settings pop-up** (gear in
  the tab header).
- **Groceries** — add items via the "Add item" pop-up (name, quantity,
  unit, store, price, expiry date, storage, linked shopping trip);
  list sorted soonest-expiry first, filterable by status (Fresh / Used
  / Expired) with a search box; each item shows a days-left badge (red =
  expired/today, amber = soon, green = comfortable) and one-click "Used"
  / "Expired" / delete.
- **Work** — summary cards (this week work-only hours vs the 37.5 h
  contract with short/over, this month days + work/break hours,
  upcoming transport cover x/y), a **Needs a ticket** panel listing
  upcoming work days without a ticket, a week-by-week table for the
  selected month (work hours vs contract per ISO week), the work-days
  table (date, weekday, shift, break, work hours, transport badge +
  booking ref + linked finance transaction, notes) with add (via the
  "Add work day" pop-up) / edit / delete, and the payslip section
  (empty state until the first payslip arrives) with an
  "Add payslip" pop-up for all payslip fields.
- **Agents** — mission-control hub (phase 3): five personified agents
  (JARVIS / EDITH / FRIDAY / DUM-E / U) with live status from their own
  heartbeats, connector chips, FRIDAY health gauges, a node graph whose
  edges glow when a message passes, an "Ask FRIDAY" box with open tasks
  + replies, and two columns — the live conversation feed and FRIDAY's
  thought log. Polls every 10 s, updates in place.
- **Uploads** — upload 1–10 photos + a description + a kind (food /
  groceries / receipt / other / auto) via the "Upload photos" pop-up;
  FRIDAY analyses them with the local vision model and logs the results
  into Calories / Finance / Groceries. The queue list underneath shows
  each item's photos, status and what FRIDAY found — items it couldn't
  identify say so instead of being guessed.

## JSON API (for JARVIS)

All `/api/*` routes require header `X-Api-Key: <DASHBOARD_API_KEY>`.
Without it (or with a wrong key) they return `401 {"error": ...}`.

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/api/calories[?date=YYYY-MM-DD]` | List calorie entries (incl. `purchase_id`) |
| `POST` | `/api/calories` | Add an entry (JSON; requires `entry_date`, `item`, `kcal`; any other column accepted, incl. `purchase_id` — rejected with 400 if the purchase does not exist) |
| `PATCH` | `/api/calories/<id>` | Edit an entry — only the keys present change; required fields must stay filled, linked purchase must exist; unknown id → 404 |
| `DELETE` | `/api/calories/<id>` | Delete an entry; unknown id → 404 |
| `GET` | `/api/transactions[?month=YYYY-MM]` | List transactions |
| `POST` | `/api/transactions` | Add a transaction (JSON; requires `merchant`, `amount`; `date`, `category`, `account`, `note` optional; `account_id` required when amount > 0 (400 without one — no spending without an account; £0 rows need none) — when given it must exist and the amount is deducted from that account's balance; the text `account` label is filled from the account's name when not supplied; `payment_method`, `payment_path`, `reward_rate` optional — card tapped, full route, cashback % that applied) |
| `PATCH` | `/api/transactions/<id>` | Edit a transaction — only the keys present change, a key set to null clears that column (`merchant`, `amount`, `tx_date`, `category`, `account`, `account_id`, `payment_method`, `payment_path`, `reward_rate`, `note`); amount / account changes refund the old deduction and apply the new one in the same commit, so balances stay in step; the `account` label follows the account unless one is given explicitly; unknown id → 404, empty body → 400 |
| `DELETE` | `/api/transactions/<id>` | Delete a transaction — the money goes back to the account that paid; linked food / grocery items are unlinked, not deleted; unknown id → 404 |
| `GET` | `/api/accounts` | List accounts (name, type, balance, currency) |
| `POST` | `/api/accounts` | Add an account (JSON; requires `name`; `type` one of main/savings/credit/linked/wallet, `balance`, `currency`, `notes` optional; duplicate name → 400) |
| `PATCH` | `/api/accounts/<id>` | Partial update (`name`, `type`, `currency`, `notes`); a `balance` field is rejected (400 — balances move through transactions and transfers, never by direct set; correct a wrong balance with a transfer for the difference, noted); duplicate name or invalid type → 400 |
| `DELETE` | `/api/accounts/<id>` | Delete — only when no transaction or transfer references the account (400 otherwise) |
| `GET` | `/api/budgets` | List budgets |
| `POST` | `/api/budgets` | Add a budget (JSON; requires `name`; `categories` comma-separated or a list, `daily_target`, `pot_account_id`, `rollover_account_id`, `period_start`, `period_end`, `notes` optional; unknown pot/rollover account or end before start → 400) |
| `PATCH` | `/api/budgets/<id>` | Partial update (same validation as POST) |
| `DELETE` | `/api/budgets/<id>` | Delete a budget; unknown id → 404 |
| `GET` | `/api/budgets/summary[?today=YYYY-MM-DD]` | Current-period budget state per budget: `daily_target`, `spent_today`, `spent_period`, `remaining_today`, `days_left`, `rollover_due` (null when the budget has no rollover account), plus the effective `period_start`/`period_end` |
| `POST` | `/api/budgets/rollover` | Daily auto-rollover: move each budget's unspent for one day into its rollover pot. JSON `{"day": "YYYY-MM-DD"}` (default: yesterday). Idempotent by date — re-running for the same day moves nothing twice. Returns `{"day": ..., "results": [...]}` with `transfer_id` / `skipped_reason` / `warning` per budget. Intended for the scheduler (`scripts/rollover.py`), not the UI. |
| `GET` | `/api/bills` | List bills & subscriptions, due-day order (each: `name`, `payee`, `amount`, `due_day`, `payment_method` — how it is paid) |
| `POST` | `/api/bills` | Add a bill (JSON; requires `name`; `payee`, `due_day` 1–31, `amount`, `payment_method`, `notes` optional; duplicate name → 400) |
| `PATCH` | `/api/bills/<id>` | Edit a bill — only the keys present change, a key set to null clears that column; name must stay non-empty, due_day 1–31, duplicate name → 400, unknown id → 404 |
| `DELETE` | `/api/bills/<id>` | Delete a bill (nothing references bills, so nothing blocks it); unknown id → 404 |
| `GET` | `/api/transfers` | List transfers, newest first (with from/to account names) |
| `POST` | `/api/transfers` | Move money between accounts (JSON; requires `from_account_id`, `to_account_id`, `amount`; `transfer_date`, `note` optional; from ≠ to, amount > 0, else 400; both balances update atomically; never blocked for insufficient balance — a transfer that takes an account below zero goes through and comes back with a `warning`) |
| `DELETE` | `/api/transfers/<id>` | Undo a transfer — the money moves back (from account refunded, to account debited) and the row is deleted; no edit for transfers, delete + re-add instead; unknown id → 404 |
| `GET` | `/api/groceries[?status=fresh\|used\|expired]` | List grocery items (each with `days_left`) |
| `POST` | `/api/groceries` | Add a grocery item (JSON; requires `name`; `quantity`, `unit`, `purchase_id`, `store`, `price`, `expiry_date`, `storage`, `status`, `notes` optional) |
| `PATCH` | `/api/groceries/<id>` | Partial update (incl. `status`) |
| `POST` | `/api/groceries/<id>/status` | Shortcut: `{"status": "used"}` |
| `DELETE` | `/api/groceries/<id>` | Delete an item |
| `GET` | `/api/groceries/expiring` | Fresh items grouped by urgency: `expired`, `today`, `tomorrow`, `this_week` (in 2–7 days), each item with `days_left`; plus `counts` |
| `GET` | `/api/work-days[?month=YYYY-MM]` | List work days (each with `work_hours`, `onsite_hours`) |
| `POST` | `/api/work-days` | Add a work day (JSON; requires `work_date`; defaults 09:00/17:30/break 60; future dates default `not_covered`, past `unknown`; duplicate date → 400) |
| `PATCH` | `/api/work-days/<id>` | Edit times/break/status/ref/notes; recomputes `work_minutes`; end ≤ start or break ≥ span → 400 |
| `DELETE` | `/api/work-days/<id>` | Delete a work day; unknown id → 404 |
| `GET` | `/api/work-days/summary?month=YYYY-MM` | Days, on-site/break/work hours for the month, per-ISO-week breakdown vs the 37.5 h contract (short/over), plus `needs_ticket` (today-or-later days not covered) |
| `GET` | `/api/payslips` | List payslips, newest month first |
| `POST` | `/api/payslips` | Add a payslip (JSON; requires `pay_month`; all money fields optional; duplicate month → 400) |
| `PATCH` | `/api/payslips/<id>` | Partial update (duplicate month → 400) |
| `DELETE` | `/api/payslips/<id>` | Delete a payslip; unknown id → 404 |
| `GET` | `/api/settings` | All settings as one object (`daily_calorie_target`, `monthly_budget`, `budget_anchor_day`, `contract_hours_per_week`, `category_budgets`, …) |
| `PATCH` | `/api/settings` | Upsert settings — only the keys present change; numeric targets must be numbers when non-blank, `budget_anchor_day` 1–28, `category_budgets` a JSON object (or a JSON string of one); empty body → 400 |
| `GET` | `/api/summary` | Day totals, latest day, spend this month, targets, bills, accounts (list + total), budgets (current-period summary), groceries (`fresh` count + `expiring` counts), grand totals |
| `POST` | `/api/uploads` | Upload photos for the queue (session auth, multipart: `images` + `description` + `kind`; returns the created pending row) |
| `GET` | `/api/queue[?status=]` | List queue items, newest first (with `files` + `file_urls`) |
| `GET` | `/api/queue/pending` | `{"pending": N}` |
| `POST` | `/api/queue/<id>/claim` | `{"agent": "FRIDAY"}` — `pending` → `processing` (atomic; second claim gets 409) |
| `POST` | `/api/queue/<id>/resolve` | `{"status": "done" \| "needs_review" \| "failed", "result_summary": "..."}` — only from `processing` |
| `GET` | `/api/agents` | The agent roster |
| `GET` | `/api/agents/events` | Latest 20 agent events |
| `POST` | `/api/agents/heartbeat` | `{"name", "status", "current_task"}` |
| `POST` | `/api/agents/event` | `{"agent", "level", "event"}` — optional `reason` (why) and `detail` (what she did + what happened) |
| `GET` | `/api/agents/messages` | Latest 30 crew messages |
| `POST` | `/api/agents/message` | `{"from_agent", "to_agent", "kind", "message"}` — both agents must be on the roster (400 otherwise) |
| `GET` | `/api/agents/tasks[?status=]` | List Ask FRIDAY tasks, newest first |
| `POST` | `/api/agents/tasks` | Ask FRIDAY (session auth — the Agents tab form): `{"agent", "request"}`; unknown agent → 404 |
| `POST` | `/api/agents/tasks/<id>/claim` | `{"agent": "FRIDAY"}` — `pending` → `working` (atomic; second claim gets 409) |
| `POST` | `/api/agents/tasks/<id>/resolve` | `{"status": "done" \| "declined", "reply": "..."}` — only from `working` (resolve from `pending` gets 409) |
| `GET` | `/api/hub` | Agents hub bundle for the tab's 10 s poller (session auth): roster, events, messages, tasks, gauges, graph positions + edges |

Example — a burger bought and eaten (purchase linked to food):

```bash
# 1. log the purchase (returns the transaction, note its id)
curl -X POST http://100.86.98.93:8080/api/transactions \
  -H "X-Api-Key: $DASHBOARD_API_KEY" -H "Content-Type: application/json" \
  -d '{"merchant":"Five Guys","amount":9.95,"category":"Takeaway","account":"Revolut Metal"}'
# 2. log the food, linked to that purchase id
curl -X POST http://100.86.98.93:8080/api/calories \
  -H "X-Api-Key: $DASHBOARD_API_KEY" -H "Content-Type: application/json" \
  -d '{"entry_date":"2026-11-30","item":"Cheeseburger","kcal":840,"purchase_id":1}'
```

Example — add a grocery item from a shopping photo:

```bash
curl -X POST http://100.86.98.93:8080/api/groceries \
  -H "X-Api-Key: $DASHBOARD_API_KEY" -H "Content-Type: application/json" \
  -d '{"name":"Chicken breasts","quantity":1,"unit":"pack","store":"Tesco",
       "price":4.50,"expiry_date":"2026-12-03","storage":"fridge","purchase_id":2}'
```

Example — what is expiring (for the scheduled daily reminder):

```bash
curl -s http://100.86.98.93:8080/api/groceries/expiring \
  -H "X-Api-Key: $DASHBOARD_API_KEY"
# {"today": "2026-11-30", "groups": {"expired": [...], "today": [...],
#  "tomorrow": [...], "this_week": [...]}, "counts": {...}}
```

## Helper scripts

`scripts/add_transaction.py` adds one transaction via the API in one
command — same SSH-to-VPS path as `scripts/gmail_payment_sync.py`
(key read from `~/stacks/dashboard/.env` on the VPS, never on this VM).
Dry run by default; `--post` sends it.

```bash
python scripts/add_transaction.py "SpiceMarket" 5.00 --post
python scripts/add_transaction.py "Uber" 0.00 --date 2026-12-01 \
    --category Transport --account-id 4 --card Zilch \
    --path "Zilch -> PayPal+ -> Revolut Savings" --reward-rate 2 --post
python scripts/add_transaction.py --accounts   # list accounts (id, name, balance)
```

`scripts/gmail_payment_sync.py` is the Gmail → dashboard payment sync
(dry run by default, `--post` to write; see `docs/payment-automation.md`).

`scripts/rollover.py` runs the daily auto-rollover — one call moves
each budget's unspent for a completed day into its rollover pot
(`POST /api/budgets/rollover`, default day: yesterday). Idempotent
by date, safe to re-run. Run it once a day after midnight, before he
wakes (recommended: 00:30 Europe/London).

```bash
python scripts/rollover.py                  # roll yesterday
python scripts/rollover.py --day 2026-12-01
```

## API-first rule

Every routine data change goes through the API — never raw SQL.
Accounts, budgets, bills, settings, work days, payslips, groceries,
calories, transactions and transfers all have `GET` + `POST` +
`PATCH`/`DELETE` where the operation makes sense (see the table above).
The one deliberate gap: transfers have no `PATCH` — a transfer is
undone with `DELETE /api/transfers/<id>` (money moved back) and
re-added, so a half-edited transfer can never leave balances wrong.
The browser UI uses the session web forms (`POST /bills/add`,
`POST /bills/<id>`, `POST /transactions/<id>`, …) with the same
validation — the browser has no API key, so it cannot call the
key-auth API directly; scripts and agents use the API.

## Verified locally (2026-11-30, this VM — v2)

Tested by running the app directly (no Docker on this VM — see below).
Full suite: **67 checks, all passing** (`/tmp/migtest/test_app.py`,
test DBs only in `/tmp`, nothing left running).

- **Migration (v1 → v2):** built a v1 DB from the real spreadsheet
  (3 entries / 1,599 kcal, 2 bills, 3 settings, 0 transactions),
  ran `migrations/migrate.py` — all 5 steps applied, second run is a
  clean no-op ("Already at v2", `user_version = 1`). After migration:
  all 3 entries intact with all columns (595 / 268 / 736 kcal, Popeyes
  NULL sub-nutrients preserved), `purchase_id` column present (NULL on
  old rows), `grocery_items` table present and empty, all 5 indexes
  present, bills/settings/transactions counts unchanged, WAL mode on.
- **Seed** still imports exactly 3 entries / 1,599 kcal, macros 55g
  protein / 212g carbs / 56g fat, £9.64 listed / £0.00 paid, with all
  ~37 columns preserved. Re-running the seed skips; `--force` re-imports.
- **Login/UI:** wrong password rejected, correct password sets a session
  cookie; `/dashboard` without a cookie redirects to `/login`. Dashboard
  renders all 4 tabs; Overview shows 29 Nov 1,599 kcal, bills (Rent /
  Council Tax, amounts unset), the Expiring soon panel, and the seeded
  entries appear in the Calories tab with full expandable detail.
- **Purchase linking:** `POST /api/transactions` (Five Guys burger,
  £9.95) → 201; `POST /api/calories` with `purchase_id` → 201 and the
  entry stores it; unknown `purchase_id` → 400. The calorie detail shows
  "Bought as Five Guys · £9.95", and the Finance transaction shows
  "Eaten from this: Cheeseburger (840 kcal)".
- **Groceries:** 7 items added via the API (expiry yesterday / today /
  tomorrow / +5 days / +30 days / none / used-today). `GET
  /api/groceries/expiring` grouped them exactly right — expired [Milk],
  today [Chicken breasts], tomorrow [Yogurt], this week [Cheddar cheese]
  — with correct `days_left` (-1 / 0 / 1 / 5); the +30-day, no-expiry and
  used items were correctly excluded. `PATCH` status, `POST
  /api/groceries/<id>/status`, `DELETE`, `?status=` filter, and the
  UI form posts (add item, mark used) all verified; the Overview panel
  and Groceries tab update accordingly. `/api/summary` carries the new
  `groceries` block (fresh count + expiring counts).
- **API auth:** 401 without key and with a wrong key on every endpoint.
- **Fresh empty DB:** the app creates all 5 tables on first start and
  seeds the 2 bills + 3 default settings; summary returns a clean empty
  state; WAL mode confirmed.
- **Edit page** renders with the "Linked purchase" dropdown populated
  from transactions.

**Not tested here:** `docker build` / `docker compose up` — Docker is not
installed on this VM. The Dockerfile and compose file are provided and the
compose file parses as valid YAML (service `dashboard`, port published
only as `100.86.98.93:8080:8080`, named volume `dashboard_data`). Build it
on the VPS (`docker compose up -d --build`) before first use.

## Verified locally (2026-11-30, this VM — v4 / phase 3)

Full suite: **93 checks, all passing** (`tests/test_phase3.py`, test
DBs only in `/tmp`, nothing left running). Phase 2 suite re-run as
regression: **83/83 passing** (two of its assertions updated for the
new migration target v4 — see below).

- **Migration (v3 → v4):** built a v3-shaped DB (v4 schema minus the
  phase-3 objects, user_version 3, 3 entries / 1,599 kcal, 2 bills,
  3 settings, 5 agents), ran `migrations/migrate.py` — user_version 4,
  all counts preserved, `agent_messages` + `agent_tasks` created,
  `agent_events` gained `reason` + `detail`; second run is a clean
  no-op ("Already at user_version 4").
- **Message API:** empty at start; unknown from/to agent → 400; bad
  kind → 400; missing key → 401; FRIDAY → JARVIS handoff → 201 and
  listed back.
- **Task API:** POST without a session redirects to login; empty
  request → 400; unknown agent → 404; valid POST (session) → 201,
  pending, requested_by Wenura; claim with unknown agent → 400;
  claim → working; double-claim → 409; bad resolve status → 400;
  resolve → done with reply; resolve again → 409; resolve from
  pending → 409; claim unknown id → 404; bad status filter → 400.
- **Task parsing (16 cases, pure function):** restart jellyfin /
  dashboard / portainer / open-webui (both spellings) map to the right
  service/container; disk/memory, queue, certs, status, "what are you
  doing?" map to their intents; "book me a flight to Paris" and "" map
  to unknown.
- **FRIDAY handle_task (SSH off, no Docker):** restart docker →
  declined ("would cut my own connection"); restart tailscaled →
  declined; unknown request → declined with the capability list;
  "what are you doing?" / queue / disk → done with plain-English
  replies; restart jellyfin with no SSH → done with an honest "no
  SSH" reply (nothing executed); every handled task posted a reply
  message to JARVIS and a thought-triple event with reason + detail;
  `poll_tasks()` resolved two pending tasks on its own.
- **Thought triples + calm line:** a healthy `run_check` (canned
  healthy disk/memory/load — this VM's real memory is 92% used, which
  correctly trips the memory warning instead) logs exactly one calm
  line with reason + detail ("Checked: …"), no per-command SSH noise
  in the feed, no alert-level events; the hub gauges count the calm
  line as one check run. `POST /api/agents/event` stores reason +
  detail.
- **Agents hub render:** `/dashboard?tab=agents` 200 with all five
  agents, the node graph (5 nodes, 6 edges), conversation feed,
  thought log, Ask FRIDAY box, health gauges and connector chips;
  `GET /api/hub` (session auth) returns the full bundle; without a
  session it redirects to login. Inline JS passes `node --check`.
- **Phase 1–2 regression:** Uploads tab renders, `/api/summary`
  returns 3 entries / 1,599 kcal, phase-2 suite 83/83.

Two real bugs were caught by these tests and fixed: FRIDAY posted
task replies with `kind="reply"`, which the message endpoint rejected
(400) because `MESSAGE_KINDS` didn't include it — `"reply"` is now a
valid kind. And the phase-2 suite's migration assertions still
expected user_version 3 — updated to 4.

**Not tested here:** the FRIDAY Docker build (`docker compose -f
agents/friday/docker-compose.yml up -d --build`) and the real
llava/dolphin-mistral models — no Docker on this VM. Build FRIDAY on
the VPS at deploy time. Host-service/container restarts were exercised
only as far as their guard paths here (declined / unavailable); the
live restart paths were hand-tested on the VPS in phases 1–2.

## Verified locally (2026-11-30, this VM — v5 / work tracking)

Full suite: **58 checks, all passing** (`tests/test_work.py`, test DBs
only in `/tmp`, nothing left running). Phase 2 suite re-run as
regression: **84/84 passing**; phase 3 suite: **94/94 passing**.

- **Migration (v4 → v5):** built a v4-shaped DB (v5 schema minus the
  work tables, user_version 4, 2 calorie entries, 7 transactions incl.
  the 6 December tickets, 1 grocery item, 5 agents), ran
  `migrations/migrate.py` — user_version 5, all existing counts
  preserved, 10 work days seeded (all 09:00–17:30 / break 60 / work
  450), 25 Nov unknown with the first-day note, 26–28 Nov covered
  with refs and unlinked, December days linked to their matching
  transactions by booking ref; second run is a clean no-op
  ("Already at user_version 5").
- **Hours math:** Nov 4 days / 30.0 h work / 4.0 h break / 34.0 h on
  site, week 48 −7.5 h vs the 37.5 h contract; Dec 6 days / 45.0 h /
  6.0 h / 51.0 h, week 49 exactly 37.5 h (0.0 difference), week 50
  7.5 h (−30.0 h).
- **Work-days API:** no key → 401; duplicate date → 400; end ≤ start
  → 400; break ≥ span → 400; future date defaults `not_covered`,
  past date defaults `unknown`; PATCH break 60 → 30 recomputes
  work_minutes 480; PATCH bad times → 400; PATCH missing id → 404;
  summary endpoint matches the pure-function math and `needs_ticket`
  holds the future uncovered day but no covered day.
- **Payslips API:** starts empty; POST → 201 with figures stored;
  duplicate month → 400; missing `pay_month` → 400; PATCH updates
  net_pay; PATCH missing id → 404.
- **Work tab render:** `/dashboard?tab=work` 200 with summary cards,
  the Needs a ticket panel, the seeded CX5496LN ref, the 25 Nov
  Unknown row, the Dec week table (W49 at 37.5 h), the payslip
  section, and both edit pages; the web add-day form posts and the day
  appears via the API with the future default.

The phase-2 and phase-3 suites' migration assertions still expected
user_version 4 (and 3 settings) — updated to 5 (and 4 settings: the
new `contract_hours_per_week`), plus a 10-work-days check in each.

**Not tested here:** the Docker build — Docker is not installed on
this VM and there is no GPU. Build the image on the VPS at deploy
time (rebuild the container before running the migration — the code
is baked into the image).

## Verified locally (2026-11-30, this VM — v7 / payment method + rewards)

Full suite: **121 checks, all passing** (`tests/test_budgets.py`, test DBs
only in `/tmp`, nothing left running). Regression re-run: phase 2 suite
**85/85 passing**, phase 3 suite **95/95 passing**, work suite **58/58
passing** (the phase-2/phase-3/work suites' migration assertions were
updated to expect user_version 7 and 7 settings, plus a 10-accounts /
2-budgets check in each).

**UI redesign (v6, no data-model change):** the budgets suite grew from
86 to 108 checks — the web balance-edit checks were replaced by new-UI
coverage: no balance-edit form or "Set balance" anywhere on the Finance
tab and the old web `POST /accounts/<id>` route returns 404; the
Add-record modal is present with Payment + Transfer tabs and both form
actions; the daily-remaining hero and the balances donut render; the
Settings pop-up is present with one sub-panel per page (7 panels) and
gear shortcuts on every tab; budget + bill edit panels exist; all lists
are scrollable; the settings form posts and returns to the right tab and
stores the monthly budget; the web `POST /budgets/<id>` edit stores and
restores the daily target (404 for a missing budget); Calories,
Groceries, Work and Uploads tabs render with their add-form modals
(and the upload form keeps its `id="upload-form"` so FRIDAY's JS still
binds). A render check on a fresh v6 DB confirmed the donut gradient
(`conic-gradient(#4f46e5 0% 99.9%, …)`) and all 11 modals present.

- **Migration (v5 → v7):** built a v5-shaped DB (v7 schema minus the
  v6+v7 objects, user_version 5, 2 calorie entries, 10 transactions incl.
  the 6 December tickets + the dosa + 3 budget-math rows, 1 grocery
  item, 5 agents, 10 work days, bills Rent £929 / Council Tax £198),
  ran `migrations/migrate.py` — user_version 7, all existing counts
  preserved, bills amounts untouched, 10 accounts seeded with the
  consolidated balances (Savings £2,195.71, every other account £0.00
  except PayPal £1.54), 2 budgets seeded (Personal £2.50/day on Work
  food, pot Personal; Combined £5.00/day on Groceries/Eating out/
  Takeaway, pot Combined, rollover Combined Extra), 0 transfers
  (the planned top-ups are NOT pre-applied), 3 budget settings
  (anchor 28, 2026-11-30 → 2026-12-27), `transactions.account_id`
  column added with all existing rows NULL, plus the v7 payment
  columns (`payment_method`, `payment_path`, `reward_rate`) added
  with all existing rows NULL; second run is a clean
  no-op.
- **Period math:** anchor period for 30 Nov is 28 Nov → 27 Dec; for
  28 Dec it is 28 Dec → 27 Jan; the stored stub period (30 Nov →
  27 Dec) wins while today is inside it and rolls to the anchor period
  once it ends.
- **Summary math:** the dosa case — Combined today £5.00 of £5.00,
  £0.00 left, 27 days left, rollover £0.00; Personal today £2.00 of
  £2.50, £0.50 left, no rollover account. A 3 Dec view: Combined
  period £10.00 (5+2+3), rollover £5.00 (£0 on 30 Nov + £3 on 1 Dec +
  £2 on 2 Dec), today £0.00, 24 days left.
- **Accounts API:** no key → 401; POST → 201; duplicate name → 400;
  invalid type → 400; missing name → 400; PATCH balance; PATCH invalid
  type → 400; PATCH missing id → 404; DELETE referenced → 400,
  unreferenced → 200, missing → 404.
- **Transfers API:** the two planned top-ups posted live — £67.50
  Savings → Personal Budget (Savings £2,128.21, Personal £67.50) and
  £135.00 Savings → Combined Budget (Savings £1,993.21, Combined
  £135.00); from == to, zero, negative, empty-pot (insufficient
  balance) and unknown-account transfers all → 400; the list shows
  both with from/to names.
- **Transactions + accounts:** POST with `account_id` → 201, the text
  label filled from the account name, Savings deducted £1,993.21 →
  £1,991.71; unknown `account_id` → 400; no `account_id` → no balance
  change. `/api/summary` carries the accounts block (total £2,197.25)
  and the budgets block.
- **Payment fields (v7):** POST with `payment_method` "Zilch",
  `payment_path` "Zilch → PayPal+ → Revolut Savings",
  `reward_rate` 2.0 → 201 with all three stored, and `GET
  /api/transactions` returns them; a negative `reward_rate` → 400;
  transactions created without them store NULLs. The web
  add-transaction form takes the same three fields (Curve, 0.5% on a
  £10.00 shop). The Finance tab shows the "How paid" column with the
  path and the earned amount — "Rewards £2.00 (2%)" for the Zilch row,
  "Rewards £0.05 (0.5%)" for the Curve row — and the Card field's
  datalist offers both cards used before.
- **Finance tab render:** `/dashboard?tab=finance` 200 with the
  balances table (grouped by type, total, inline balance edit), the
  budget cards with the "30 Nov – 27 Dec 2026 (salary 28th)" label,
  the transfer form, the "Paid from" column and the account dropdown;
  the web transfer form moves money (£5.00 Combined → Main), the web
  add-transaction form deducts from the chosen pot (Personal £67.50 →
  £65.50, shown as paid from Revolut Personal Budget), the web delete
  refunds it (£65.50 → £67.50), and the web balance edit stores.

**Not tested here:** the Docker build — Docker is not installed on
this VM and there is no GPU. Build the image on the VPS at deploy
time (rebuild the container before running the migration — the code
is baked into the image).

## Notes / known limits (v6)

- No 2FA — single password + Tailscale-only access is the boundary.
  (Tailscale is the network-level gate; the password is the app-level gate.)
- The upload queue (user uploads photos on the site for FRIDAY to
  analyse) is live in phase 2 — see the Uploads tab and
  `docs/agents-design.md` (Phase 2).
- The Agents hub (phase 3) polls `GET /api/hub` every 10 s while the
  Agents tab is open; the other tabs never poll. FRIDAY's task inbox is
  polled by FRIDAY herself every 60 s — a task asked from the tab takes
  up to a minute to be picked up, plus execution time.
- FRIDAY never restarts `docker` or `tailscaled` on request — either
  would cut her own connection. Those two need a human.
- "Money this month" uses the server's current calendar month.
- Weekday is auto-derived from the date when not supplied.
- Expiry urgency uses the server's current date; items with no expiry date
  never appear in the expiring groups.
- Deleting a transaction unlinks (sets NULL) its food and grocery items —
  the items themselves are kept.
- Work days: the date is the day's identity — the edit form never
  changes it (a day is deleted and re-added if the date was wrong).
  Transport defaults are by date (future → `not_covered`, past →
  `unknown`); 25 Nov 2026 stays `unknown` because no ticket record
  exists for it — never invent one.
- Budgets: periods anchor to the salary date (the 28th) via the
  `budget_anchor_day` setting; the first period is the 30 Nov → 27 Dec
  2026 stub. Rollover counts completed days only (period start ..
  yesterday) — today never rolls over. A transaction posted with an
  `account_id` deducts immediately, with no balance check (only
  transfers check the from-balance); deleting the transaction refunds
  it. Seeded balances are already post-spend, so the migration never
  re-deducts existing transactions — and the planned pot top-ups are
  recorded as transfers, never baked into the seed.
