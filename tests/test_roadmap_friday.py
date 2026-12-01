#!/usr/bin/env python3
"""Roadmap tests — FRIDAY items 3, 4 and the item-12 hygiene parts
(local only, no live VPS, no Docker).

Run:  ~/workspace/.dash-venv/bin/python tests/test_roadmap_friday.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- Item 3: missed_rollover_days (0 / 1 / 3 missed days, no double-roll,
  failure leaves the day unmarked, retryable failure stops later days,
  last-rolled date seeded from rollover transfers after a restart —
  seeded from transfers.rollover_day, audit O4, never the note text).
- Nightly auto-expire: missed_auto_expire_days (London dates, same
  catch-up pattern as the rollover), check_auto_expire against a
  stub API (catch-up oldest-first, one summary event, failure leaves
  the day unmarked, quiet when nothing expired).
- Item 4: stuck-queue sweeper — find_stuck_queue_items against a
  sqlite fixture table built WITH a claimed_at column (migration 010
  adds it for real; this file must not depend on migrate.py), and
  sweep_stuck_queue against a stub API (old processing item re-queued,
  recent processing / done / failed untouched, missing re-queue
  endpoint reported, not silently dropped).
- Queue recording (v11): saved-config suggestions (suggest, never
  auto-apply), the B11 already-logged flag, recipe deduction
  suggestions (suggest, never apply), barcode lookup through the API
  (unknown -> needs_review, NULL never 0), ambiguous receipt lines
  (never auto-picked), duplicate-product merge, shop resolution.
- Item 12: datetime.utcnow() is gone (no DeprecationWarning),
  ACCOUNT_ALIASES is imported from payment_parsers (identity, not a
  copy), the FRIDAY image copies payment_parsers.py at build time,
  the llava tag is pinned to llava:latest in compose, and
  `systemctl restart docker` is rejected by friday-shell.

NOT tested here: `docker build` / the real Ollama model — Docker is
not installed on this VM and there is no GPU. The FRIDAY image build
must be done on the VPS at deploy time.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import warnings
from datetime import datetime, timedelta

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# scripts/ FIRST, so friday.py imports ACCOUNT_ALIASES from the shared
# payment_parsers module (the same import the Docker image gets via
# the build-time COPY) instead of its local fallback.
sys.path.insert(0, os.path.join(REPO, "scripts"))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "agents", "friday"))

import payment_parsers  # noqa: E402
import friday as friday_mod  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" — {extra}" if extra and not cond else ""))


NOW = datetime(2026, 12, 4, 9, 0, 0)  # a Friday; yesterday is 2026-12-03
TMP = tempfile.mkdtemp(prefix="roadmap-friday-test-")


class FakeAPI:
    """Stand-in for DashboardAPI: records calls, returns canned data."""

    def __init__(self, rollover_mode="ok", transfers_rows=None,
                 queue_rows=None, requeue_mode="ok",
                 auto_expire_rows=None):
        self.rollover_mode = rollover_mode  # "ok" | "none" | "retryable" | "warning"
        self.rollover_calls = []
        self.transfers_rows = transfers_rows if transfers_rows is not None else []
        self.transfers_calls = 0
        self.queue_rows = queue_rows if queue_rows is not None else []
        self.queue_list_calls = []
        self.requeue_mode = requeue_mode  # "ok" | "none"
        self.requeue_calls = []
        # auto_expire_rows: {day: [expired dicts]} or "none" (API down)
        self.auto_expire_rows = auto_expire_rows
        self.auto_expire_calls = []
        self.events = []    # (level, text, reason, detail)
        self.messages = []  # (to_agent, kind, text)

    def auto_expire(self, day=None):
        self.auto_expire_calls.append(day)
        if self.auto_expire_rows == "none":
            return None
        rows = (self.auto_expire_rows or {}).get(day, [])
        return {"day": day, "expired": list(rows),
                "count": len(rows)}

    def heartbeat(self, *a, **k):
        return {"ok": True}

    def event(self, level, text, reason=None, detail=None):
        self.events.append((level, text, reason, detail))
        return {"ok": True}

    def message(self, to_agent, kind, text):
        self.messages.append((to_agent, kind, text))
        return {"ok": True}

    def rollover(self, day=None):
        self.rollover_calls.append(day)
        if self.rollover_mode == "none":
            return None
        results = [{"budget": "Combined", "day": day, "amount": 3.0,
                    "transfer_id": 1, "skipped_reason": None,
                    "warning": None}]
        if self.rollover_mode == "retryable":
            results = [{"budget": "Combined", "day": day, "amount": 5.0,
                        "transfer_id": None,
                        "skipped_reason": "pot account not found",
                        "warning": None}]
        elif self.rollover_mode == "warning":
            results[0]["warning"] = "pot was short by £1.00"
        return {"day": day, "results": results}

    def transfers(self):
        self.transfers_calls += 1
        return list(self.transfers_rows)

    def queue_list(self, status=None):
        self.queue_list_calls.append(status)
        return [dict(r) for r in self.queue_rows
                if status is None or r.get("status") == status]

    def queue_requeue(self, item_id):
        self.requeue_calls.append(item_id)
        if self.requeue_mode == "none":
            return None
        return {"id": item_id, "status": "pending", "processed_by": None}


def make_friday(api):
    ssh = friday_mod.SSHRunner("/nonexistent/key", "friday@127.0.0.1",
                               enabled=False)
    return friday_mod.Friday(api, None, ssh, dry_run=True,
                             health_urls=[], cert_domains=[],
                             ollama_url="http://127.0.0.1:9",
                             data_dir=TMP)


def main():
    # -- 1. missed_rollover_days (pure) ------------------------------
    check("missed days: last rolled yesterday -> none due",
          friday_mod.missed_rollover_days(NOW, "2026-12-03") == [])
    check("missed days: last rolled today -> none due",
          friday_mod.missed_rollover_days(NOW, "2026-12-04") == [])
    check("missed days: 1 missed day",
          friday_mod.missed_rollover_days(NOW, "2026-12-02") == ["2026-12-03"])
    check("missed days: 3 missed days, oldest first",
          friday_mod.missed_rollover_days(NOW, "2026-11-30")
          == ["2026-12-01", "2026-12-02", "2026-12-03"])
    check("missed days: never rolled -> yesterday only (no unbounded backfill)",
          friday_mod.missed_rollover_days(NOW, None) == ["2026-12-03"])
    check("missed days: malformed last date -> yesterday only",
          friday_mod.missed_rollover_days(NOW, "not-a-date") == ["2026-12-03"])
    check("should_rollover wrapper returns the oldest missed day",
          friday_mod.should_rollover(NOW, "2026-11-30") == "2026-12-01"
          and friday_mod.should_rollover(NOW, "2026-12-03") is None)

    # -- 2. last_rolled_date_from_transfers (pure) -------------------
    # Rollover transfers carry rollover_day (audit O4): the note is
    # only the human label, so a transfer counts only when
    # rollover_day is set — a manual transfer whose note happens to
    # start with "Rollover: " is never counted.
    rows = [{"transfer_date": "2026-12-01", "rollover_day": "2026-12-01",
             "note": "Rollover: Combined"},
            {"transfer_date": "2026-11-30", "rollover_day": "2026-11-30",
             "note": "Rollover: Personal"},
            {"transfer_date": "2026-12-01", "rollover_day": None,
             "note": "Rent"},
            {"transfer_date": "2026-12-02", "rollover_day": "2026-12-02",
             "note": "Rollover: Combined"}]
    check("seed: latest Rollover transfer date wins, non-rollover ignored",
          friday_mod.last_rolled_date_from_transfers(rows) == "2026-12-02")
    check("seed: no rollover transfers -> None",
          friday_mod.last_rolled_date_from_transfers(
              [{"transfer_date": "2026-12-01", "rollover_day": None,
                "note": "Rent"}]) is None)
    check("seed: empty list -> None",
          friday_mod.last_rolled_date_from_transfers([]) is None)
    check("seed: a manual transfer whose note starts with 'Rollover: ' "
          "but rollover_day is NULL is never counted (audit O4)",
          friday_mod.last_rolled_date_from_transfers(
              [{"transfer_date": "2026-12-02", "rollover_day": None,
                "note": "Rollover: my own transfer"}]) is None)
    check("seed: rollover_day wins over transfer_date when they differ",
          friday_mod.last_rolled_date_from_transfers(
              [{"transfer_date": "2026-12-03", "rollover_day": "2026-12-01",
                "note": "Rollover: Combined"}]) == "2026-12-01")

    # -- 3. check_rollover: 3 missed days, in order, no double-roll --
    api = FakeAPI()
    fr = make_friday(api)
    fr._last_rollover_date = "2026-11-30"
    fr.check_rollover(NOW)
    check("catch-up: 3 missed days rolled oldest-first",
          api.rollover_calls == ["2026-12-01", "2026-12-02", "2026-12-03"],
          str(api.rollover_calls))
    check("catch-up: guard ends on yesterday after the run",
          fr._last_rollover_date == "2026-12-03")
    check("catch-up: one thought-triple event per day rolled",
          len([e for e in api.events
               if e[1].startswith("Budget rollover for 2026-12-")]) == 3,
          str([e[1] for e in api.events]))
    n_calls = len(api.rollover_calls)
    fr.check_rollover(NOW)
    check("no double-roll: second check in the same process rolls nothing",
          len(api.rollover_calls) == n_calls)

    # -- 4. check_rollover: nothing due ------------------------------
    api = FakeAPI()
    fr = make_friday(api)
    fr._last_rollover_date = "2026-12-03"
    fr.check_rollover(NOW)
    check("0 missed days: no rollover call at all",
          api.rollover_calls == [])

    # -- 5. check_rollover: API failure leaves the day unmarked ------
    api = FakeAPI(rollover_mode="none")
    fr = make_friday(api)
    fr._last_rollover_date = "2026-12-02"
    fr.check_rollover(NOW)
    check("failure: the failed day is NOT marked rolled",
          fr._last_rollover_date == "2026-12-02")
    check("failure: a warn event is logged for the failed day",
          any(e[0] == "warn" and "2026-12-03" in e[1] for e in api.events),
          str([e[1] for e in api.events]))
    check("failure: handoff to JARVIS is sent",
          any(m[0] == "JARVIS" and "2026-12-03" in m[2] for m in api.messages),
          str(api.messages))
    fr.check_rollover(NOW)
    check("failure: handoff is sent only once per day, not every cycle",
          len([m for m in api.messages if m[0] == "JARVIS"]) == 1,
          str(api.messages))
    check("failure: the next cycle retries the same day first",
          api.rollover_calls == ["2026-12-03", "2026-12-03"])
    api.rollover_mode = "ok"
    fr.check_rollover(NOW)
    check("failure: once the API answers, the day rolls and is marked",
          fr._last_rollover_date == "2026-12-03"
          and api.rollover_calls[-1] == "2026-12-03")

    # -- 6. check_rollover: retryable failure stops later days -------
    api = FakeAPI(rollover_mode="retryable")
    fr = make_friday(api)
    fr._last_rollover_date = "2026-11-30"
    fr.check_rollover(NOW)
    check("retryable: only the first missed day is attempted",
          api.rollover_calls == ["2026-12-01"], str(api.rollover_calls))
    check("retryable: the failed day stays unmarked (later days not rolled past it)",
          fr._last_rollover_date == "2026-11-30")
    api.rollover_mode = "ok"
    fr.check_rollover(NOW)
    check("retryable: next cycle retries the failed day, then continues",
          api.rollover_calls == ["2026-12-01", "2026-12-01",
                                 "2026-12-02", "2026-12-03"]
          and fr._last_rollover_date == "2026-12-03",
          str(api.rollover_calls))

    # -- 7. check_rollover: warning still marks the day -------------
    api = FakeAPI(rollover_mode="warning")
    fr = make_friday(api)
    fr._last_rollover_date = "2026-12-02"
    fr.check_rollover(NOW)
    check("warning (money moved, short pot): day IS marked rolled",
          fr._last_rollover_date == "2026-12-03")
    check("warning: the roll is a warn-level thought, not a failure",
          any(e[0] == "warn" and "2026-12-03" in e[1] for e in api.events))

    # -- 8. check_rollover: seed from transfers after a restart -----
    api = FakeAPI(transfers_rows=[
        {"transfer_date": "2026-12-01", "rollover_day": "2026-12-01",
         "note": "Rollover: Combined"},
        {"transfer_date": "2026-11-30", "rollover_day": "2026-11-30",
         "note": "Rollover: Personal"},
        {"transfer_date": "2026-12-01", "rollover_day": None,
         "note": "Rent"}])
    fr = make_friday(api)  # _last_rollover_date is None: fresh restart
    fr.check_rollover(NOW)
    check("restart seed: Dec 1 already rolled, so only Dec 2-3 are rolled",
          api.rollover_calls == ["2026-12-02", "2026-12-03"],
          str(api.rollover_calls))
    check("restart seed: the guard was seeded from the transfer list",
          api.transfers_calls >= 1)
    api2 = FakeAPI(transfers_rows=[])
    fr2 = make_friday(api2)
    fr2._last_rollover_date = "2026-12-02"
    fr2.check_rollover(NOW)
    check("seed skipped when the guard is already set (no extra API call)",
          api2.transfers_calls == 0 and api2.rollover_calls == ["2026-12-03"])

    # -- 9. sweeper: pure function against a sqlite claimed_at fixture
    db_path = os.path.join(TMP, "sweep.db")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE upload_queue (id INTEGER PRIMARY KEY, status TEXT, "
        "processed_by TEXT, claimed_at TEXT, created_at TEXT)")
    fmt = "%Y-%m-%d %H:%M:%S"
    old = (NOW - timedelta(minutes=45)).strftime(fmt)
    recent = (NOW - timedelta(minutes=10)).strftime(fmt)
    fixture = [
        (1, "processing", "FRIDAY", old, old),        # stuck
        (2, "processing", "FRIDAY", recent, recent),  # claimed recently: leave
        (3, "done", "FRIDAY", old, old),              # done: never touch
        (4, "failed", "FRIDAY", old, old),            # failed: never touch
        (5, "processing", "FRIDAY", None, old),       # no claimed_at: never guess
        (6, "pending", None, None, old),              # pending: never touch
        (7, "needs_review", "FRIDAY", old, old),      # needs_review: never touch
        (8, "processing", "FRIDAY", "not-a-date", old),  # unparseable: leave
        (9, "processing", "FRIDAY",
         (NOW - timedelta(minutes=31)).strftime(fmt), old),  # stuck (31 min)
        (10, "processing", "FRIDAY",
         (NOW - timedelta(minutes=29)).strftime(fmt), old),  # 29 min: leave
        (11, "processing", "FRIDAY",
         (NOW - timedelta(minutes=30)).strftime(fmt), old),  # exactly 30: leave
        (12, "processing", "FRIDAY",
         (NOW - timedelta(minutes=90)).strftime("T".join(fmt.split(" "))),
         old),  # ISO 'T' format, stuck
    ]
    conn.executemany("INSERT INTO upload_queue VALUES (?,?,?,?,?)", fixture)
    conn.commit()
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM upload_queue")]
    conn.close()
    stuck = friday_mod.find_stuck_queue_items(rows, NOW)
    check("sweeper (fixture): only old processing rows are stuck, oldest first",
          [r["id"] for r in stuck] == [12, 1, 9],
          str([r["id"] for r in stuck]))
    check("sweeper (fixture): recent processing row is untouched",
          2 not in [r["id"] for r in stuck])
    check("sweeper (fixture): done/failed/needs_review/pending untouched",
          not ({3, 4, 6, 7} & {r["id"] for r in stuck}))
    check("sweeper (fixture): missing/unparseable claimed_at never re-queued",
          not ({5, 8} & {r["id"] for r in stuck}))
    check("sweeper (fixture): 29 min and exactly 30 min are not yet stuck",
          not ({10, 11} & {r["id"] for r in stuck}))

    # -- 10. sweep_stuck_queue end-to-end against the stub API -------
    api = FakeAPI(queue_rows=[
        {"id": 1, "status": "processing", "processed_by": "FRIDAY",
         "claimed_at": old},
        {"id": 2, "status": "processing", "processed_by": "FRIDAY",
         "claimed_at": recent},
        {"id": 3, "status": "done", "processed_by": "FRIDAY",
         "claimed_at": old}])
    fr = make_friday(api)
    out = fr.sweep_stuck_queue(NOW)
    check("sweep: re-queues exactly the stuck item",
          out == [1] and api.requeue_calls == [1],
          f"out={out} calls={api.requeue_calls}")
    check("sweep: an info thought names the re-queued item",
          any(e[0] == "info" and "#1" in e[1] for e in api.events),
          str([e[1] for e in api.events]))
    check("sweep: the queue list was filtered to processing",
          api.queue_list_calls == ["processing"])

    api = FakeAPI(queue_rows=[
        {"id": 1, "status": "processing", "processed_by": "FRIDAY",
         "claimed_at": old}], requeue_mode="none")
    fr = make_friday(api)
    out = fr.sweep_stuck_queue(NOW)
    check("sweep: missing re-queue endpoint -> nothing re-queued, no crash",
          out == [] and api.requeue_calls == [1])
    check("sweep: missing endpoint logs a warn event, not silence",
          any(e[0] == "warn" and "#1" in e[1] for e in api.events),
          str([e[1] for e in api.events]))
    check("sweep: missing endpoint hands off to JARVIS naming the endpoint",
          any(m[0] == "JARVIS" and "requeue" in m[2] for m in api.messages),
          str(api.messages))
    fr.sweep_stuck_queue(NOW)
    check("sweep: the missing-endpoint handoff is once per day",
          len([m for m in api.messages if m[0] == "JARVIS"]) == 1)

    api = FakeAPI(queue_rows=[])
    fr = make_friday(api)
    check("sweep: empty processing queue -> no calls, no events",
          fr.sweep_stuck_queue(NOW) == [] and api.events == []
          and api.requeue_calls == [])
    check("sweep: wired into run_check (no new threads)",
          "sweep_stuck_queue" in
          __import__("inspect").getsource(friday_mod.Friday.run_check))

    # -- 11. datetime.utcnow() is gone -------------------------------
    src = open(os.path.join(REPO, "agents", "friday", "friday.py")).read()
    check("utcnow fix: no datetime.utcnow() left in friday.py",
          "datetime.utcnow()" not in src)
    check("utcnow fix: timezone-aware now() is used instead",
          "datetime.now(timezone.utc)" in src)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        days = friday_mod.cert_days_left_openssl_output(
            "notAfter=Dec 27 23:59:59 2030 GMT")
    check("utcnow fix: cert expiry parse emits no DeprecationWarning",
          isinstance(days, int) and days > 1000, f"got {days}")

    # -- 12. alias map: single source --------------------------------
    check("alias map: FRIDAY imports the shared payment_parsers map (identity)",
          friday_mod.ACCOUNT_ALIASES is payment_parsers.ACCOUNT_ALIASES)
    check("alias map: values are the known mappings",
          friday_mod.ACCOUNT_ALIASES["zilch"] == "Revolut Main"
          and friday_mod.ACCOUNT_ALIASES["hsbc"] == "HSBC Advance"
          and len(friday_mod.ACCOUNT_ALIASES) == 6)
    # Outside the image (no scripts/ on sys.path) the fallback must
    # still equal the shared map — run friday in a bare subprocess.
    code = ("import sys, json; sys.path.insert(0, 'agents/friday'); "
            "import friday; print(json.dumps(friday.ACCOUNT_ALIASES, "
            "sort_keys=True))")
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO,
                       capture_output=True, text=True)
    check("alias map: local fallback equals the shared map when the "
          "import is unavailable",
          r.returncode == 0 and json.loads(r.stdout)
          == payment_parsers.ACCOUNT_ALIASES,
          r.stdout[:200] + r.stderr[-200:])
    dockerfile = open(os.path.join(
        REPO, "agents", "friday", "Dockerfile")).read()
    check("alias map: Dockerfile copies payment_parsers.py into the image",
          "COPY scripts/payment_parsers.py" in dockerfile)
    check("alias map: Dockerfile COPY paths are repo-root relative "
          "(build context is the repo root)",
          "COPY agents/friday/friday.py" in dockerfile
          and "COPY agents/friday/requirements.txt" in dockerfile)
    import yaml
    fcomp = yaml.safe_load(open(os.path.join(
        REPO, "agents", "friday", "docker-compose.yml")))
    build = fcomp["services"]["friday"]["build"]
    check("alias map: compose build context is the repo root",
          build.get("context") == "../.."
          and build.get("dockerfile") == "agents/friday/Dockerfile",
          str(build))

    # -- 13. llava pin ------------------------------------------------
    fenv = fcomp["services"]["friday"].get("environment") or {}
    check("llava pin: compose pins FRIDAY_VISION_MODEL to llava:latest",
          fenv.get("FRIDAY_VISION_MODEL") == "${FRIDAY_VISION_MODEL:-llava:latest}",
          str(fenv.get("FRIDAY_VISION_MODEL")))

    # -- 14. friday-shell: docker restart removed --------------------
    shell = os.path.join(REPO, "scripts", "friday-shell")
    shell_src = open(shell).read()
    import re as _re
    m = _re.search(r"^SERVICES=\"([^\"]*)\"", shell_src, _re.M)
    check("friday-shell: docker removed from the SERVICES whitelist",
          m is not None and "docker" not in m.group(1).split(),
          m.group(1) if m else "no SERVICES line")
    check("friday-shell: the other host services are still whitelisted",
          m is not None and m.group(1).split()
          == ["jellyfin", "nginx", "mysql", "tailscaled"],
          m.group(1) if m else "no SERVICES line")

    def run_shell(cmd):
        env = dict(os.environ)
        env["SSH_ORIGINAL_COMMAND"] = cmd
        return subprocess.run(["bash", shell], env=env,
                              capture_output=True, text=True)

    for cmd in ("systemctl restart docker", "systemctl is-active docker",
                "systemctl status docker",
                "journalctl -u docker --since 1h --no-pager"):
        r = run_shell(cmd)
        check(f"friday-shell: denied ({cmd})",
              r.returncode == 1 and "not allowed" in r.stderr,
              f"rc={r.returncode} stderr={r.stderr[:120]}")

    # -- 15. London dates + missed_auto_expire_days (pure) ----------
    from datetime import timezone as _tz
    check("london: winter midnight UTC is the same London date",
          friday_mod.london_today(datetime(2026, 12, 1, 23, 30,
                                           tzinfo=_tz.utc))
          == datetime(2026, 12, 1).date())
    check("london: 23:30 UTC in July is already tomorrow in London",
          friday_mod.london_today(datetime(2026, 7, 1, 23, 30,
                                           tzinfo=_tz.utc))
          == datetime(2026, 7, 2).date())
    check("london: BST starts 01:00 UTC on the last Sunday in March "
          "(29 Mar 2026)",
          friday_mod.london_today(datetime(2026, 3, 29, 0, 30,
                                           tzinfo=_tz.utc))
          == datetime(2026, 3, 29).date()
          and friday_mod.london_today(datetime(2026, 3, 29, 1, 30,
                                               tzinfo=_tz.utc))
          == datetime(2026, 3, 29).date())
    check("london: BST ends 01:00 UTC on the last Sunday in October "
          "(25 Oct 2026)",
          friday_mod.london_today(datetime(2026, 10, 25, 0, 30,
                                           tzinfo=_tz.utc))
          == datetime(2026, 10, 25).date()
          and friday_mod.london_today(datetime(2026, 10, 25, 1, 30,
                                               tzinfo=_tz.utc))
          == datetime(2026, 10, 25).date())
    check("missed expire: 3 missed days, oldest first (London dates)",
          friday_mod.missed_auto_expire_days(
              datetime(2026, 12, 4, 9, 0, 0), "2026-11-30")
          == ["2026-12-01", "2026-12-02", "2026-12-03"])
    check("missed expire: never run -> yesterday only",
          friday_mod.missed_auto_expire_days(
              datetime(2026, 12, 4, 9, 0, 0), None) == ["2026-12-03"])
    check("missed expire: nothing due when last run was yesterday",
          friday_mod.missed_auto_expire_days(
              datetime(2026, 12, 4, 9, 0, 0), "2026-12-03") == [])
    check("missed expire: a summer 23:30 UTC run is already the next "
          "London day, so the missed day is the London yesterday",
          friday_mod.missed_auto_expire_days(
              datetime(2026, 7, 1, 23, 30, tzinfo=_tz.utc), "2026-06-30")
          == ["2026-07-01"])

    # -- 16. check_auto_expire: catch-up, one event, failure --------
    api = FakeAPI(auto_expire_rows={
        "2026-12-01": [{"batch_id": 1, "product": "Dosa batter",
                        "qty": 1, "unit": "pack"}],
        "2026-12-02": [],
        "2026-12-03": [{"batch_id": 2, "product": "Eggs",
                        "qty": 2, "unit": "egg"}]})
    fr = make_friday(api)
    fr._last_auto_expire_date = "2026-11-30"
    fr.check_auto_expire(NOW)
    check("auto-expire catch-up: 3 missed days called oldest-first",
          api.auto_expire_calls == ["2026-12-01", "2026-12-02",
                                    "2026-12-03"],
          str(api.auto_expire_calls))
    check("auto-expire catch-up: guard ends on yesterday",
          fr._last_auto_expire_date == "2026-12-03")
    check("auto-expire catch-up: exactly ONE summary event for the run",
          len([e for e in api.events
               if e[1].startswith("Auto-expired 2 batch")]) == 1,
          str([e[1] for e in api.events]))
    check("auto-expire catch-up: the event names both batches",
          any("Dosa batter" in e[1] and "Eggs" in e[1]
              for e in api.events),
          str([e[1] for e in api.events]))
    n_calls = len(api.auto_expire_calls)
    fr.check_auto_expire(NOW)
    check("auto-expire: second check in the same process calls nothing",
          len(api.auto_expire_calls) == n_calls)

    api = FakeAPI(auto_expire_rows={})
    fr = make_friday(api)
    fr._last_auto_expire_date = "2026-12-02"
    fr.check_auto_expire(NOW)
    check("auto-expire: nothing past date -> no event, guard advances",
          api.auto_expire_calls == ["2026-12-03"]
          and fr._last_auto_expire_date == "2026-12-03"
          and not [e for e in api.events
                   if e[1].startswith("Auto-expired")],
          str(api.events))

    api = FakeAPI(auto_expire_rows="none")
    fr = make_friday(api)
    fr._last_auto_expire_date = "2026-12-02"
    fr.check_auto_expire(NOW)
    check("auto-expire failure: the day is NOT marked done",
          fr._last_auto_expire_date == "2026-12-02")
    check("auto-expire failure: a warn event is logged for the day",
          any(e[0] == "warn" and "2026-12-03" in e[1] for e in api.events),
          str([e[1] for e in api.events]))
    check("auto-expire failure: handoff to JARVIS is sent",
          any(m[0] == "JARVIS" and "2026-12-03" in m[2]
              for m in api.messages),
          str(api.messages))
    fr.check_auto_expire(NOW)
    check("auto-expire failure: next cycle retries the same day first",
          api.auto_expire_calls == ["2026-12-03", "2026-12-03"])

    api = FakeAPI(auto_expire_rows={})
    fr = make_friday(api)
    fr._last_auto_expire_date = "2026-12-03"
    fr.check_auto_expire(NOW)
    check("auto-expire: 0 missed days -> no API call at all",
          api.auto_expire_calls == [])
    check("auto-expire: wired into run_check (no new threads)",
          "check_auto_expire" in
          __import__("inspect").getsource(friday_mod.Friday.run_check))

    # -- 17. matching helpers (pure) ---------------------------------
    configs = [
        {"id": 1, "name": "Coffee Shake 16oz + Vanilla Milk + "
         "Collagen & Whey", "kcal": 595},
        {"id": 2, "name": "Coffee Shake 16oz, standard", "kcal": 420},
        {"id": 3, "name": "Chicken Cruncher", "kcal": 268}]
    exact, others = friday_mod.match_config(
        configs, "coffee shake 16oz + vanilla milk + collagen & whey")
    check("config match: exact name wins (case-insensitive)",
          exact is not None and exact["id"] == 1, str(exact))
    check("config match: no exact -> the single contains match",
          friday_mod.match_config(configs, "cruncher")[0] is None
          and [c["id"] for c in
               friday_mod.match_config(configs, "cruncher")[1]] == [3])
    check("config match: several contains matches -> no auto-pick",
          friday_mod.match_config(configs, "coffee shake")[0] is None
          and len(friday_mod.match_config(configs, "coffee shake")[1]) == 2)
    check("config match: no match at all -> (None, [])",
          friday_mod.match_config(configs, "sushi") == (None, []))
    check("config suggestion text carries name + kcal",
          friday_mod.format_config_suggestion(configs[0])
          == "Coffee Shake 16oz + Vanilla Milk + Collagen & Whey, "
             "595 kcal — log this config?")
    check("config suggestion flags unknown kcal, never 0",
          "unknown" in friday_mod.format_config_suggestion(
              {"name": "Mystery drink", "kcal": None})
          and "0 kcal" not in friday_mod.format_config_suggestion(
              {"name": "Mystery drink", "kcal": None}))
    today_entries = [{"item": "Egg fried rice", "time_eaten": "20:14",
                      "kcal": 260},
                     {"item": "Coffee Shake", "time_eaten": "19:05"}]
    check("duplicate check: same dish today is found",
          friday_mod.duplicate_entry_today(
              today_entries, "egg fried rice")["time_eaten"] == "20:14")
    check("duplicate check: a different dish is not a duplicate",
          friday_mod.duplicate_entry_today(today_entries, "dosa") is None)
    check("duplicate check: empty day -> None",
          friday_mod.duplicate_entry_today([], "egg fried rice") is None)
    check("fifo: first batch with stock wins (earliest expiry first)",
          friday_mod.fifo_batch([
              {"id": 1, "qty_remaining": 0},
              {"id": 2, "qty_remaining": 1, "unit": "carton"},
              {"id": 3, "qty_remaining": 2}])["id"] == 2)
    check("fifo: no stock anywhere -> None",
          friday_mod.fifo_batch([{"id": 1, "qty_remaining": 0}]) is None)

    # -- 18. queue recording: configs / duplicates / recipes /
    #      barcodes / ambiguity / merges / shop resolve -------------
    class RecordFakeAPI(FakeAPI):
        """Stub for the queue-record paths: canned API answers."""

        def __init__(self, **kw):
            super().__init__()
            self.configs_rows = kw.get("configs_rows", [])
            self.recipes_rows = kw.get("recipes_rows", [])
            self.recipe_rows = kw.get("recipe_rows", {})
            self.product_rows = kw.get("product_rows", {})
            self.entries_rows = kw.get("entries_rows", [])
            self.search_rows = kw.get("search_rows", [])
            self.resolve_shop_result = kw.get("resolve_shop_result")
            self.barcode_result = kw.get("barcode_result")
            self.accounts_rows = kw.get("accounts_rows", [
                {"id": 1, "name": "Revolut Main"}])
            self.posted_calories = []
            self.posted_transactions = []
            self.posted_groceries = []
            self.merge_calls = []

        def accounts(self):
            return list(self.accounts_rows)

        def configs(self):
            return list(self.configs_rows)

        def recipes(self):
            return list(self.recipes_rows)

        def recipe(self, recipe_id):
            return self.recipe_rows.get(recipe_id)

        def product(self, product_id):
            return self.product_rows.get(product_id)

        def entries_on(self, entry_date):
            return list(self.entries_rows)

        def search_products(self, query):
            return list(self.search_rows)

        def resolve_shop(self, merchant):
            return self.resolve_shop_result

        def lookup_barcode(self, barcode, name=None):
            return self.barcode_result

        def merge_products(self, keep_id, drop_id):
            self.merge_calls.append((keep_id, drop_id))
            return {"keep_id": keep_id, "drop_id": drop_id}

        def add_calories(self, entry):
            self.posted_calories.append(dict(entry))
            return {"id": 101, **entry}

        def add_transaction(self, tx):
            self.posted_transactions.append(dict(tx))
            return {"id": 55, **tx}

        def add_grocery(self, item):
            self.posted_groceries.append(dict(item))
            return {"id": 77, "name": item.get("name")}

    shake_config = {"id": 1,
                    "name": "Coffee Shake 16oz + Vanilla Milk + "
                            "Collagen & Whey",
                    "kcal": 595}
    food_result = {
        "type": "food", "confidence": 90, "store": "Joe & The Juice",
        "items": [], "total_price": 7.85, "receipt_date": None,
        "dish": "Coffee Shake 16oz + Vanilla Milk + Collagen & Whey",
        "calories_visible": {"item": "Coffee Shake", "kcal": 595},
        "payment_method": "Zilch",
        "summary": "A coffee shake from Joe & The Juice"}

    api = RecordFakeAPI(
        configs_rows=[shake_config],
        resolve_shop_result={"shop_id": 3, "match": "name_exact",
                             "suggestion": None})
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 201, "kind": "food", "description": ""}, food_result)
    check("food: config suggestion is included, entry still logged",
          status == "done"
          and "Saved config: Coffee Shake 16oz + Vanilla Milk + "
              "Collagen & Whey, 595 kcal — log this config?" in summary
          and len(api.posted_calories) == 1,
          f"{status}: {summary}")
    check("food: the transaction carries the resolved shop_id",
          len(api.posted_transactions) == 1
          and api.posted_transactions[0].get("shop_id") == 3,
          str(api.posted_transactions))

    api = RecordFakeAPI(
        entries_rows=[{"item": "Coffee Shake 16oz + Vanilla Milk + "
                               "Collagen & Whey",
                      "time_eaten": "19:05", "kcal": 595}])
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 202, "kind": "food", "description": ""}, food_result)
    check("food: already logged today -> needs_review, nothing written",
          status == "needs_review"
          and "Already logged today at 19:05 — log again?" in summary
          and api.posted_calories == []
          and api.posted_transactions == [],
          f"{status}: {summary}")

    rice_result = {
        "type": "food", "confidence": 90, "store": None,
        "items": [{"name": "Egg fried rice", "quantity": 1}],
        "total_price": None, "receipt_date": None,
        "dish": "Egg fried rice",
        "calories_visible": {"item": "Egg fried rice", "kcal": 260},
        "summary": "A plate of egg fried rice"}
    api = RecordFakeAPI(
        recipes_rows=[{"id": 5, "name": "Egg fried rice"}],
        recipe_rows={5: {"id": 5, "name": "Egg fried rice",
                        "servings": 1,
                        "ingredients": [
                            {"product_id": 2,
                             "product_name": "Free-range eggs, 15-pack",
                             "qty": 1, "unit": "egg"}]}},
        product_rows={2: {"id": 2, "batches": [
            {"id": 7, "product_name": "Free-range eggs, 15-pack",
             "qty_remaining": 1, "unit": "carton",
             "expiry_date": "2026-12-14"}]}})
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 203, "kind": "food", "description": ""}, rice_result)
    check("food: recipe match links the entry and suggests the "
          "deduction (never applies it)",
          status == "done"
          and len(api.posted_calories) == 1
          and api.posted_calories[0].get("recipe_id") == 5
          and "Stock suggestion (not applied)" in summary
          and "deduct from Free-range eggs, 15-pack (batch 7, "
              "1 carton left, expires 2026-12-14)?" in summary,
          f"{status}: {summary}")

    api = RecordFakeAPI()
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 204, "kind": "food", "description": ""},
        {"type": "food", "confidence": 88, "store": None, "items": [],
         "total_price": None, "receipt_date": None,
         "dish": "Mystery soup", "calories_visible": None,
         "summary": "A bowl of soup"})
    check("food: no kcal anywhere -> needs_review, never stored as 0",
          status == "needs_review"
          and "no calorie figure is visible" in summary
          and "0 kcal" not in summary
          and api.posted_calories == [],
          f"{status}: {summary}")

    api = RecordFakeAPI(
        barcode_result={"source": "unknown",
                        "food": {"barcode": "5000111111111",
                                 "kcal": None},
                        "needs_review": True},
        resolve_shop_result={"shop_id": 1, "match": "name_exact",
                             "suggestion": None})
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 205, "kind": "groceries", "description": ""},
        {"type": "groceries", "confidence": 92, "store": "Tesco",
         "items": [{"name": "Mystery beans", "quantity": 1,
                    "unit": "tin", "price": 1.10,
                    "barcode": "5000111111111", "expiry_date": None}],
         "total_price": 1.10, "receipt_date": None, "dish": None,
         "calories_visible": None, "account": "Revolut Main",
         "summary": "A tin of beans"})
    check("groceries: unknown barcode -> batch still logged, upload "
          "needs_review, never 0 kcal",
          status == "needs_review"
          and len(api.posted_groceries) == 1
          and "barcode 5000111111111 is unknown" in summary
          and "never 0 kcal" in summary
          and "kcal" not in api.posted_groceries[0],
          f"{status}: {summary}")

    api = RecordFakeAPI(
        search_rows=[{"id": 1, "name": "Delight Dosa batter"},
                     {"id": 9, "name": "Delight Dosa batter 500g"}])
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 206, "kind": "groceries", "description": ""},
        {"type": "groceries", "confidence": 92, "store": "SpiceMarket",
         "items": [{"name": "Dosa batter", "quantity": 1,
                    "unit": "pack", "price": 2.50,
                    "expiry_date": None}],
         "total_price": 2.50, "receipt_date": None, "dish": None,
         "calories_visible": None, "account": "Revolut Main",
         "summary": "Dosa batter"})
    check("groceries: a line matching two products -> needs_review "
          "with the candidates, never auto-picked",
          status == "needs_review"
          and "Delight Dosa batter" in summary
          and "Delight Dosa batter 500g" in summary
          and "never auto-picked" in summary
          and api.posted_groceries == [],
          f"{status}: {summary}")

    api = RecordFakeAPI(
        search_rows=[{"id": 3, "name": "Tesco Milk"},
                     {"id": 8, "name": "tesco milk"}])
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 207, "kind": "groceries", "description": ""},
        {"type": "groceries", "confidence": 92, "store": "Tesco",
         "items": [{"name": "Tesco Milk", "quantity": 1,
                    "unit": "bottle", "price": 1.65,
                    "expiry_date": None}],
         "total_price": 1.65, "receipt_date": None, "dish": None,
         "calories_visible": None, "account": "Revolut Main",
         "summary": "Milk"})
    check("groceries: true duplicate products are merged via the API, "
          "not a third product",
          status == "done"
          and api.merge_calls == [(3, 8)]
          and len(api.posted_groceries) == 1
          and api.posted_groceries[0].get("product_id") == 3,
          f"{status}: {summary} merges={api.merge_calls}")

    receipt_result = {
        "type": "receipt", "confidence": 95, "store": "Tesco",
        "items": [{"name": "Milk", "quantity": 1, "unit": "bottle",
                   "price": 1.65, "expiry_date": None}],
        "total_price": 1.65, "receipt_date": "2026-12-01",
        "dish": None, "calories_visible": None,
        "payment_method": "Zilch",
        "summary": "Tesco receipt, 1 item"}
    api = RecordFakeAPI(resolve_shop_result=None)
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 208, "kind": "receipt", "description": ""}, receipt_result)
    check("receipt: API unreachable for shop resolve -> posted without "
          "shop_id, never invented",
          status == "done"
          and len(api.posted_transactions) == 1
          and "shop_id" not in api.posted_transactions[0],
          f"{status}: {summary} {api.posted_transactions}")

    api = RecordFakeAPI(
        resolve_shop_result={"shop_id": 1, "match": "name_exact",
                             "suggestion": None})
    fr = make_friday(api)
    status, summary, _w = fr.record_analysis(
        {"id": 209, "kind": "receipt", "description": ""}, receipt_result)
    check("receipt: resolved shop_id is posted on the transaction",
          status == "done"
          and api.posted_transactions[0].get("shop_id") == 1,
          f"{status}: {summary}")

    passed = sum(1 for _n, ok in CHECKS if ok)
    print(f"\n{passed}/{len(CHECKS)} checks passed")
    if passed != len(CHECKS):
        print("FAILURES:")
        for name, ok in CHECKS:
            if not ok:
                print(f"  - {name}")
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(0 if passed == len(CHECKS) else 1)


if __name__ == "__main__":
    main()
