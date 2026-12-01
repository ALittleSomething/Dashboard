#!/usr/bin/env python3
"""Nutrition overview (Calories tab upgrade): the service computation,
the /api/calories/overview endpoint and the rendered tab.

Covers: 14-day series (zero-filled on empty days), today's macro split
(4/4/9 kcal per gram), the 7-day average over logged days only, the
logging streak, the target-not-set state (no target is ever invented),
and the compact day cards (per-entry macro chips, sugar/sodium totals).
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import date, timedelta

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

TMP = tempfile.mkdtemp(prefix="calories-overview-test-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)
from dashboard.services.calories import nutrition_overview  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {extra}" if extra and not cond else ""))


def start_server(handler_or_app, host="127.0.0.1", port=0):
    from werkzeug.serving import make_server
    srv = make_server(host, port, handler_or_app, threaded=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


TODAY = date.today()


def _d(days_ago):
    return (TODAY - timedelta(days=days_ago)).strftime("%Y-%m-%d")


# (days_ago, item, kcal, protein, carbs, fat, sugars, sodium)
# No salt column any more (v11, audit R3): salt is sodium x 0.0025
# on display, so the seed carries sodium only.
SEED = (
    (0, "Coffee Shake", 595, 26, 86, 18, 85, 335),
    (0, "Chicken Cruncher", 268, 15, 20, 12, None, None),
    (1, "Large Mixed Popcorn", 736, None, None, None, None, None),
    (3, "Test Meal", 500, 10, 50, 20, None, None),
    (6, "Test Snack", 300, None, None, None, None, None),
    (10, "Test Lunch", 400, None, None, None, None, None),
    (13, "Test Breakfast", 200, None, None, None, None, None),
)


def seed_entries(conn):
    for days_ago, item, kcal, p, c, f, sugars, sodium in SEED:
        conn.execute(
            "INSERT INTO calorie_entries (entry_date, item, kcal, "
            "protein_g, carbs_g, fat_g, sugars_g, sodium_mg) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (_d(days_ago), item, kcal, p, c, f, sugars, sodium))
    conn.execute(
        "UPDATE settings SET value = '' WHERE key = 'daily_calorie_target'")
    conn.commit()


def main():
    # -- 1. seed a DB + migrate --------------------------------------
    app_mod.init_db()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0 on the seeded DB",
          r.returncode == 0, r.stderr[-300:])
    conn = app_mod.connect_db(DB)
    seed_entries(conn)

    # -- 2. service: nutrition_overview ------------------------------
    ov = nutrition_overview(conn)
    days = ov["days"]
    check("overview has 14 days, oldest first",
          len(days) == 14
          and days[0]["date"] == _d(13)
          and days[-1]["date"] == _d(0),
          f"got {len(days)} days, first {days[0]['date'] if days else '?'}")
    by_date = {d["date"]: d for d in days}
    check("14-day series: seeded days carry their totals",
          by_date[_d(0)]["kcal"] == 863
          and by_date[_d(1)]["kcal"] == 736
          and by_date[_d(3)]["kcal"] == 500
          and by_date[_d(6)]["kcal"] == 300
          and by_date[_d(10)]["kcal"] == 400
          and by_date[_d(13)]["kcal"] == 200,
          f"got {[by_date[_d(i)]['kcal'] for i in (0, 1, 3, 6, 10, 13)]}")
    check("14-day series: days with no entries are zero, not invented",
          by_date[_d(2)]["kcal"] == 0
          and by_date[_d(4)]["kcal"] == 0
          and by_date[_d(5)]["kcal"] == 0
          and by_date[_d(12)]["kcal"] == 0)
    check("day labels are MM-DD",
          days[0]["label"] == _d(13)[5:]
          and days[-1]["label"] == _d(0)[5:])

    t = ov["today"]
    check("today: entries + kcal + macros + sugar/sodium/salt",
          t["entries"] == 2 and t["kcal"] == 863
          and t["protein"] == 41 and t["carbs"] == 106 and t["fat"] == 30
          and t["sugars"] == 85 and t["sodium"] == 335 and t["salt"] == 0.84,
          f"got {t}")
    macros = {m["key"]: m for m in t["macros"]}
    check("today macros: kcal from grams at 4/4/9",
          macros["protein"]["kcal"] == 164
          and macros["carbs"]["kcal"] == 424
          and macros["fat"]["kcal"] == 270
          and t["macro_kcal"] == 858,
          f"got {[(k, macros[k]['kcal']) for k in macros]}")
    check("today macros: shares of the day's macro calories",
          macros["protein"]["pct"] == 19
          and macros["carbs"]["pct"] == 49
          and macros["fat"]["pct"] == 31,
          f"got {[(k, macros[k]['pct']) for k in macros]}")
    check("today macros carry their fixed colours",
          macros["protein"]["color"] == "#14b8a6"
          and macros["carbs"]["color"] == "#f59e0b"
          and macros["fat"]["color"] == "#8b5cf6")

    w = ov["week"]
    check("week: total over the last 7 days",
          w["total_kcal"] == 2399, f"got {w['total_kcal']}")
    check("week: days_logged counts only days with entries",
          w["days_logged"] == 4, f"got {w['days_logged']}")
    check("week: average is over logged days only (not 7)",
          w["avg_kcal"] == 599.8, f"got {w['avg_kcal']}")

    check("streak counts back from today while days are logged",
          ov["streak"] == 2, f"got {ov['streak']}")
    ov_next = nutrition_overview(conn, TODAY + timedelta(days=1))
    check("streak with nothing logged today counts from yesterday",
          ov_next["streak"] == 2 and ov_next["today"]["entries"] == 0,
          f"got streak {ov_next['streak']}, "
          f"today entries {ov_next['today']['entries']}")
    check("overview never invents a calorie target",
          "target" not in ov and "daily_calorie_target" not in ov)

    # -- 3. service: empty DB ----------------------------------------
    empty_db = os.path.join(DATA, "empty.db")
    econ = sqlite3.connect(empty_db)
    econ.executescript(open(os.path.join(REPO, "schema.sql"),
                            encoding="utf-8").read())
    econ.close()
    econ = app_mod.connect_db(empty_db)
    eov = nutrition_overview(econ)
    check("empty DB: 14 zero days, no today, no week, no streak",
          len(eov["days"]) == 14
          and all(d["kcal"] == 0 for d in eov["days"])
          and eov["today"]["entries"] == 0
          and eov["today"]["kcal"] == 0
          and all(m["pct"] == 0 for m in eov["today"]["macros"])
          and eov["week"]["avg_kcal"] == 0
          and eov["week"]["days_logged"] == 0
          and eov["streak"] == 0)
    econ.close()

    # -- 4. API: /api/calories/overview -------------------------------
    srv = start_server(app_mod.app)
    base = f"http://127.0.0.1:{srv.server_port}"
    r = requests.get(base + "/api/calories/overview",
                     headers={"X-Api-Key": "test-key"})
    check("GET /api/calories/overview with key -> 200",
          r.status_code == 200, f"got {r.status_code}")
    body = r.json() if r.status_code == 200 else {}
    check("API overview matches the service computation",
          body.get("today", {}).get("kcal") == 863
          and body.get("streak") == 2
          and len(body.get("days", [])) == 14
          and body.get("week", {}).get("avg_kcal") == 599.8,
          f"got {str(body)[:200]}")
    r = requests.get(base + "/api/calories/overview")
    check("GET /api/calories/overview without key -> 401",
          r.status_code == 401, f"got {r.status_code}")

    # -- 5. web: the Calories tab renders the upgrade -----------------
    s = requests.Session()
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("correct password logs in", r.status_code == 302,
          f"got {r.status_code}")
    r = s.get(base + "/dashboard?tab=calories")
    html = r.text
    check("Calories tab renders 200", r.status_code == 200,
          f"got {r.status_code}")
    check("tab shows the 14-day chart + macro donut headings",
          "Calories — last 14 days" in html
          and "Today's macros" in html, "headings missing")
    check("tab has the cal-chart + macro-donut canvases and JSON data",
          'id="cal-chart"' in html and 'id="macro-donut"' in html
          and 'id="cal-days-data"' in html
          and 'id="macro-today-data"' in html)
    check("tab shows the target as unset (never invented)",
          "Daily target not set" in html)
    check("tab shows today's total + week average + streak",
          "863" in html and "599.8" in html
          and "2-day logging streak" in html)
    check("day card head shows sugar + sodium totals",
          "Sugar 85g" in html and "Sodium 335mg" in html)
    check("per-entry macro chips are visible without opening details",
          "P 26g" in html and "C 86g" in html and "F 18g" in html)
    check("no Chart.js CDN anywhere on the tab (vendored only)",
          "cdn.jsdelivr.net" not in html
          and "cdnjs.cloudflare.com" not in html
          and "unpkg.com" not in html)

    # -- 6. target-set state ------------------------------------------
    conn.execute(
        "UPDATE settings SET value = '2000' "
        "WHERE key = 'daily_calorie_target'")
    conn.commit()
    r = s.get(base + "/dashboard?tab=calories")
    html = r.text
    check("with a target set, the tab shows it and what's left",
          "Daily target not set" not in html
          and "Target 2000 kcal" in html
          and "1137 left of target" in html,
          "target line missing")
    conn.close()

    srv.shutdown()
    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        sys.exit(1)
    print("ALL CALORIES OVERVIEW TESTS PASSED")


if __name__ == "__main__":
    main()
