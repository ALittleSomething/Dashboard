#!/usr/bin/env python3
"""All user-facing text the Python code emits — one place, data not code.

Rules (see docs/copy-audit.md):
- Generic and stable: no dates, no one-off events, no personal anecdotes.
  A string here must still make sense in a year, on a fresh database.
- Less text, more organised info: short labels, columns and structure
  over paragraphs of explanation. If a sentence can be a label, it is.
- Changing copy never needs a code change: edit a value here (or the
  matching template partial) and the app picks it up.

What lives here:
- CAL_FIELDS: the calorie-entry field table (key, label, input kind).
- ACCOUNT_TYPE_LABELS: the account-type group headings on the Finance tab.
- Seed notes (ACCOUNT_NOTES, BUDGET_NOTES, AGENT_ROLES, AGENT_TASKS,
  WORK_FIRST_DAY_NOTE, BILL_NOTES): the short descriptions seeded into
  a fresh database. They describe what a thing *is*, never how it got
  here. (The live database already carries the fixed wording; these
  only matter for a fresh database.)
- ERR_*: every error / validation message the web routes, the API and
  the services return. Format templates take .format() placeholders.
- TEMPLATE: the static strings rendered in templates, injected into
  every template as `copy` (see flask_app.py). Strings that need a
  value from the request (dates, amounts, counts) stay inline in the
  template next to that value — they are not pure copy.

Template copy that this pass did not touch stays inline in the template
partials (templates are the copy layer for rendered HTML). When a
template string is next edited, move it into TEMPLATE.
"""
# ---------------------------------------------------------------- calorie fields

CAL_FIELDS = [
    ("entry_date", "Date", "date"),
    ("time_eaten", "Time eaten", "time"),
    ("meal", "Meal / occasion", "text"),
    ("brand", "Brand", "text"),
    ("outlet", "Outlet / place", "text"),
    ("address", "Address", "text"),
    ("item", "Item", "text"),
    ("category", "Category", "text"),
    ("size_portion", "Size / portion", "text"),
    ("qty", "Qty", "number"),
    ("ingredients", "Ingredients (full list)", "textarea"),
    ("milk_base", "Milk / base choice", "text"),
    ("addons", "Add-ons / extras", "text"),
    ("other_customisations", "Other customisations", "text"),
    ("kcal", "Total kcal", "number"),
    ("protein_g", "Protein (g)", "number"),
    ("carbs_g", "Carbs (g)", "number"),
    ("sugars_g", "Sugars (g)", "number"),
    ("fat_g", "Fat (g)", "number"),
    ("saturated_fat_g", "Saturated fat (g)", "number"),
    ("fibre_g", "Fibre (g)", "number"),
    ("sodium_mg", "Sodium (mg)", "number"),
    ("allergens", "Allergens", "text"),
    ("data_confidence", "Data confidence / source type", "text"),
    ("nutrition_basis", "Nutrition basis / source detail", "textarea"),
    ("price_listed", "Price listed (£)", "number"),
    ("amount_paid", "Amount paid (£)", "number"),
    ("how_paid", "How paid / discount", "text"),
    ("points_shown", "Points shown", "number"),
    ("points_earned", "Points earned", "number"),
    ("entry_source", "Entry source", "text"),
    ("nutrition_source", "Nutrition source", "text"),
    ("notes", "Notes", "textarea"),
    ("purchase_id", "Linked purchase", "purchase"),
]

# ---------------------------------------------------------------- account types

ACCOUNT_TYPE_LABELS = {
    "main": "Main accounts",
    "savings": "Savings pots",
    "credit": "Credit cards",
    "linked": "Linked bank accounts",
    "wallet": "Wallets",
}

# ---------------------------------------------------------------- seed notes

# One short line per account: what the account is for. No balances,
# no dates, no history — the daily target lives on the budget itself,
# and the payment route lives on each transaction (payment_path).
ACCOUNT_NOTES = {
    "Revolut Main": "Main account — money is moved here from a pot before paying by card",
    "Revolut Credit Budget": "Money set aside to pay back the credit card",
    "Revolut Personal Budget": "Food at work",
    "Revolut Savings": "Council tax, rent and leftover shopping money",
    "Revolut Combined Budget": "Groceries, restaurants and online food orders",
    "Revolut Combined Extra": "Unspent daily budget rolls over here",
    "Revolut Joint": "Shared joint account",
    "Lloyds Bank": "Linked bank account",
    "PayPal": "PayPal balance",
    "Aqua Credit Card": "Credit card",
}

BUDGET_NOTES = {
    "Personal Budget": "Own food at work",
    "Combined Budget": "Groceries, restaurants and online food orders",
}

# Agent roster copy: role is what the agent does, task is its current
# state. "Not built yet" / "Not running" are status text — they only
# show while the agent really is off, and disappear when it starts.
AGENT_ROLES = {
    "JARVIS": "Orchestrator — the one you talk to in Muse chat",
    "EDITH": "Phone agent — notifications, calls, location on the S25 Ultra",
    "FRIDAY": ("VPS operations — maintenance, debugging, optimisation, "
               "keeping services up, queue watcher"),
    "DUM-E": "Hands / worker — processes upload-queue items into the DB",
    "U": "Role TBD — candidate: dedicated queue manager",
}
AGENT_TASKS = {
    "JARVIS": "Available — message me in chat",
    "EDITH": "Not built yet",
    "FRIDAY": "Not running",
    "DUM-E": "Not built yet",
    "U": "Not built yet",
}

# Why the first work day has no ticket record: a data note, not a story.
# It is attached to that one historical row and stays true for it.
WORK_FIRST_DAY_NOTE = "First day — no ticket record found"

BILL_NOTES = {
    "Rent": "Monthly rent",
    "Council Tax": "Monthly council tax",
}

# ---------------------------------------------------------------- errors
# Web forms return plain text with a trailing period; the API returns
# lowercase JSON errors without one. The two styles are kept apart on
# purpose (same meaning, different surface).

ERR_WRONG_PASSWORD = "Wrong password."

ERR_ENTRY_NOT_FOUND = "Entry not found"
ERR_LINKED_PURCHASE_NOT_FOUND = "Linked purchase not found."
ERR_LINKED_PURCHASE_NOT_FOUND_API = "linked purchase not found"
ERR_ITEM_NAME_REQUIRED = "Item name is required."
ERR_INVALID_STATUS = "Invalid status."
ERR_INVALID_STATUS_API = "invalid status"
ERR_TRANSACTION_NOT_FOUND = "Transaction not found"
ERR_TRANSACTION_NOT_FOUND_API = "transaction not found"
ERR_ITEM_NOT_FOUND = "Item not found"
ERR_ITEM_NOT_FOUND_API = "item not found"
ERR_WORK_DAY_EXISTS = "A work day already exists for that date."
ERR_WORK_DAY_EXISTS_API = "a work day already exists for that date"
ERR_WORK_DAY_NOT_FOUND = "Work day not found"
ERR_WORK_DAY_NOT_FOUND_API = "work day not found"
ERR_PAY_MONTH_REQUIRED = "Pay month is required (YYYY-MM)."
ERR_PAY_MONTH_REQUIRED_API = "pay_month is required (YYYY-MM)"
ERR_PAYSLIP_EXISTS = "A payslip already exists for that month."
ERR_PAYSLIP_EXISTS_API = "a payslip already exists for that month"
ERR_PAYSLIP_NOT_FOUND = "Payslip not found"
ERR_PAYSLIP_NOT_FOUND_API = "payslip not found"
ERR_BUDGET_NOT_FOUND = "Budget not found"
ERR_BUDGET_NOT_FOUND_API = "budget not found"
ERR_BUDGET_NAME_REQUIRED = "Budget name is required."
ERR_BILL_NOT_FOUND = "Bill not found"
ERR_BILL_NOT_FOUND_API = "bill not found"
ERR_BILL_NAME_EXISTS = "a bill with that name already exists"
ERR_DUE_DAY = "due_day must be 1-31"
ERR_ENTRY_NOT_FOUND_API = "entry not found"
ERR_TRANSFER_NOT_FOUND_API = "transfer not found"
ERR_MERCHANT_AMOUNT_REQUIRED = "merchant and amount are required"
ERR_MERCHANT_REQUIRED = "merchant is required"
ERR_AMOUNT_REQUIRED = "amount is required"
ERR_REWARD_RATE_NEGATIVE = "reward rate cannot be negative"
ERR_ACCOUNTS_REQUIRED = "both accounts are required"
ERR_ACCOUNTS_DIFFER = "from and to accounts must be different"
ERR_AMOUNT_POSITIVE = "amount must be greater than zero"
ERR_TRANSFER_DATE = "transfer_date must be a YYYY-MM-DD date"
ERR_INVALID_DATE = "day must be a YYYY-MM-DD date"
ERR_WORK_DATE_REQUIRED = "work_date is required (YYYY-MM-DD)"
ERR_BAD_SHIFT = ("end time must be after start time and the break "
                 "shorter than the shift")
ERR_ACCOUNT_NAME_EXISTS = "an account with that name already exists"
ERR_ACCOUNT_NOT_FOUND = "account not found"
ERR_ACCOUNT_REQUIRED = "account is required for spending"
ERR_BALANCE_NOT_SETTABLE = ("balance cannot be set directly — "
                            "it moves through transactions and transfers")
ERR_BALANCE_NUMBER = "balance must be a number"
ERR_ACCOUNT_REFERENCED = ("account is referenced by transactions "
                          "or transfers")
ERR_POT_NOT_FOUND = "pot account not found"
ERR_ROLLOVER_NOT_FOUND = "rollover account not found"
ERR_PERIOD_ORDER = "period_end is before period_start"
ERR_BUDGET_NAME_EXISTS = "a budget with that name already exists"
ERR_AGENT_EVENT_REQUIRED = "agent and event are required"
ERR_MESSAGE_REQUIRED = "from_agent, to_agent and message are required"
ERR_TASK_REQUEST_REQUIRED = "request is required"
ERR_TASK_NOT_FOUND = "task not found"
ERR_TASK_RESOLVE_STATUS = "status must be one of: done, declined"
ERR_UPLOAD_NO_IMAGES = "at least one image is required"
ERR_UPLOAD_QUEUE_MIGRATION = ("upload queue needs migration 003 — "
                              "run migrations/migrate.py")
ERR_UPLOAD_SAVE_FAILED = "could not save uploaded files"
ERR_QUEUE_NOT_FOUND = "queue item not found"
ERR_QUEUE_RESOLVE_STATUS = ("status must be one of: done, needs_review, "
                            "failed")
ERR_API_KEY_NOT_CONFIGURED = "api key not configured"
ERR_API_KEY_INVALID = "unauthorised: missing or invalid X-Api-Key header"
ERR_NOTHING_TO_UPDATE = "nothing to update"
ERR_NAME_REQUIRED = "name is required"
ERR_INVALID_TYPE = "invalid type"

# Groceries / foods / configs / recipes (v11)
ERR_SHOP_NOT_FOUND = "shop not found"
ERR_SHOP_REFERENCED = "shop is referenced by transactions or batches"
ERR_CATEGORY_NOT_FOUND = "category not found"
ERR_CATEGORY_KIND = "category kind must be grocery, transaction or food"
ERR_CATEGORY_WRONG_KIND = "category is not a {kind} category"
ERR_CATEGORY_REFERENCED = "category is referenced and cannot be deleted — retire it instead"
ERR_PRODUCT_NOT_FOUND = "product not found"
ERR_PRODUCT_REFERENCED = "product is referenced by batches or recipes"
ERR_BATCH_NOT_FOUND = "batch not found"
ERR_BATCH_HAS_EVENTS = "batch has stock events — throw it away instead of deleting it"
ERR_BATCH_QTY = "quantity must be greater than zero"
ERR_BATCH_UNIT = "unit must be the batch unit or the contents unit"
ERR_BATCH_USE_TOO_MUCH = "quantity exceeds what is left in this batch"
ERR_BATCH_EXPIRED_USE = "this batch expired on {date} — use it anyway?"
ERR_EVENT_TYPE = "invalid event type"
ERR_WASTE_REASON_NOT_FOUND = "waste reason not found"
ERR_FOOD_NOT_FOUND = "food not found"
ERR_FOOD_REFERENCED = "food is referenced by configs or entries"
ERR_CONFIG_NOT_FOUND = "saved config not found"
ERR_RECIPE_NOT_FOUND = "recipe not found"
ERR_BARCODE_REQUIRED = "barcode is required"
ERR_NO_MATCH = "no match found"

# Tickets tab
ERR_TICKET_ROUTE_NOT_FOUND = "ticket route not found"
ERR_TICKET_ROUTE_NAME_REQUIRED = "route name is required"
ERR_TICKET_ROUTE_NAME_EXISTS = "a route with that name already exists"
ERR_TICKET_ROUTE_STATIONS = "a route needs at least two different stations"
ERR_TICKET_FARE_NOT_FOUND = "fare not found"
ERR_TICKET_FARE_PRICES = "single and return prices are required and must be greater than zero"
ERR_TICKET_FARE_SAME_STATION = "from and to stations must be different"
ERR_TICKET_FIND_STATIONS = "at least two different stations are required"
ERR_TICKET_FIND_RAILCARD = "railcard must be none or 26-30"
ERR_TICKET_FIND_CAP = "max per purchase must be greater than zero"
ERR_TICKET_FIND_DISCOUNT = "discount mode must be none, first-only or per-purchase"
ERR_TICKET_FIND_PASSENGERS = "at least one passenger is required"
# Jobs queue (v13)
ERR_AGENT_TOKEN_INVALID = "unauthorised: missing or invalid X-Agent-Token header"
ERR_JOB_NOT_FOUND = "job not found"
ERR_JOB_TYPE = ("type must be one of: health, screenshot, antigravity, "
                "powershell, uia, mouse, keyboard")
ERR_JOB_AGENT = "agent must be 1-64 letters, digits, '-' or '_'"
ERR_JOB_PAYLOAD_OBJECT = "payload must be a JSON object"
ERR_JOB_PAYLOAD_TOO_LARGE = "payload exceeds the 64 KB limit"
ERR_JOB_RESULT_TOO_LARGE = "result exceeds the 3 MB limit"
ERR_JOB_STATUS = ("status must be one of: awaiting_approval, pending, "
                  "running, completed, failed, expired")
ERR_JOB_RESULT_STATUS = "status must be completed or failed"
ERR_JOB_APPROVED_TRUE = "approved must be true"
ERR_JOB_NOT_APPROVABLE = "job is not awaiting approval"
ERR_JOB_NOT_CLAIMED = "job is not claimed"
ERR_JOB_AGENT_MISMATCH = "job was claimed by a different agent"
ERR_JOB_EXPIRES_FUTURE = "expires_at must be in the future"
ERR_JOB_DATETIME = "{field} must be an ISO 8601 datetime"
ERR_JOB_NUMBER = "{field} must be a number"
ERR_JOB_WAIT = "wait must be a number of seconds"
ERR_JOB_SCREENSHOT_NOT_FOUND = "screenshot not found"
ERR_JOB_SCREENSHOT_EXPIRED = "screenshot expired and was deleted"
ERR_JOB_SCREENSHOT_INVALID = "screenshot image data is invalid"
ERR_AMBIGUOUS_MATCH = "more than one match — pick one"
ERR_REFUND_ORIGINAL_NOT_FOUND = "original transaction not found"
ERR_KCAL_MISMATCH = ("kcal differs from the linked per-serving total "
                     "by more than rounding")

# Flags returned (not errors) when logging food
FLAG_ALREADY_LOGGED = "Already logged today at {time} — log again?"
FLAG_CONFIG_CHANGED = ("This now shows {new_kcal} kcal, your saved config "
                       "says {old_kcal} — update it?")
FLAG_SAVE_RECIPE = "You have logged {name} twice — save it as a recipe?"
FLAG_MISSING_CALORIES = "{n} {entries} missing calories"
FLAG_NO_PRICE_WASTE = "£{amount} + {n} items with no price"
FLAG_USE_SUGGESTION = "You used {qty} {unit} — deduct from {batch}?"

# Salt is sodium x 0.0025, always (audit R3) — the one place the
# factor lives in the app. Display rounds to 2 decimals.
SALT_FROM_SODIUM = 0.0025

# Format templates (use .format(...) at the call site).
ERR_MISSING_FIELDS = "Missing required fields: {fields}"
ERR_MISSING_FIELDS_API = "missing required fields: {fields}"
ERR_INVALID_ENUM = "invalid {what} (one of: {options})"
# (ERR_INSUFFICIENT_BALANCE was removed with the transfer block:
# transfers are never blocked for insufficient balance now — see
# WARN_TRANSFER_NEGATIVE above.)
WARN_TRANSFER_NEGATIVE = ("{name} is now £{amount:.2f} below zero "
                          "after this transfer")
ERR_TASK_WRONG_STATE = "task is {status}, not {expected}"
ERR_QUEUE_WRONG_STATE = "queue item is {status}, not {expected}"
ERR_UNSUPPORTED_FILE = ("unsupported file type: {filename} "
                        "(images only: {extensions})")
ERR_TOO_MANY_FILES = "at most {max} images per upload"
ERR_UNKNOWN_AGENT_NAMED = "unknown agent: {name}"

# ---------------------------------------------------------------- template copy
# Static strings rendered in templates, injected as `copy` (see
# flask_app.py). Short labels over sentences wherever possible.

TEMPLATE = {
    # section hints
    "calories_hint": "Time eaten only — no order numbers",
    "finance_hint": "Money moves from a pot to main before you pay by card",
    "groceries_hint": "What you bought, and when it expires",
    "agents_hint": "Live status, talk and thoughts",
    "health_hint": "Live from FRIDAY's events",
    "conversation_hint": "Newest first",
    "uploads_hint": "Food, groceries or receipts",
    "tickets_hint": "Split tickets on the same train — cheapest first",
    "tickets_empty": "No routes yet — add one below.",
    "tickets_fares_empty": "No fares yet — add one below.",
    "tickets_no_results": "No combination fits the cap with the fares saved — add the missing fares or raise the cap.",
    "tickets_recheck": "Prices change — re-check in the retailer before buying.",
    "queue_hint": "Newest first",
    "graph_hint": "Lines glow when messages pass",
    "payslip_hint": "Payslips arrive on the 28th of every month",
    # empty states
    "overview_empty": "No entries yet — add one in the Calories tab.",
    "calories_empty": "No entries yet — add one above.",
    "expiring_empty": "Nothing expiring in the next 7 days.",
    "groceries_empty": "No grocery items yet — add one above, or send JARVIS a photo.",
    "work_empty": "No work days yet — add one above.",
    "payslip_empty": "No payslip yet — add it when it arrives.",
    "agents_empty": "No agents in the roster yet — run migration 002 to seed them.",
    "messages_empty": "No messages yet.",
    "thoughts_empty": "No activity yet.",
    "tasks_empty": "No tasks yet — ask FRIDAY something above.",
    "uploads_empty": "Nothing uploaded yet — add photos above.",
    "transfers_empty": "No transfers yet — use Add record to log one.",
    "transactions_empty": "No transactions yet.",
    "budgets_empty": "No budgets yet.",
    "bills_empty": "No bills set up.",
    "accounts_empty": "No accounts yet.",
    "chart_empty": "Nothing to chart yet.",
    # calories tab — nutrition overview (all computed live, never stored)
    "cal_today_macros": "Today's macros",
    "cal_macros_sub": "Share of today's calories",
    "cal_last_14_days": "Calories — last 14 days",
    "cal_last_14_days_sub": "Daily totals — zero on days with no entries",
    "cal_week": "This week",
    "cal_avg_day": "Average logged day",
    "cal_days_logged": "days logged",
    "cal_streak": "day logging streak",
    "cal_target_not_set": "Daily target not set",
    "cal_set_target": "Set target",
    "cal_target_left": "left of target",
    "cal_target_over": "over target",
    "cal_no_today": "Nothing logged today yet.",
    # modal subtitles
    "add_record_sub": "Log a payment, or move money between pots.",
    "add_entry_sub": "Time eaten only — no order numbers.",
    "add_grocery_sub": "What you bought, and when it expires.",
    "add_workday_sub": "Shifts default to 09:00–17:30 with a 1-hour break.",
    "add_payslip_sub": "Payslips arrive on the 28th of every month.",
    "upload_sub": "Food, groceries or receipts.",
    "settings_sub": "Everything adjustable, grouped by page.",
    # settings panels
    "settings_overview_sub": "What the front page shows for money.",
    "settings_calories_sub": "Daily target shown next to each day's total.",
    "settings_finance_sub": "Category budgets, and the salary date periods anchor to.",
    "settings_finance_note": "Bill amounts are edited from their cards on the Finance tab.",
    "settings_groceries_sub": "Nothing to set here — expiry reminders run at 08:30, only when something is expiring.",
    "settings_groceries_note": "Add groceries from the Groceries tab, or send JARVIS a photo.",
    "settings_work_sub": "Contract hours — weeks compare against this.",
    "settings_agents_sub": "Nothing to set here — checks, queue and inbox run on timers.",
    "settings_agents_note": "Server every 5 min · queue every 2 min · inbox every 1 min.",
    "settings_uploads_sub": "Nothing to set here — FRIDAY analyses uploads on the server.",
    "settings_uploads_note": "Up to 10 photos · JPG / PNG / WebP / GIF · unsure items go to review, never guessed.",
    "edit_tx_sub": "Change any field — balances update themselves.",
    "add_bill_sub": "Name, amount, due day and how it is paid.",
    "edit_bill_sub": "Change any field — nothing else is touched.",
    # linked-record pop-up (one shared modal, fetched live)
    "linked_title": "Linked record",
    "linked_loading": "Loading…",
    "linked_error": "Could not load this record.",
    "linked_food": "Food from this purchase",
    "linked_groceries": "Groceries from this purchase",
    "linked_purchase": "Linked purchase",
    "linked_none": "Nothing linked yet.",
    # misc labels
    "login_sub": "Sign in to view the dashboard.",
    "balances_caption": "Where the money sits",
    "ask_placeholder": "Ask FRIDAY… e.g. restart jellyfin, how's the disk?",
    "file_hint": "JPG, PNG, WebP or GIF · several photos of one shop or meal are fine.",
    "delete_tx_confirm": "Delete this transaction? Linked food and grocery items will be unlinked, not deleted.",
    # ask-for-a-view (design §12b part c)
    "ask_title": "Ask for a view",
    "ask_hint": "Ask in plain words — a chart or table is built from your data.",
    "ask_box_placeholder": "e.g. what did I waste this month? spend at Tesco in November",
    "ask_no_match": "No view matches that question yet.",
    "ask_waste_title": "Waste — {month}",
    "ask_shop_title": "Spend at {shop} — {month}",
    "ask_shop_title_all": "Spend by shop — {month}",
    "ask_category_title": "Spend by category — {month}",
    "ask_calories_title": "Calories — last 14 days",
    "ask_calories_note": "{kcal} kcal over {days} logged days · {avg} kcal per logged day",
    "ask_stock_title": "Fridge & stock — expiring soon",
    "ask_stock_empty": "Nothing expiring in the next 7 days.",
    "ask_try": "Try one of these:",
    # groceries tab (design §7, three levels)
    "groc_level1_hint": "Categories — tap one to see its products",
    "groc_recent": "Recently added",
    "groc_no_expiry": "No expiry",
    "groc_in_stock": "in stock",
    "groc_use_some": "Use some",
    "groc_use_all": "Mark all used",
    "groc_throw_away": "Expired / throw away",
    "groc_why": "Why?",
    "groc_note_optional": "Note (optional)",
    "groc_events": "What happened to this batch",
    "groc_price_history": "Price history",
    "groc_batches": "Batches",
    "groc_contents_left": "left",
    "groc_past_expiry_warn": "This expiry date is in the past — is that right? Short-dated bargains are real, so this is a warning, not a block.",
    "groc_expired_group": "Expired — still here for 30 days",
    # calories tab — one-tap starting points
    "cal_start": "Start from",
    "cal_start_config": "Saved config",
    "cal_start_recipe": "Recipe",
    "cal_start_food": "Food",
    "cal_foods_library": "Foods library",
    "cal_foods_search": "Search foods by name or brand…",
    "cal_missing_kcal": "{n} {entries} missing calories",
    "cal_kcal_warn": "kcal differs from the linked per-serving total — check the numbers",
    "cal_dup_logged": "Already logged today at {time} — log again?",
    "cal_deduct_offer": "Stock suggestion — confirm to deduct, or ignore:",
    # monthly page
    "monthly_title": "Monthly",
    "monthly_hint": "Calendar month for spending and food · budgets anchor to the salary date (28th → 27th)",
    "monthly_money": "Money",
    "monthly_food": "Food",
    "monthly_groceries": "Groceries",
    "monthly_work": "Work",
    "monthly_gross_net": "Gross {gross} · refunds {refunds} · net {net}",
    # library (generic screens)
    "library_title": "Library",
    "library_hint": "Shops, categories, products, foods, configs and recipes — the lists everything else points at.",
    "library_back": "Back to dashboard",
    "library_add": "Add",
    "library_edit": "Edit",
    "library_delete": "Delete",
    "library_retire_note": "Configs are retired, never deleted — history keeps working off their own totals.",
}
