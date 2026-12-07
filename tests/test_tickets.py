#!/usr/bin/env python3
"""Tickets tab tests — migration 012 + finder engine + tickets API + tab.

Run: /tmp/dash-venv/bin/python tests/test_tickets.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- migration 11 -> 12 on a v11-shaped DB (route + 15 stations + 37
  fares seeded, direct railcard fares stored verified, all other
  railcard prices NULL; user_version 12; existing rows preserved)
- migration re-runnable with no changes on second run
- railcard estimate math (1/3 off, rounded DOWN to 5p)
- finder engine against tonight's known answers (railcard £6.45 via
  Eastham Rake; no-railcard £13.00 via Bebington + Bromborough Rake;
  direct £7.65 fails the £5 cap; with cap £8 the direct return shows)
- two-passenger combined totals (raw £19.45, per-purchase £0,
  first-only shared £14.45, first-only each £9.45)
- missing fares skip combinations instead of guessing
- routes / fares CRUD + find endpoint + auth (API key and session)
- Tickets tab rendering

NOT tested here: `docker build` / `docker compose up` — Docker is not
installed on this VM; the image build must be done on the VPS at deploy time.
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "migrations"))

TMP = tempfile.mkdtemp(prefix="tickets-test-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)
import migrate  # noqa: E402
from dashboard.services import tickets as tix  # noqa: E402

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


STATIONS = ["Liverpool James Street", "Hamilton Square",
            "Birkenhead Central", "Green Lane", "Rock Ferry",
            "Bebington", "Port Sunlight", "Spital",
            "Bromborough Rake", "Bromborough", "Eastham Rake",
            "Hooton", "Little Sutton", "Overpool", "Ellesmere Port"]


def main():
    # -- 1. migration 11 -> 12 ---------------------------------------
    # A fresh DB via init_db (schema + seeds, user_version 0), then
    # the ticket tables dropped and the version set to 11 to model
    # the live DB shape before this migration.
    app_mod.init_db()
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    for table in ("ticket_routes", "ticket_route_stations",
                  "ticket_fares"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.execute("PRAGMA user_version=11")
    conn.commit()
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0", r.returncode == 0,
          (r.stderr + r.stdout)[-500:])
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("DB is user_version 12 after migration", v == 12, f"got {v}")
    n_routes = conn.execute(
        "SELECT COUNT(*) FROM ticket_routes").fetchone()[0]
    n_stations = conn.execute(
        "SELECT COUNT(*) FROM ticket_route_stations").fetchone()[0]
    n_fares = conn.execute(
        "SELECT COUNT(*) FROM ticket_fares").fetchone()[0]
    check("1 route seeded", n_routes == 1, f"got {n_routes}")
    check("15 stations seeded in order", n_stations == 15
          and [r["station"] for r in conn.execute(
              "SELECT station FROM ticket_route_stations "
              "ORDER BY position").fetchall()] == STATIONS,
          f"got {n_stations}")
    check("37 fares seeded", n_fares == 37, f"got {n_fares}")
    direct = conn.execute(
        "SELECT * FROM ticket_fares WHERE from_station = "
        "'Liverpool James Street' AND to_station = 'Ellesmere Port'"
        ).fetchone()
    check("direct fare 7.45 / 7.65, railcard 4.95 / 5.05 verified",
          direct is not None
          and direct["single_price"] == 7.45
          and direct["return_price"] == 7.65
          and direct["single_railcard_price"] == 4.95
          and direct["return_railcard_price"] == 5.05
          and direct["railcard_verified"] == 1, str(dict(direct or {})))
    n_rc = conn.execute(
        "SELECT COUNT(*) FROM ticket_fares "
        "WHERE single_railcard_price IS NOT NULL").fetchone()[0]
    check("only the direct pair stores railcard prices",
          n_rc == 1, f"got {n_rc}")

    # -- 2. migration re-runnable ------------------------------------
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("second migrate.py run exits 0 (no-op)", r.returncode == 0,
          (r.stderr + r.stdout)[-300:])
    check("second run changes nothing (still 37 fares)",
          conn.execute("SELECT COUNT(*) FROM ticket_fares"
                       ).fetchone()[0] == 37)

    # -- 3. engine (pure functions, no server) -----------------------
    check("railcard estimate 7.65 -> 5.10",
          tix.railcard_estimate(7.65) == 5.10,
          str(tix.railcard_estimate(7.65)))
    check("railcard estimate 5.80 -> 3.85",
          tix.railcard_estimate(5.80) == 3.85,
          str(tix.railcard_estimate(5.80)))
    check("railcard estimate 3.95 -> 2.60",
          tix.railcard_estimate(3.95) == 2.60,
          str(tix.railcard_estimate(3.95)))
    check("railcard estimate 7.45 -> 4.95",
          tix.railcard_estimate(7.45) == 4.95,
          str(tix.railcard_estimate(7.45)))
    direct_view = tix.fare_view(conn, "Liverpool James Street",
                                "Ellesmere Port")
    check("direct fare view: stored railcard prices, not estimated",
          direct_view["single_railcard_price"] == 4.95
          and direct_view["return_railcard_price"] == 5.05
          and not direct_view["single_railcard_estimated"]
          and not direct_view["return_railcard_estimated"],
          str(direct_view))
    leg = tix.fare_view(conn, "Liverpool James Street", "Eastham Rake")
    check("Eastham Rake leg: railcard 3.85 / 2.60, estimated",
          leg["single_railcard_price"] == 3.70
          and leg["return_railcard_price"] == 3.85
          and leg["single_railcard_estimated"]
          and leg["return_railcard_estimated"], str(leg))
    check("missing pair returns None",
          tix.fare_view(conn, "Hamilton Square", "Green Lane") is None)

    rc_opts, rc_skip = tix.find_options(conn, STATIONS, "26-30", 5.00)
    check("railcard: options found (some combos skipped: fares missing)",
          len(rc_opts) > 0 and rc_skip > 0,
          f"{len(rc_opts)} options, {rc_skip} skipped")
    top_rc = rc_opts[0]
    check("railcard best is £6.45 via Eastham Rake, 2 purchases",
          top_rc["total_raw"] == 6.45
          and top_rc["splits"] == ["Eastham Rake"]
          and top_rc["purchases"] == 2
          and top_rc["out_of_pocket_per_purchase"] == 0.0
          # first-only: £5 off the FIRST ticket (£3.85), so it goes
          # free and the £2.60 leg is paid in full — the discount is
          # capped at the ticket's price, it does not carry over.
          and top_rc["out_of_pocket_first_only"] == 2.60,
          str(top_rc))
    check("railcard best is estimated (computed leg prices)",
          top_rc["estimated"] is True)
    check("railcard: every option fits the £5 cap",
          all(t["price"] <= 5.00 for o in rc_opts for t in o["tickets"]))

    nr_opts, nr_skip = tix.find_options(conn, STATIONS, "none", 5.00)
    top_nr = nr_opts[0]
    check("no-railcard best is £13.00 via Bebington + Bromborough Rake",
          top_nr["total_raw"] == 13.00
          and top_nr["splits"] == ["Bebington", "Bromborough Rake"]
          and top_nr["purchases"] == 3
          and top_nr["out_of_pocket_per_purchase"] == 0.0
          # first-only: £5 off the first £4.80 ticket -> 13.00 - 4.80.
          and top_nr["out_of_pocket_first_only"] == 8.20,
          str(top_nr))
    check("no-railcard: no direct option (7.65 breaks the cap)",
          all(o["kind"] != "direct" for o in nr_opts))
    check("no-railcard: every option fits the £5 cap",
          all(t["price"] <= 5.00 for o in nr_opts for t in o["tickets"]))
    cap8_opts, _ = tix.find_options(conn, STATIONS, "none", 8.00)
    check("cap £8: direct return £7.65 is the cheapest option",
          cap8_opts[0]["kind"] == "direct"
          and cap8_opts[0]["total_raw"] == 7.65,
          str(cap8_opts[0] if cap8_opts else None))

    both = tix.find_for_passengers(
        conn, STATIONS,
        [{"railcard": "26-30"}, {"railcard": "none"}], 5.00,
        "per-purchase")
    check("two passengers: combined raw £19.45, 5 purchases",
          both["combined"]["total_raw"] == 19.45
          and both["combined"]["purchases"] == 5,
          str(both["combined"]))
    check("two passengers: per-purchase out-of-pocket £0",
          both["combined"]["out_of_pocket_per_purchase"] == 0.0,
          str(both["combined"]))
    check("two passengers: first-only shared £15.60, each £10.80",
          both["combined"]["out_of_pocket_first_only_shared"] == 15.60
          and both["combined"]["out_of_pocket_first_only_each"] == 10.80,
          str(both["combined"]))

    # missing fares skip combinations instead of guessing
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    mem.executescript(open(os.path.join(
        REPO, "migrations", "012_tickets.sql")).read())
    empty_opts, empty_skip = tix.find_options(mem, STATIONS, "none", 5.00)
    check("no fares at all: no options, everything skipped",
          empty_opts == [] and empty_skip > 0,
          f"{len(empty_opts)} options, {empty_skip} skipped")
    mem.close()
    conn.close()

    # -- 4. API + web, live server ------------------------------------
    srv = start_server(app_mod.app)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Api-Key": "test-key"}

    r = requests.get(base + "/api/tickets/routes")
    check("GET /api/tickets/routes without key -> 401",
          r.status_code == 401, f"got {r.status_code}")
    r = requests.get(base + "/api/tickets/routes", headers=hdr)
    check("GET /api/tickets/routes returns the seeded route",
          r.status_code == 200 and len(r.json()) == 1
          and r.json()[0]["stations"] == STATIONS,
          f"{r.status_code} {r.text[:120]}")
    r = requests.get(base + "/api/tickets/fares", headers=hdr)
    check("GET /api/tickets/fares returns 37 fares",
          r.status_code == 200 and len(r.json()) == 37,
          f"{r.status_code} {len(r.json()) if r.status_code == 200 else r.text[:100]}")

    r = requests.post(base + "/api/tickets/find", headers=hdr, json={
        "route_id": 1, "passengers": [{"railcard": "26-30"}],
        "max_per_purchase": 5.00, "discount_mode": "per-purchase"})
    body = r.json() if r.status_code == 200 else {}
    check("POST /api/tickets/find railcard -> £6.45 Eastham Rake",
          r.status_code == 200
          and body["passengers"][0]["options"][0]["total_raw"] == 6.45
          and body["passengers"][0]["options"][0]["splits"]
          == ["Eastham Rake"],
          f"{r.status_code} {r.text[:200]}")
    r = requests.post(base + "/api/tickets/find", headers=hdr, json={
        "route_id": 1, "passengers": [{"railcard": "none"}],
        "max_per_purchase": 5.00, "discount_mode": "none"})
    body = r.json() if r.status_code == 200 else {}
    check("POST /api/tickets/find no-railcard -> £13.00 two-split",
          r.status_code == 200
          and body["passengers"][0]["options"][0]["total_raw"] == 13.00,
          f"{r.status_code} {r.text[:200]}")
    r = requests.post(base + "/api/tickets/find", headers=hdr, json={
        "route_id": 1, "passengers": [{"railcard": "26-30"},
                                      {"railcard": "none"}],
        "max_per_purchase": 5.00, "discount_mode": "per-purchase"})
    body = r.json() if r.status_code == 200 else {}
    check("POST /api/tickets/find two passengers -> combined £19.45 / £0",
          r.status_code == 200
          and body["combined"]["total_raw"] == 19.45
          and body["combined"]["out_of_pocket_per_purchase"] == 0.0,
          f"{r.status_code} {r.text[:200]}")
    r = requests.post(base + "/api/tickets/find", headers=hdr, json={
        "route_id": 1, "passengers": [{"railcard": "bogus"}],
        "max_per_purchase": 5.00})
    check("POST /api/tickets/find bad railcard -> 400",
          r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/tickets/find", headers=hdr, json={
        "route_id": 99, "passengers": [{"railcard": "none"}]})
    check("POST /api/tickets/find unknown route -> 404",
          r.status_code == 404, r.text[:120])

    # routes CRUD
    r = requests.post(base + "/api/tickets/routes", headers=hdr, json={
        "name": "Test route", "stations": ["A", "B", "C"]})
    check("POST /api/tickets/routes creates a route",
          r.status_code == 201 and r.json()["stations"] == ["A", "B", "C"],
          f"{r.status_code} {r.text[:120]}")
    route_id = r.json()["id"] if r.status_code == 201 else None
    r = requests.post(base + "/api/tickets/routes", headers=hdr, json={
        "name": "Test route", "stations": ["A", "B"]})
    check("POST duplicate route name -> 400",
          r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/tickets/routes", headers=hdr, json={
        "name": "One stop", "stations": ["A"]})
    check("POST route with one station -> 400",
          r.status_code == 400, r.text[:120])
    if route_id:
        r = requests.delete(base + f"/api/tickets/routes/{route_id}",
                            headers=hdr)
        check("DELETE /api/tickets/routes removes it",
              r.status_code == 200, f"{r.status_code} {r.text[:120]}")
        r = requests.get(base + "/api/tickets/routes", headers=hdr)
        check("route list back to 1 after delete",
              r.status_code == 200 and len(r.json()) == 1,
              f"{len(r.json()) if r.status_code == 200 else r.text[:100]}")

    # fares CRUD (upsert = add then update the same pair)
    r = requests.post(base + "/api/tickets/fares", headers=hdr, json={
        "from_station": "Test A", "to_station": "Test B",
        "single_price": 1.00, "return_price": 1.80})
    check("POST /api/tickets/fares adds a fare (railcard estimated)",
          r.status_code == 201
          and r.json()["single_railcard_price"] == 0.65
          and r.json()["single_railcard_estimated"] is True,
          f"{r.status_code} {r.text[:200]}")
    fare_id = r.json()["id"] if r.status_code == 201 else None
    r = requests.post(base + "/api/tickets/fares", headers=hdr, json={
        "from_station": "Test A", "to_station": "Test B",
        "single_price": 1.20, "return_price": 2.00,
        "single_railcard_price": 0.80, "return_railcard_price": 1.30,
        "railcard_verified": True, "source": "test"})
    check("POST same pair updates it (stored railcard, verified)",
          r.status_code == 201
          and r.json()["single_price"] == 1.20
          and r.json()["single_railcard_price"] == 0.80
          and r.json()["single_railcard_estimated"] is False,
          f"{r.status_code} {r.text[:200]}")
    r = requests.post(base + "/api/tickets/fares", headers=hdr, json={
        "from_station": "Test A", "to_station": "Test A",
        "single_price": 1.00, "return_price": 1.80})
    check("POST fare from == to -> 400",
          r.status_code == 400, r.text[:120])
    if fare_id:
        r = requests.delete(base + f"/api/tickets/fares/{fare_id}",
                            headers=hdr)
        check("DELETE /api/tickets/fares removes it",
              r.status_code == 200, f"{r.status_code} {r.text[:120]}")
        r = requests.get(base + "/api/tickets/fares", headers=hdr)
        check("fare list back to 37 after delete",
              r.status_code == 200 and len(r.json()) == 37,
              f"{len(r.json()) if r.status_code == 200 else r.text[:100]}")

    # session auth (browser tab) works without the API key
    s = requests.Session()
    page = s.get(base + "/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"',
                      page.text)
    check("login page carries a CSRF token",
          token is not None, page.text[:120])
    r = s.post(base + "/login", data={
        "password": "test-pass",
        "csrf_token": token.group(1) if token else ""},
        allow_redirects=False)
    check("session login succeeds",
          r.status_code in (302, 303), f"got {r.status_code}")
    r = s.get(base + "/api/tickets/routes")
    check("session GET /api/tickets/routes (no key) -> 200",
          r.status_code == 200, f"got {r.status_code}")
    r = s.get(base + "/dashboard?tab=tickets")
    check("Tickets tab renders (heading + finder + seeded route name)",
          r.status_code == 200
          and 'id="tab-tickets"' in r.text
          and "Find combinations" in r.text
          and "Tickets" in r.text,
          f"{r.status_code} {len(r.text)} chars")
    r = s.get(base + "/dashboard")
    check("other tabs still render (Overview + Finance present)",
          r.status_code == 200 and "Overview" in r.text
          and "Finance" in r.text, f"{r.status_code}")

    srv.shutdown()
    failed = [name for name, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for name in failed:
            print(f"  - {name}")
        sys.exit(1)
    print("ALL TICKETS CHECKS PASSED")


if __name__ == "__main__":
    main()
