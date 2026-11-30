# Dashboard — self-hosted calories + finance tracker

A single-container web app that replaces the Muse-hosted 3-page dashboard with
a standalone app + real database. One page, three tabs: **Overview**,
**Calories**, **Finance**. Data lives in a SQLite file on the VPS only.

## Stack

- Python 3.12 + Flask, served by Waitress (single container, no build step)
- SQLite (`sqlite3` stdlib) — tables: `calorie_entries`, `transactions`,
  `settings`, `bills` (see `schema.sql`)
- No JavaScript framework, no external assets — plain server-rendered pages
  with a small amount of vanilla JS (tab switching, live search)

## Files

| File | What it is |
|---|---|
| `app.py` | The whole web app + JSON API |
| `seed.py` | Imports `calories-log.xlsx` into the DB (openpyxl) |
| `schema.sql` | Table definitions, shared by app + seed |
| `templates/` | `login.html`, `dashboard.html`, `edit_entry.html`, `entry_form.html` |
| `requirements.txt` | Flask, Waitress, openpyxl |
| `Dockerfile` | `python:3.12-slim` image, serves on 8080 |
| `docker-compose.yml` | Deploy copy for `~/stacks/dashboard/` on the VPS |
| `.env.example` | Env vars to fill in (never commit a real `.env`) |

**No secrets in this repo.** API key, web password and session secret come
from env vars only. **No user data in this repo either** — the SQLite DB and
the `.xlsx` live only in the container volume / on the machine that runs the
seed; `.gitignore` excludes `*.db`, `*.xlsx`, `.env` and `data/`.

## Configuration (env vars)

| Var | Required | Purpose |
|---|---|---|
| `DASHBOARD_API_KEY` | yes | Key for all `/api/*` calls (`X-Api-Key` header) |
| `DASHBOARD_PASSWORD` | yes | Password for the web UI login page |
| `DASHBOARD_SECRET_KEY` | recommended | Flask session secret (random per start if unset — logins reset on restart) |
| `DASHBOARD_DB` | no | SQLite path (default `/data/dashboard.db` in Docker, `./data/dashboard.db` locally) |
| `PORT` | no | Listen port (default `8080`) |

Generate values with: `openssl rand -hex 32`

## Deploy on the VPS

```bash
# on the VPS, in ~/stacks/dashboard/ (copy this repo's files there)
cp .env.example .env        # then edit .env with real values
docker compose up -d --build
```

The app is reachable **only over Tailscale**: https://100.86.98.93:8080
(the port is bound to the Tailscale IP, never to the public interface).
Sign in with `DASHBOARD_PASSWORD`.

### Seed the calorie log (one-off)

The Excel log is user data and is not in the repo. Copy
`calories-log.xlsx` onto the VPS (any path, e.g. `/tmp/`), then:

```bash
docker compose exec dashboard python seed.py /tmp/calories-log.xlsx
```

This imports the 3 entries from 29 Nov 2026 (1,599 kcal total) with all
their detail, and seeds the Rent (YPP Lettings, due 1st) and Council Tax
(due 17th) bills with amounts unset. Re-running the seed is safe — it skips
the import if entries already exist (`--force` to re-import).

## Run locally (development / testing)

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
export DASHBOARD_DB=$PWD/data/dashboard.db
export DASHBOARD_API_KEY=dev-api-key-change-me DASHBOARD_PASSWORD=dev-password-change-me
python seed.py /path/to/calories-log.xlsx   # optional, seeds the 3 entries
python app.py                               # http://127.0.0.1:8080
```

## Web UI

- **Login** — single user, `DASHBOARD_PASSWORD`, session cookie.
  Unauthenticated requests to `/dashboard` redirect to `/login`.
- **Overview** — latest day (kcal, macros, £ listed / £ paid, vs target),
  recent-days kcal chart, money spent this month vs monthly budget,
  recent transactions, recurring bills.
- **Calories** — log grouped by day with day totals; each entry expands to
  full detail (macros, extras, allergens, source notes); search box filters
  entries; add / edit / delete. Time eaten only — no order number, no order
  time (per the user's rule).
- **Finance** — add payments (merchant, amount, date, category, account:
  Revolut Metal / Uber Money / Other), transaction list with delete,
  budgets by category, settings (daily calorie target, monthly budget,
  per-category budgets), bills with editable amounts.

## JSON API (for JARVIS)

All `/api/*` routes require header `X-Api-Key: <DASHBOARD_API_KEY>`.
Without it (or with a wrong key) they return `401 {"error": ...}`.

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/api/calories[?date=YYYY-MM-DD]` | List calorie entries |
| `POST` | `/api/calories` | Add an entry (JSON; requires `entry_date`, `item`, `kcal`; any other column accepted) |
| `GET` | `/api/transactions[?month=YYYY-MM]` | List transactions |
| `POST` | `/api/transactions` | Add a transaction (JSON; requires `merchant`, `amount`; `date`, `category`, `account`, `note` optional) |
| `GET` | `/api/summary` | Day totals, latest day, spend this month, targets, bills, grand totals |

Example (adding a meal from chat):

```bash
curl -X POST https://100.86.98.93:8080/api/calories \
  -H "X-Api-Key: $DASHBOARD_API_KEY" -H "Content-Type: application/json" \
  -d '{"entry_date":"2026-11-30","time_eaten":"13:15","brand":"Costa",
       "item":"Latte","kcal":190,"price_listed":3.4,"amount_paid":3.4}'
```

## Verified locally (2026-11-30, this VM)

Tested by running the app directly (no Docker on this VM — see below):

- Seed imports exactly 3 entries / 1,599 kcal (595 + 268 + 736), macros
  55g protein / 212g carbs / 56g fat, £9.64 listed / £0.00 paid, with all
  ~37 columns preserved (incl. blank sub-nutrients on the Popeyes entry
  kept as NULL, not zero). Re-running the seed skips; `--force` re-imports.
- Login: wrong password rejected, correct password sets a session cookie;
  `/dashboard` without a cookie redirects to `/login`.
- Dashboard renders all 3 tabs; Overview shows 29 Nov 1,599 kcal, bills
  (Rent / Council Tax, amounts unset), and the seeded entries appear in
  the Calories tab with full expandable detail.
- API: 401 without key and with a wrong key; with the key, list/add work
  (`POST /api/calories` → 201, weekday auto-derived; `POST
  /api/transactions` → 201); `/api/summary` matches the spreadsheet.
- UI CRUD: add / edit (450 → 500 kcal verified) / delete a calorie entry,
  add / delete a transaction, save settings (target 2,000 kcal, budget
  £400), save a bill amount — all verified via the API afterwards.
- Fresh empty DB: the app creates all 4 tables on first start and seeds
  the 2 bills + 3 default settings; summary returns a clean empty state.

**Not tested here:** `docker build` / `docker compose up` — Docker is not
installed on this VM. The Dockerfile and compose file are provided and the
compose file parses as valid YAML (service `dashboard`, port published
only as `100.86.98.93:8080:8080`, named volume `dashboard_data`). Build it
on the VPS (`docker compose up -d --build`) before first use.

## Notes / known limits (v1)

- No 2FA — single password + Tailscale-only access is the v1 boundary.
  (Tailscale is the network-level gate; the password is the app-level gate.)
- The upload queue (user uploads text/images on the site for JARVIS to
  process) is a later enhancement, not in v1.
- "Money this month" uses the server's current calendar month.
- Weekday is auto-derived from the date when not supplied.
