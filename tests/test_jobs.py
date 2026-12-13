#!/usr/bin/env python3
"""Jobs queue tests — migration 013 + jobs API (admin + agent).

Run: ~/workspace/.dash-venv/bin/python tests/test_jobs.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- migration 12 -> 14 (jobs / job_events / job_screenshots, v14,
  re-runnable)
- admin auth: X-Api-Key only on create/list/get/approve
- agent auth: X-Agent-Token checked against SHA-256 hashes from
  DASHBOARD_AGENT_TOKEN_HASHES JSON, plus the EDITH_AGENT_TOKEN_HASH
  fallback; wrong-agent and admin-key-as-token rejected
- approval gate: antigravity mode!=plan, destructive and
  confirm-tier payloads wait in awaiting_approval and cannot be
  claimed; antigravity plan runs straight away; approved=true at
  create and the approve endpoint both open the gate
- claim once: a claimed job is not handed out again
- result: only the claiming agent may report; quota_before /
  quota_after / quota_reset_at round-trip from create and result
- payload 64 KB / result 3 MB caps; invalid type rejected
- expiry: past expires_at -> expired, never claimed, audit event
- stale claims: requeued after claimed+timeout+180 s, failed after
  3 attempts
- audit trail: created/approved/claimed/completed/failed/expired/
  requeued events, with no payload content in the audit detail
- long-poll: /api/jobs/next?wait=5 returns a job created mid-wait
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

TMP = tempfile.mkdtemp(prefix="jobs-test-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

EDITH_TOKEN = "edith-test-token-not-a-real-secret"
FRIDAY_TOKEN = "friday-test-token-not-a-real-secret"
ALT_EDITH_TOKEN = "alt-edith-test-token-not-a-real-secret"


def sha256hex(text):
    return hashlib.sha256(text.encode()).hexdigest()


os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"
os.environ["DASHBOARD_AGENT_TOKEN_HASHES"] = json.dumps({
    "EDITH": sha256hex(EDITH_TOKEN),
    "FRIDAY": sha256hex(FRIDAY_TOKEN),
})
os.environ.pop("EDITH_AGENT_TOKEN_HASH", None)

import app as app_mod  # noqa: E402  (env must be set before import)
from dashboard import config  # noqa: E402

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


def db_exec(sql, params=()):
    conn = sqlite3.connect(DB)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def past_iso(seconds_ago):
    dt = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def main():
    # -- 1. migration 12 -> 13 ---------------------------------------
    app_mod.init_db()
    db_exec("DROP TABLE IF EXISTS job_screenshots")
    db_exec("DROP TABLE IF EXISTS job_events")
    db_exec("DROP TABLE IF EXISTS jobs")
    db_exec("PRAGMA user_version=12")
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0", r.returncode == 0,
          (r.stderr + r.stdout)[-500:])
    conn = sqlite3.connect(DB)
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    check("DB is user_version 14 after migration", v == 14, f"got {v}")
    check("jobs + events + screenshots tables created",
          {"jobs", "job_events", "job_screenshots"} <= tables, str(sorted(tables)))
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("second migrate.py run exits 0 (no-op)", r.returncode == 0,
          (r.stderr + r.stdout)[-300:])

    # -- 2. live server ----------------------------------------------
    srv = start_server(app_mod.app)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    admin = {"X-Api-Key": "test-key"}
    edith = {"X-Agent-Token": EDITH_TOKEN}
    friday = {"X-Agent-Token": FRIDAY_TOKEN}

    def create(body, headers=admin):
        return requests.post(base + "/api/jobs", headers=headers,
                             json=body)

    def next_job(headers=edith, agent="EDITH", wait=0):
        return requests.get(base + "/api/jobs/next", headers=headers,
                            params={"agent": agent, "wait": wait},
                            timeout=30)

    def get_job(job_id):
        return requests.get(base + f"/api/jobs/{job_id}", headers=admin)

    # auth: admin endpoints need the API key, agent endpoints the token
    check("POST /api/jobs without key -> 401",
          create({"type": "health"}, headers={}).status_code == 401)
    check("POST /api/jobs with agent token (not admin) -> 401",
          create({"type": "health"}, headers=edith).status_code == 401)
    check("GET /api/jobs without key -> 401",
          requests.get(base + "/api/jobs").status_code == 401)
    check("GET /api/jobs/next without token -> 401",
          next_job(headers={}).status_code == 401)
    check("GET /api/jobs/next with wrong token -> 401",
          next_job(headers={"X-Agent-Token": "nope"}).status_code == 401)
    check("GET /api/jobs/next with admin key as token -> 401",
          next_job(headers={"X-Agent-Token": "test-key"})
          .status_code == 401)
    check("EDITH token polling as FRIDAY -> 401",
          next_job(headers=edith, agent="FRIDAY").status_code == 401)
    check("empty queue long-poll wait=0 -> 204",
          next_job().status_code == 204)
    check("wait=abc -> 400",
          requests.get(base + "/api/jobs/next", headers=edith,
                       params={"agent": "EDITH", "wait": "abc"})
          .status_code == 400)

    # validation + caps
    check("invalid type -> 400",
          create({"type": "teleport"}).status_code == 400)
    check("payload over 64 KB -> 413",
          create({"type": "health",
                  "payload": {"blob": "x" * (64 * 1024)}})
          .status_code == 413)
    check("expires_at in the past -> 400",
          create({"type": "health", "expires_at": past_iso(60)})
          .status_code == 400)

    # -- 3. create -> claim once -> result + quota + audit -----------
    r = create({"agent": "EDITH", "type": "health",
                "payload": {"probe": "cpu",
                            "marker": "payload-secret-marker"},
                "quota_before": 80,
                "quota_reset_at": "2026-12-14T00:00:00Z"})
    check("create health job -> 201 pending", r.status_code == 201
          and r.json()["status"] == "pending", r.text[:200])
    job = r.json()
    expires = datetime.strptime(job["expires_at"], "%Y-%m-%dT%H:%M:%SZ")
    delta = (expires.replace(tzinfo=timezone.utc)
             - datetime.now(timezone.utc)).total_seconds()
    check("default expiry is ~1 h", 3500 < delta <= 3600, str(delta))
    check("quota_before + quota_reset_at stored from create",
          job["quota_before"] == 80
          and job["quota_reset_at"] == "2026-12-14T00:00:00Z",
          str(job))

    r = next_job()
    claimed = r.json() if r.status_code == 200 else {}
    check("agent claims the job (running, attempt 1)",
          r.status_code == 200 and claimed.get("id") == job["id"]
          and claimed.get("status") == "running"
          and claimed.get("claimed_by") == "EDITH"
          and claimed.get("attempts") == 1, r.text[:200])
    check("claimed job is not handed out again (claim once)",
          next_job().status_code == 204)

    r = requests.post(base + f"/api/jobs/{job['id']}/result",
                      headers=friday,
                      json={"status": "completed", "result": {}})
    check("result from a different agent -> 403",
          r.status_code == 403, f"got {r.status_code}")
    r = requests.post(base + f"/api/jobs/{job['id']}/result",
                      headers=edith,
                      json={"status": "completed",
                            "result": {"cpu": 12},
                            "quota_after": 79})
    check("claiming agent result -> completed with quota_after",
          r.status_code == 200 and r.json()["status"] == "completed"
          and r.json()["quota_after"] == 79
          and r.json()["quota_before"] == 80
          and r.json()["result"] == {"cpu": 12}, r.text[:200])
    r = requests.post(base + f"/api/jobs/{job['id']}/result",
                      headers=edith,
                      json={"status": "completed", "result": {}})
    check("second result on a completed job -> 409",
          r.status_code == 409, f"got {r.status_code}")

    r = get_job(job["id"])
    events = [e["event_type"] for e in r.json().get("events", [])]
    check("audit trail created/claimed/completed",
          events == ["created", "claimed", "completed"], str(events))
    check("audit detail holds no payload content",
          "payload-secret-marker" not in json.dumps(
              r.json().get("events", [])))

    # -- 4. approval gate --------------------------------------------
    r = create({"type": "antigravity",
                "payload": {"mode": "execute", "prompt": "do it"}})
    gated = r.json()
    check("antigravity mode!=plan -> awaiting_approval",
          r.status_code == 201
          and gated["status"] == "awaiting_approval"
          and gated["requires_approval"] is True, r.text[:200])
    check("awaiting_approval job cannot be claimed",
          next_job().status_code == 204)
    check("approve without key -> 401",
          requests.post(base + f"/api/jobs/{gated['id']}/approve",
                        json={"approved": True}).status_code == 401)
    check("approve with approved=false -> 400",
          requests.post(base + f"/api/jobs/{gated['id']}/approve",
                        headers=admin,
                        json={"approved": False}).status_code == 400)
    r = requests.post(base + f"/api/jobs/{gated['id']}/approve",
                      headers=admin, json={"approved": True})
    check("approve {approved:true} -> pending, approved",
          r.status_code == 200 and r.json()["status"] == "pending"
          and r.json()["approved"] is True, r.text[:200])
    r = next_job()
    check("approved job is claimable",
          r.status_code == 200 and r.json()["id"] == gated["id"])
    r = requests.post(base + f"/api/jobs/{gated['id']}/result",
                      headers=edith,
                      json={"status": "failed", "error": "boom",
                            "quota_before": 79, "quota_after": 70})
    check("failed result stores error + quota from result",
          r.status_code == 200 and r.json()["status"] == "failed"
          and r.json()["error"] == "boom"
          and r.json()["quota_before"] == 79
          and r.json()["quota_after"] == 70, r.text[:200])
    events = [e["event_type"]
              for e in get_job(gated["id"]).json()["events"]]
    check("audit trail created/approved/claimed/failed",
          events == ["created", "approved", "claimed", "failed"],
          str(events))

    r = create({"type": "antigravity",
                "payload": {"mode": "plan", "prompt": "look only"}})
    check("antigravity mode=plan -> pending straight away",
          r.json()["status"] == "pending"
          and r.json()["requires_approval"] is False, r.text[:200])
    plan_id = r.json()["id"]
    r = next_job()
    check("plan job claimed", r.status_code == 200
          and r.json()["id"] == plan_id)
    requests.post(base + f"/api/jobs/{plan_id}/result", headers=edith,
                  json={"status": "completed", "result": {"plan": []}})

    r = create({"type": "powershell",
                "payload": {"command": "Remove-Item x",
                            "destructive": True}})
    check("destructive payload -> awaiting_approval",
          r.json()["status"] == "awaiting_approval", r.text[:200])
    r = create({"type": "mouse",
                "payload": {"action": "click", "tier": "confirm"}})
    check("confirm-tier payload -> awaiting_approval",
          r.json()["status"] == "awaiting_approval", r.text[:200])
    r = create({"type": "keyboard",
                "payload": {"text": "hi", "requires_approval": True},
                "approved": True})
    check("approved=true at create opens the gate",
          r.json()["status"] == "pending"
          and r.json()["approved"] is True, r.text[:200])
    preapproved_id = r.json()["id"]
    events = [e["event_type"]
              for e in get_job(preapproved_id).json()["events"]]
    check("pre-approved create audits created+approved",
          events == ["created", "approved"], str(events))
    check("gated jobs stay unclaimed while approved one is claimed",
          next_job().json()["id"] == preapproved_id)
    requests.post(base + f"/api/jobs/{preapproved_id}/result",
                  headers=edith, json={"status": "completed",
                                       "result": {}})

    # list + status filter
    r = requests.get(base + "/api/jobs", headers=admin,
                     params={"status": "awaiting_approval"})
    check("list status filter returns only gated jobs",
          r.status_code == 200 and len(r.json()) == 2
          and all(j["status"] == "awaiting_approval"
                  for j in r.json()), r.text[:200])
    check("list with bogus status -> 400",
          requests.get(base + "/api/jobs", headers=admin,
                       params={"status": "bogus"}).status_code == 400)
    check("get unknown job -> 404", get_job(999999).status_code == 404)

    # -- 5. expiry ----------------------------------------------------
    r = create({"type": "screenshot", "payload": {},
                "ttl_seconds": 3600})
    expiring_id = r.json()["id"]
    db_exec("UPDATE jobs SET expires_at = ? WHERE id = ?",
            (past_iso(10), expiring_id))
    r = get_job(expiring_id)
    check("past expires_at -> expired on read",
          r.json()["status"] == "expired", r.text[:200])
    events = [e["event_type"] for e in r.json()["events"]]
    check("expiry audited", events == ["created", "expired"],
          str(events))
    check("expired job is never claimed", next_job().status_code == 204)
    far = create({"type": "health",
                  "expires_at": (datetime.now(timezone.utc)
                                 + timedelta(days=30))
                  .strftime("%Y-%m-%dT%H:%M:%SZ")}).json()
    far_delta = (datetime.strptime(far["expires_at"],
                                   "%Y-%m-%dT%H:%M:%SZ")
                 .replace(tzinfo=timezone.utc)
                 - datetime.now(timezone.utc)).total_seconds()
    check("expires_at clamped to 7 days max",
          7 * 86400 - 60 < far_delta <= 7 * 86400, str(far_delta))
    db_exec("UPDATE jobs SET expires_at = ? WHERE id = ?",
            (past_iso(10), far["id"]))  # keep the queue empty below

    # -- 6. stale claim requeue, then fail at max attempts -----------
    r = create({"type": "uia", "payload": {"find": "OK"},
                "timeout_seconds": 10})
    stale_id = r.json()["id"]
    for attempt in (1, 2, 3):
        r = next_job()
        check(f"stale job claimed (attempt {attempt})",
              r.status_code == 200 and r.json()["id"] == stale_id
              and r.json()["attempts"] == attempt, r.text[:160])
        # Backdate the claim past claimed + timeout + 180 s grace.
        db_exec("UPDATE jobs SET claimed_at = ? WHERE id = ?",
                (past_iso(10 + 180 + 60), stale_id))
        status = get_job(stale_id).json()["status"]
        expected = "pending" if attempt < 3 else "failed"
        check(f"stale attempt {attempt} -> {expected}",
              status == expected, f"got {status}")
    events = [e["event_type"] for e in get_job(stale_id).json()["events"]]
    check("audit trail shows requeued x2 then failed",
          events == ["created", "claimed", "requeued", "claimed",
                     "requeued", "claimed", "failed"], str(events))

    # -- 7. result cap -------------------------------------------------
    r = create({"type": "screenshot", "payload": {}})
    shot_id = r.json()["id"]
    check("screenshot job claimed", next_job().json()["id"] == shot_id)
    r = requests.post(base + f"/api/jobs/{shot_id}/result",
                      headers=edith,
                      json={"status": "completed",
                            "result": {"png_b64": "x" * (3 * 1024 * 1024)}})
    check("result over 3 MB -> 413", r.status_code == 413,
          f"got {r.status_code}")
    r = requests.post(base + f"/api/jobs/{shot_id}/result",
                      headers=edith,
                      json={"status": "completed",
                            "result": {"image_base64": "/9j/4HRlc3QtanBlZy1ieXRlc//Z", "format": "jpeg", "width": 1280, "height": 720, "monitor": 2}})
    check("job still completable after oversized result rejected",
          r.status_code == 200 and r.json()["status"] == "completed")


    # -- 7b. screenshot retention: private file, 3-day expiry -------
    job = get_job(shot_id).json()
    check("screenshot result has no base64",
          "image_base64" not in json.dumps(job["result"]))
    meta = job.get("screenshot") or {}
    check("screenshot metadata stored + expiry set",
          meta.get("status") == "stored" and meta.get("expires_at"),
          str(meta))
    shot_files = []
    for root, _dirs, files in os.walk(os.path.join(DATA, "screenshots")):
        shot_files += [os.path.join(root, f) for f in files]
    check("screenshot file organised by date/agent/job",
          len(shot_files) == 1 and "EDITH" in shot_files[0]
          and f"job-{shot_id}.jpg" in shot_files[0], str(shot_files))
    check("screenshot download needs admin key",
          requests.get(base + f"/api/jobs/{shot_id}/screenshot").status_code == 401)
    r = requests.get(base + f"/api/jobs/{shot_id}/screenshot", headers=admin)
    check("admin screenshot download 200 jpeg no-store",
          r.status_code == 200 and r.headers.get("Content-Type", "").startswith("image/jpeg")
          and "no-store" in r.headers.get("Cache-Control", ""))
    # legacy inline screenshot (pre-v14 shape) migrates on list
    r = create({"type": "screenshot", "payload": {}})
    legacy_id = r.json()["id"]
    check("legacy screenshot job claimed", next_job().json()["id"] == legacy_id)
    db_exec("UPDATE jobs SET status='completed', completed_at=?, result=? WHERE id=?",
            (past_iso(3600), json.dumps({"image_base64": "/9j/4HRlc3QtanBlZy1ieXRlc//Z", "width": 10}), legacy_id))
    job = get_job(legacy_id).json()
    check("legacy screenshot migrated out of result",
          "image_base64" not in json.dumps(job["result"])
          and (job.get("screenshot") or {}).get("status") == "stored",
          str(job.get("screenshot")))
    # expiry: force both past 3 days, list triggers cleanup
    db_exec("UPDATE job_screenshots SET expires_at=?", (past_iso(60),))
    requests.get(base + "/api/jobs", headers=admin)
    check("expired screenshot files deleted",
          not any(os.path.exists(f) for f in shot_files))
    job = get_job(shot_id).json()
    check("metadata kept marked expired after deletion",
          (job.get("screenshot") or {}).get("status") == "expired"
          and (job.get("screenshot") or {}).get("deleted_at"))
    check("expired screenshot download -> 410",
          requests.get(base + f"/api/jobs/{shot_id}/screenshot",
                       headers=admin).status_code == 410)

    # -- 8. long-poll returns a job created mid-wait ------------------
    outcome = {}

    def poll():
        started = time.monotonic()
        resp = next_job(wait=5)
        outcome["elapsed"] = time.monotonic() - started
        outcome["status"] = resp.status_code
        outcome["job"] = resp.json() if resp.status_code == 200 else None

    thread = threading.Thread(target=poll)
    thread.start()
    time.sleep(0.4)
    r = create({"type": "health", "payload": {"probe": "late"}})
    late_id = r.json()["id"]
    thread.join(timeout=10)
    check("long-poll returns job created mid-wait",
          outcome.get("status") == 200
          and outcome.get("job", {}).get("id") == late_id
          and outcome.get("job", {}).get("status") == "running"
          and outcome.get("elapsed", 0) >= 0.35, str(outcome))
    requests.post(base + f"/api/jobs/{late_id}/result", headers=edith,
                  json={"status": "completed", "result": {}})

    # -- 9. EDITH_AGENT_TOKEN_HASH fallback ----------------------------
    r = create({"type": "health", "payload": {}})
    fallback_id = r.json()["id"]
    saved_hashes = config.AGENT_TOKEN_HASHES
    saved_edith = config.EDITH_AGENT_TOKEN_HASH
    try:
        config.AGENT_TOKEN_HASHES = ""
        config.EDITH_AGENT_TOKEN_HASH = sha256hex(ALT_EDITH_TOKEN)
        check("JSON-map token rejected when only fallback configured",
              next_job().status_code == 401)
        r = next_job(headers={"X-Agent-Token": ALT_EDITH_TOKEN})
        check("EDITH_AGENT_TOKEN_HASH fallback token claims",
              r.status_code == 200 and r.json()["id"] == fallback_id,
              r.text[:160])
    finally:
        config.AGENT_TOKEN_HASHES = saved_hashes
        config.EDITH_AGENT_TOKEN_HASH = saved_edith
    r = requests.post(base + f"/api/jobs/{fallback_id}/result",
                      headers=edith,
                      json={"status": "completed", "result": {}})
    check("result accepted once JSON hashes restored",
          r.status_code == 200 and r.json()["status"] == "completed")

    srv.shutdown()
    failed = [name for name, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for name in failed:
            print(f"  - {name}")
        sys.exit(1)
    print("ALL JOBS CHECKS PASSED")


if __name__ == "__main__":
    main()
