#!/usr/bin/env python3
"""Roadmap tests — FRIDAY items 3, 4 and the item-12 hygiene parts
(local only, no live VPS, no Docker).

Run:  ~/workspace/.dash-venv/bin/python tests/test_roadmap_friday.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- Item 3: missed_rollover_days (0 / 1 / 3 missed days, no double-roll,
  failure leaves the day unmarked, retryable failure stops later days,
  last-rolled date seeded from rollover transfers after a restart).
- Item 4: stuck-queue sweeper — find_stuck_queue_items against a
  sqlite fixture table built WITH a claimed_at column (migration 010
  adds it for real; this file must not depend on migrate.py), and
  sweep_stuck_queue against a stub API (old processing item re-queued,
  recent processing / done / failed untouched, missing re-queue
  endpoint reported, not silently dropped).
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
                 queue_rows=None, requeue_mode="ok"):
        self.rollover_mode = rollover_mode  # "ok" | "none" | "retryable" | "warning"
        self.rollover_calls = []
        self.transfers_rows = transfers_rows if transfers_rows is not None else []
        self.transfers_calls = 0
        self.queue_rows = queue_rows if queue_rows is not None else []
        self.queue_list_calls = []
        self.requeue_mode = requeue_mode  # "ok" | "none"
        self.requeue_calls = []
        self.events = []    # (level, text, reason, detail)
        self.messages = []  # (to_agent, kind, text)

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
    rows = [{"transfer_date": "2026-12-01", "note": "Rollover: Combined"},
            {"transfer_date": "2026-11-30", "note": "Rollover: Personal"},
            {"transfer_date": "2026-12-01", "note": "Rent"},
            {"transfer_date": "2026-12-02", "note": "Rollover: Combined"}]
    check("seed: latest Rollover transfer date wins, non-rollover ignored",
          friday_mod.last_rolled_date_from_transfers(rows) == "2026-12-02")
    check("seed: no rollover transfers -> None",
          friday_mod.last_rolled_date_from_transfers(
              [{"transfer_date": "2026-12-01", "note": "Rent"}]) is None)
    check("seed: empty list -> None",
          friday_mod.last_rolled_date_from_transfers([]) is None)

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
        {"transfer_date": "2026-12-01", "note": "Rollover: Combined"},
        {"transfer_date": "2026-11-30", "note": "Rollover: Personal"},
        {"transfer_date": "2026-12-01", "note": "Rent"}])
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
