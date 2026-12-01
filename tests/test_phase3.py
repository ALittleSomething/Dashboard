#!/usr/bin/env python3
"""Phase 3 tests — thought logs, crew talk, Ask FRIDAY, Agents hub
(local only, temp DB).

Run:  /tmp/phase3-venv/bin/python tests/test_phase3.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- migration 003 -> 004 + 005 on a v3-shaped DB (user_version 3 -> 10, rows kept,
  re-run is a no-op)
- message API state machine (bad agent 400, bad kind 400, 401, 201)
- task API state machine (session auth, bad request 400, unknown agent
  404, double-claim 409, resolve-from-pending 409, bad status 400)
- FRIDAY task parsing (restart jellyfin / disk report / queue status /
  unknown -> decline with capability list, nothing executed)
- FRIDAY handle_task end-to-end (declines for docker/tailscaled/unknown,
  doing/queue/resources replies, task reply + message + thought triple)
- thought triples on events (reason/detail stored; healthy round logs
  exactly one calm line; no per-command SSH noise in the feed)
- Agents tab renders 200 with graph, feeds, Ask FRIDAY box, all five
  agents; /api/hub bundle (session auth); phase 1-2 regression
  (Agents tab roster, Uploads tab, /api/summary)

NOT tested here: `docker build` / `docker compose up` and the real
llava/dolphin-mistral models — Docker is not installed on this VM and
there is no GPU. The FRIDAY image build must be done on the VPS at
deploy time. FRIDAY runs here with SSH disabled + no Docker socket,
so host-service/container restarts are exercised only as far as their
guard paths (declined / unavailable) — the live restart paths were
covered by the phase 1-2 hand tests on the VPS.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "agents", "friday"))

TMP = tempfile.mkdtemp(prefix="phase3-test-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)
import friday as friday_mod  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" — {extra}" if extra and not cond else ""))


def build_v3_db(path):
    """A v3-shaped DB: v4 schema with the phase-3 objects removed,
    user_version 3, the 3 real entries + the 5-agent roster (a real v3
    DB already has the roster — migration 002 seeded it, so the 002
    step is correctly skipped when migrating 3 -> 4)."""
    conn = sqlite3.connect(path)
    conn.executescript(open(os.path.join(REPO, "schema.sql")).read())
    conn.execute("DROP TABLE agent_messages")
    conn.execute("DROP TABLE agent_tasks")
    conn.execute("ALTER TABLE agent_events DROP COLUMN reason")
    conn.execute("ALTER TABLE agent_events DROP COLUMN detail")
    conn.execute("PRAGMA user_version=3")
    for day, item, kcal in (("2026-11-29", "Coffee Shake", 595),
                            ("2026-11-29", "The Chicken Cruncher", 268),
                            ("2026-11-29", "Large Mixed Popcorn (Sweet and Salt)", 736)):
        conn.execute(
            "INSERT INTO calorie_entries (entry_date, item, kcal) VALUES (?,?,?)",
            (day, item, kcal))
    for name, payee, due in (("Rent", "YPP Lettings", 1),
                             ("Council Tax", None, 17)):
        conn.execute("INSERT INTO bills (name, payee, due_day) VALUES (?,?,?)",
                     (name, payee, due))
    for key in ("daily_calorie_target", "monthly_budget", "category_budgets"):
        conn.execute("INSERT INTO settings (key, value) VALUES (?, '')", (key,))
    for name, role, host, status, task in (
            ("JARVIS", "Orchestrator — the one you talk to in Muse chat",
             "Muse", "online", "Available — message me in chat"),
            ("EDITH", "Phone agent — notifications, calls, location on the S25 Ultra",
             "S25 Ultra", "off", "Not built yet"),
            ("FRIDAY", "VPS operations — maintenance, debugging, optimisation, keeping services up, queue watcher",
             "arc-server", "off", "Not running yet — deploy the FRIDAY service"),
            ("DUM-E", "Hands / worker — processes upload-queue items into the DB",
             "arc-server", "off", "Not built yet"),
            ("U", "Role TBD — candidate: dedicated queue manager",
             "TBD", "off", "Not built yet")):
        conn.execute(
            "INSERT INTO agents (name, role, host, status, current_task) "
            "VALUES (?,?,?,?,?)", (name, role, host, status, task))
    conn.commit()
    conn.close()


def start_server(handler_or_app, host="127.0.0.1", port=0):
    from werkzeug.serving import make_server
    srv = make_server(host, port, handler_or_app, threaded=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def main():
    # -- 1. migration 3 -> 5 on a v3-shaped DB -----------------------
    build_v3_db(DB)
    conn = sqlite3.connect(DB)
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("v3-shaped DB starts at user_version 3", v == 3, f"got {v}")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_events)")}
    check("v3 agent_events has no reason/detail columns",
          "reason" not in cols and "detail" not in cols, str(sorted(cols)))
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0", r.returncode == 0, r.stderr[-300:])
    conn = sqlite3.connect(DB)
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("migration stamps user_version 10", v == 10, f"got {v}")
    check("3 calorie entries preserved", conn.execute(
        "SELECT COUNT(*) FROM calorie_entries").fetchone()[0] == 3)
    check("1,599 kcal preserved", conn.execute(
        "SELECT SUM(kcal) FROM calorie_entries").fetchone()[0] == 1599)
    check("2 bills / 5 settings / 5 agents preserved "
          "(settings: 3 + contract_hours_per_week from migration 005 + "
          "1 budget setting — anchor day only — from migration 006; "
          "the old period start/end settings are no longer seeded)",
          conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 2
          and conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 5
          and conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 5)
    check("10 work days seeded by migration 005", conn.execute(
        "SELECT COUNT(*) FROM work_days").fetchone()[0] == 10)
    check("10 accounts + 2 budgets seeded by migration 006",
          conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 10
          and conn.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 2)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    check("agent_messages + agent_tasks tables exist",
          {"agent_messages", "agent_tasks"} <= tables, str(sorted(tables)))
    cols = {row[1] for row in conn.execute("PRAGMA table_info(agent_events)")}
    check("agent_events gained reason + detail columns",
          {"reason", "detail"} <= cols, str(sorted(cols)))
    msg_cols = {row[1] for row in conn.execute("PRAGMA table_info(agent_messages)")}
    check("agent_messages has from/to/kind/message",
          {"from_agent", "to_agent", "kind", "message"} <= msg_cols,
          str(sorted(msg_cols)))
    task_cols = {row[1] for row in conn.execute("PRAGMA table_info(agent_tasks)")}
    check("agent_tasks has agent/request/status/reply",
          {"agent", "request", "status", "reply"} <= task_cols,
          str(sorted(task_cols)))
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migration re-run is a clean no-op",
          r.returncode == 0 and "Already at user_version 10" in r.stdout,
          r.stdout[-200:])

    # -- 2. start the app + login ------------------------------------
    srv = start_server(app_mod.app)
    base = f"http://127.0.0.1:{srv.server_port}"
    hdr = {"X-Api-Key": "test-key"}
    s = requests.Session()
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("correct password logs in", r.status_code == 302, f"got {r.status_code}")
    r = s.get(base + "/dashboard?tab=agents")
    html = r.text
    check("Agents tab renders 200", r.status_code == 200, f"got {r.status_code}")
    for name in ("JARVIS", "EDITH", "FRIDAY", "DUM-E", "U"):
        check(f"Agents tab shows {name}", name in html)
    check("Agents tab has the node graph", 'id="hub-graph"' in html)
    check("Agents tab has the conversation feed", 'id="hub-messages"' in html)
    check("Agents tab has the thought log", 'id="hub-thoughts"' in html)
    check("Agents tab has the Ask FRIDAY box",
          'id="ask-friday-form"' in html and 'id="ask-friday-input"' in html
          and "Ask FRIDAY" in html)
    check("Agents tab has the FRIDAY health gauges", 'id="hub-gauges"' in html)
    check("Agents tab shows connector chips",
          "Docker" in html and "Chat" in html and "Upload queue" in html)
    check("Agents tab graph has all five nodes",
          html.count('class="hub-node"') == 5,
          f"got {html.count('class=\"hub-node\"')}")
    check("Agents tab graph has edges",
          html.count('class="hub-edge"') == 6,
          f"got {html.count('hub-edge')}")
    r = s.get(base + "/dashboard?tab=uploads")
    check("Uploads tab renders with the form",
          r.status_code == 200 and "Upload photos" in r.text
          and 'id="upload-form"' in r.text)
    r = requests.get(base + "/api/summary", headers=hdr)
    check("GET /api/summary still works (phase 1-2 regression)",
          r.status_code == 200 and r.json()["totals"]["entries"] == 3
          and r.json()["totals"]["total_kcal"] == 1599, r.text[:200])
    r = s.get(base + "/api/hub")
    check("GET /api/hub (session auth) returns the hub bundle",
          r.status_code == 200
          and {"agents", "agent_events", "agent_messages", "agent_tasks",
               "agent_stats", "agent_positions", "agent_edges"}
          <= set(r.json().keys()), r.text[:200])
    hub = r.json()
    check("hub bundle has 5 agents + zero gauges at start",
          len(hub["agents"]) == 5 and hub["agent_stats"]["checks"] == 0,
          json.dumps(hub["agent_stats"]))
    check("hub bundle carries the graph positions + edges",
          hub["agent_positions"].get("JARVIS") == [380, 128]
          and len(hub["agent_edges"]) == 6, json.dumps(hub["agent_positions"]))
    check("GET /api/hub without a session redirects to login",
          requests.get(base + "/api/hub", allow_redirects=False).status_code in (301, 302))

    # -- 3. message API state machine --------------------------------
    check("GET /api/agents/messages starts empty",
          requests.get(base + "/api/agents/messages", headers=hdr).json() == [])
    check("message API rejects a missing key",
          requests.get(base + "/api/agents/messages").status_code == 401)
    r = requests.post(base + "/api/agents/message", headers=hdr, json={
        "from_agent": "NOPE", "to_agent": "JARVIS", "kind": "handoff",
        "message": "hi"})
    check("message from an unknown agent -> 400", r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/agents/message", headers=hdr, json={
        "from_agent": "FRIDAY", "to_agent": "NOPE", "kind": "handoff",
        "message": "hi"})
    check("message to an unknown agent -> 400", r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/agents/message", headers=hdr, json={
        "from_agent": "FRIDAY", "to_agent": "JARVIS", "kind": "bogus",
        "message": "hi"})
    check("message with a bad kind -> 400", r.status_code == 400, r.text[:120])
    r = requests.post(base + "/api/agents/message", headers=hdr, json={
        "from_agent": "FRIDAY", "to_agent": "JARVIS", "kind": "handoff",
        "message": "Certs expire in 26 days — flagging for renewal"})
    check("message FRIDAY -> JARVIS -> 201",
          r.status_code == 201 and r.json()["kind"] == "handoff", r.text[:160])
    msgs = requests.get(base + "/api/agents/messages", headers=hdr).json()
    check("GET /api/agents/messages returns the real message",
          len(msgs) == 1 and msgs[0]["message"].startswith("Certs expire"),
          json.dumps(msgs)[:200])

    # -- 4. task API state machine -----------------------------------
    r = requests.post(base + "/api/agents/tasks", json={
        "agent": "FRIDAY", "request": "how's the disk?"},
        allow_redirects=False)
    check("task POST without a session redirects to login",
          r.status_code in (301, 302), f"got {r.status_code}")
    r = s.post(base + "/api/agents/tasks", json={"agent": "FRIDAY", "request": "  "})
    check("task with an empty request -> 400", r.status_code == 400, r.text[:120])
    r = s.post(base + "/api/agents/tasks", json={"agent": "NOPE", "request": "hi"})
    check("task for an unknown agent -> 404", r.status_code == 404, r.text[:120])
    r = s.post(base + "/api/agents/tasks", json={
        "agent": "FRIDAY", "request": "how's the disk?"})
    check("task POST (session) -> 201, pending, requested by Wenura",
          r.status_code == 201 and r.json()["status"] == "pending"
          and r.json()["requested_by"] == "Wenura", r.text[:160])
    task1 = r.json()
    tasks = requests.get(base + "/api/agents/tasks", headers=hdr).json()
    check("GET /api/agents/tasks lists it",
          len(tasks) == 1 and tasks[0]["id"] == task1["id"])
    r = requests.post(base + f"/api/agents/tasks/{task1['id']}/claim",
                      headers=hdr, json={"agent": "NOPE"})
    check("claim with an unknown agent -> 400", r.status_code == 400, r.text[:120])
    r = requests.post(base + f"/api/agents/tasks/{task1['id']}/claim",
                      headers=hdr, json={"agent": "FRIDAY"})
    check("claim pending -> working",
          r.status_code == 200 and r.json()["status"] == "working", r.text[:160])
    r = requests.post(base + f"/api/agents/tasks/{task1['id']}/claim",
                      headers=hdr, json={"agent": "FRIDAY"})
    check("double-claim -> 409", r.status_code == 409, r.text[:120])
    r = requests.post(base + f"/api/agents/tasks/{task1['id']}/resolve",
                      headers=hdr, json={"status": "bogus", "reply": "x"})
    check("resolve with a bad status -> 400", r.status_code == 400)
    r = requests.post(base + f"/api/agents/tasks/{task1['id']}/resolve",
                      headers=hdr, json={"status": "done",
                                         "reply": "Disk is 30% used."})
    check("resolve working -> done with reply",
          r.status_code == 200 and r.json()["status"] == "done"
          and r.json()["reply"] == "Disk is 30% used.", r.text[:160])
    r = requests.post(base + f"/api/agents/tasks/{task1['id']}/resolve",
                      headers=hdr, json={"status": "done", "reply": "again"})
    check("resolve on a done task -> 409", r.status_code == 409)
    r = s.post(base + "/api/agents/tasks", json={
        "agent": "FRIDAY", "request": "second task"})
    task2 = r.json()
    r = requests.post(base + f"/api/agents/tasks/{task2['id']}/resolve",
                      headers=hdr, json={"status": "done", "reply": "no claim"})
    check("resolve from pending -> 409", r.status_code == 409, r.text[:120])
    r = requests.post(base + "/api/agents/tasks/99999/claim",
                      headers=hdr, json={"agent": "FRIDAY"})
    check("claim on an unknown task -> 404", r.status_code == 404)
    r = requests.get(base + "/api/agents/tasks?status=bogus", headers=hdr)
    check("task list with a bad status filter -> 400", r.status_code == 400)
    r = requests.get(base + "/api/agents/tasks?status=pending", headers=hdr)
    check("task list filters by status",
          r.status_code == 200 and len(r.json()) == 1
          and r.json()[0]["id"] == task2["id"], r.text[:160])

    # -- 5. FRIDAY task parsing (pure function, no I/O) --------------
    parse = friday_mod.parse_task_request
    cases = [
        ("restart jellyfin", ("restart_service", "jellyfin")),
        ("please restart the dashboard container", ("restart_container", "dashboard")),
        ("restart docker", ("restart_service", "docker")),
        ("restart tailscaled", ("restart_service", "tailscaled")),
        ("restart open-webui", ("restart_container", "open-webui")),
        ("restart open webui", ("restart_container", "open-webui")),
        ("restart portainer", ("restart_container", "portainer")),
        ("how's the disk?", ("resources", None)),
        ("disk and memory please", ("resources", None)),
        ("what's the queue like?", ("queue", None)),
        ("are the certs ok?", ("certs", None)),
        ("how is everything?", ("status", None)),
        ("status report please", ("status", None)),
        ("what are you doing?", ("doing", None)),
        ("book me a flight to Paris", ("unknown", None)),
        ("", ("unknown", None)),
    ]
    for text, want in cases:
        got = parse(text)
        check(f"parse_task_request({text!r}) == {want}", got == want,
              f"got {got}")

    # -- 6. FRIDAY handle_task end-to-end (SSH off, no Docker) -------
    def make_friday():
        api = friday_mod.DashboardAPI(base, "test-key")
        ssh = friday_mod.SSHRunner("/nonexistent/key", "friday@127.0.0.1",
                                   enabled=False)
        return friday_mod.Friday(api, None, ssh, dry_run=True,
                                 health_urls=[("Dashboard", base + "/login", 200, False)],
                                 cert_domains=[], ollama_url="http://127.0.0.1:1",
                                 data_dir=DATA)

    def task_row(tid):
        rows = requests.get(base + "/api/agents/tasks", headers=hdr).json()
        return next(r for r in rows if r["id"] == tid)

    def ask(text):
        r = s.post(base + "/api/agents/tasks", json={
            "agent": "FRIDAY", "request": text})
        assert r.status_code == 201, r.text[:200]
        return r.json()["id"]

    fr = make_friday()
    tid = ask("restart docker")
    check("handle_task claims + handles the docker restart",
          fr.handle_task({"id": tid, "request": "restart docker",
                          "requested_by": "Wenura"}) is True)
    row = task_row(tid)
    check("restart docker -> declined (would cut her own connection)",
          row["status"] == "declined" and "docker" in (row["reply"] or ""),
          json.dumps(row)[:300])
    tid = ask("restart tailscaled")
    fr.handle_task({"id": tid, "request": "restart tailscaled",
                    "requested_by": "Wenura"})
    row = task_row(tid)
    check("restart tailscaled -> declined",
          row["status"] == "declined" and "tailscaled" in (row["reply"] or ""),
          json.dumps(row)[:300])
    tid = ask("book me a flight to Paris")
    fr.handle_task({"id": tid, "request": "book me a flight to Paris",
                    "requested_by": "Wenura"})
    row = task_row(tid)
    check("unknown request -> declined with the capability list",
          row["status"] == "declined"
          and "restart a service" in (row["reply"] or ""),
          json.dumps(row)[:300])
    tid = ask("what are you doing?")
    fr.handle_task({"id": tid, "request": "what are you doing?",
                    "requested_by": "Wenura"})
    row = task_row(tid)
    check("'what are you doing?' -> done with a plain-English reply",
          row["status"] == "done"
          and (row["reply"] or "").startswith("Right now I'm"),
          json.dumps(row)[:300])
    tid = ask("what's the queue like?")
    fr.handle_task({"id": tid, "request": "what's the queue like?",
                    "requested_by": "Wenura"})
    row = task_row(tid)
    check("queue status -> done, queue is empty",
          row["status"] == "done" and "queue is empty" in (row["reply"] or ""),
          json.dumps(row)[:300])
    tid = ask("how's the disk?")
    fr.handle_task({"id": tid, "request": "how's the disk?",
                    "requested_by": "Wenura"})
    row = task_row(tid)
    check("disk report -> done with live numbers",
          row["status"] == "done" and "disk" in (row["reply"] or ""),
          json.dumps(row)[:300])
    tid = ask("restart jellyfin")
    fr.handle_task({"id": tid, "request": "restart jellyfin",
                    "requested_by": "Wenura"})
    row = task_row(tid)
    check("restart jellyfin with no SSH -> done, honest 'no SSH' reply",
          row["status"] == "done" and "no SSH" in (row["reply"] or ""),
          json.dumps(row)[:300])
    msgs = requests.get(base + "/api/agents/messages", headers=hdr).json()
    replies = [m for m in msgs if m["from_agent"] == "FRIDAY"
               and m["to_agent"] == "JARVIS" and m["kind"] == "reply"]
    check("every handled task posted a reply message to JARVIS",
          len(replies) >= 7, f"got {len(replies)}")
    evs = requests.get(base + "/api/agents/events", headers=hdr).json()
    task_evs = [e for e in evs if e["event"].startswith("Task:")]
    check("every handled task logged a thought-triple event",
          len(task_evs) >= 7, f"got {len(task_evs)}")
    check("task events carry reason + detail (the triple)",
          all(e.get("reason") and e.get("detail") for e in task_evs),
          json.dumps(task_evs[0])[:300] if task_evs else "none")
    # poll_tasks picks up pending tasks on its own
    tid_a = ask("what are you doing?")
    tid_b = ask("what's the queue like?")
    fr.poll_tasks()
    check("poll_tasks resolves both pending tasks",
          task_row(tid_a)["status"] == "done"
          and task_row(tid_b)["status"] == "done")

    # -- 7. thought triples + the calm line (run_check) --------------
    # The test VM itself is 92% memory-used, which would correctly trip
    # FRIDAY's memory warning — so the calm-line round runs against
    # canned healthy numbers instead of the live host.
    def fake_host_command(cmd, timeout=30):
        if cmd.startswith("df"):
            return (0, "Filesystem Size Used Avail Use% Mounted on\n"
                       "/dev/root 100G 30G 70G 30% /\n", "")
        if cmd.startswith("free"):
            return (0, " total used free\n"
                       "Mem: 8000 3200 4800\n", "")
        if cmd.startswith("uptime"):
            return (0, " 12:00:00 up 1 day, load average: 0.50, 0.40, 0.30\n", "")
        return (1, "", "unknown command")
    fr.host_command = fake_host_command
    before = len(requests.get(base + "/api/agents/events", headers=hdr).json())
    fr.run_check()
    evs = requests.get(base + "/api/agents/events", headers=hdr).json()
    calm = [e for e in evs
            if e["event"] == "Health check: all clear — nothing to fix"]
    check("healthy round logs exactly one calm line",
          len(calm) == 1, f"got {len(calm)}")
    check("calm line carries reason + detail",
          bool(calm) and bool(calm[0].get("reason"))
          and bool(calm[0].get("detail")), json.dumps(calm[0])[:300] if calm else "none")
    check("calm line's detail lists what was checked",
          bool(calm) and "Checked:" in (calm[0].get("detail") or ""),
          (calm[0].get("detail") or "")[:200] if calm else "none")
    check("no per-command SSH noise in the feed any more",
          not any("SSH systemctl is-active" in e["event"] for e in evs))
    check("run_check posted no new alert-level events",
          not any(e["level"] == "alert" for e in evs[before:]),
          json.dumps([e for e in evs[before:] if e["level"] == "alert"])[:200])
    hub = s.get(base + "/api/hub").json()
    check("hub gauges count the calm line as one check run",
          hub["agent_stats"]["checks"] == 1,
          json.dumps(hub["agent_stats"]))
    # POST /api/agents/event stores reason + detail
    r = requests.post(base + "/api/agents/event", headers=hdr, json={
        "agent": "FRIDAY", "level": "info", "event": "Test thought",
        "reason": "Testing the triple.", "detail": "Did X. Result Y."})
    check("POST /api/agents/event with reason/detail -> 201",
          r.status_code == 201 and r.json().get("reason") == "Testing the triple."
          and r.json().get("detail") == "Did X. Result Y.", r.text[:200])

    # -- 8. compose files + requirements ------------------------------
    import yaml
    for f in ("docker-compose.yml",
              "agents/friday/docker-compose.yml"):
        data = yaml.safe_load(open(os.path.join(REPO, f)))
        check(f"compose file parses as YAML: {f}", isinstance(data, dict))
    fcomp = yaml.safe_load(
        open(os.path.join(REPO, "agents/friday/docker-compose.yml")))
    fenv = fcomp["services"]["friday"].get("environment") or {}
    check("FRIDAY compose sets the task poll interval",
          "FRIDAY_TASK_SECONDS" in fenv, str(sorted(fenv.keys())))

    srv.shutdown()
    passed = sum(1 for _n, ok in CHECKS if ok)
    print(f"\n{passed}/{len(CHECKS)} checks passed")
    if passed != len(CHECKS):
        print("FAILURES:")
        for name, ok in CHECKS:
            if not ok:
                print(f"  - {name}")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(0 if passed == len(CHECKS) else 1)


if __name__ == "__main__":
    main()
