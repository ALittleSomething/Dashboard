-- Migration 005 — work tracking (v4 -> v5 user_version)
--
-- Applies to an EXISTING user_version-4 database in place. Safe to run
-- repeatedly: tables/indexes use IF NOT EXISTS, the seed rows use
-- INSERT OR IGNORE on work_date, the purchase links only fill NULLs.
-- No rows are deleted or rewritten.
--
-- Run with:  python migrate.py [--db PATH]
-- which applies this file's statements and stamps PRAGMA user_version = 5.
--
-- What changes:
--   * work_days — one row per day worked: work_date (unique), weekday,
--     start_time / end_time (HH:MM), break_minutes, work_minutes
--     (computed server-side: end minus start minus break), transport
--     status ('covered' / 'not_covered' / 'unknown'), ticket_ref
--     (train booking reference, e.g. CX5496LN), purchase_id (nullable
--     FK to transactions — the finance row for that ticket, when one
--     exists), notes. Seed: Wenura's Boots shifts so far, all
--     09:00-17:30 with a 60-minute break = 450 work minutes/day:
--       2026-11-25 unknown — first day, no ticket record found
--       2026-11-26 covered N524G8BF, 2026-11-27 covered 43N8TFJ6,
--       2026-11-28 covered 93F36KHR
--       2026-12-01 covered CX5496LN, 2026-12-02 covered 736L8W78,
--       2026-12-03 covered JC8R538C, 2026-12-04 covered 52KBWH2X,
--       2026-12-05 covered TJBR7L2C, 2026-12-07 covered WFHBFGR3
--     The six December rows are linked to their finance transactions
--     (purchase_id) by matching the booking ref in transactions.note;
--     the November rows stay unlinked — no finance rows exist for them.
--   * payslips — one row per monthly payslip: pay_month ('2026-12'),
--     pay_date, gross_pay, tax, national_insurance, pension,
--     other_deductions, net_pay, hours_paid, notes. All money fields
--     nullable: the structure is built now, figures arrive with the
--     payslip on the 28th of each month (first one due 28 Dec 2026).
--     Starts empty — no payslip figure is ever invented.
--   * settings — contract_hours_per_week = 37.5 (the Boots contract:
--     5 x 7.5 h). Read by the work summary; the default is 37.5 when
--     the setting is missing or blank.
CREATE TABLE IF NOT EXISTS work_days (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    work_date        TEXT    NOT NULL UNIQUE,   -- YYYY-MM-DD
    weekday          TEXT,
    start_time       TEXT    NOT NULL DEFAULT '09:00',  -- HH:MM
    end_time         TEXT    NOT NULL DEFAULT '17:30',  -- HH:MM
    break_minutes    INTEGER NOT NULL DEFAULT 60,
    work_minutes     INTEGER NOT NULL DEFAULT 450,
    transport_status TEXT    NOT NULL DEFAULT 'unknown',
                     -- covered / not_covered / unknown
    ticket_ref       TEXT,                   -- train booking reference
    purchase_id      INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    notes            TEXT,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS payslips (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    pay_month          TEXT    NOT NULL UNIQUE,  -- YYYY-MM
    pay_date           TEXT,                     -- YYYY-MM-DD
    gross_pay          REAL,
    tax                REAL,
    national_insurance REAL,
    pension            REAL,
    other_deductions   REAL,
    net_pay            REAL,
    hours_paid         REAL,
    notes              TEXT,
    created_at         TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_work_days_date ON work_days(work_date);
CREATE INDEX IF NOT EXISTS idx_payslips_month ON payslips(pay_month);
