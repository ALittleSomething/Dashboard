#!/usr/bin/env python3
"""Agents UI tests — page, data, approve, flag, sanitisation.

Run: ~/workspace/.dash-venv/bin/python tests/test_agents_ui.py
"""
import os
import re
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
TMP = tempfile.mkdtemp(prefix="agents-ui-test-")
os.makedirs(os.path.join(TMP, "data"))
os.environ["DASHBOARD_DB"] = os.path.join(TMP, "data", "dashboard.db")
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402
from dashboard import config  # noqa: E402
from dashboard.db import get_db  # noqa: E402
from dashboard.services.jobs import create_job  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name +
          (f" — {extra}" if extra and not cond else ""))


def main():
    app_mod.init_db()
    client = app_mod.app.test_client()

    r = client.get("/agents")
    check("page requires login", r.status_code in (301, 302))
    r = client.post("/login", data={"password": "test-pass"})
    check("login works", r.status_code in (301, 302))

    with app_mod.app.app_context():
        db = get_db()
        gated = create_job(db, {
            "agent": "EDITH", "type": "antigravity",
            "payload": {"mode": "accept-edits",
                        "task": "SECRET-TASK-TEXT"},
            "quota_before": {"percent_remaining": 82},
            "quota_reset_at": "2099-01-01T00:00:00Z"})
        create_job(db, {"agent": "FRIDAY", "type": "health",
                        "payload": {}})

    r = client.get("/agents")
    body = r.get_data(as_text=True)
    check("page renders shell", r.status_code == 200
          and "System map" in body and "agents-ui.js" in body)
    check("page has csrf meta", 'name="csrf-token"' in body)

    r = client.get("/agents/data")
    data = r.get_json()
    check("data 200 + etag", r.status_code == 200
          and bool(r.headers.get("ETag")))
    ids = [n["id"] for n in data["nodes"]]
    check("topology nodes", ids == [
        "JARVIS", "VPS", "PC", "FRIDAY", "FRIDAY-AG", "DUM-E",
        "EDITH", "EDITH-AG", "MOBILE"], str(ids))
    check("edges present", len(data["edges"]) >= 10)
    check("counts", data["counts"]["awaiting_approval"] == 1
          and data["counts"]["pending"] == 1, str(data["counts"]))
    edith_ag = [n for n in data["nodes"]
                if n["id"] == "EDITH-AG"][0]
    check("quota on EDITH-AG", edith_ag["quota"]
          ["percent_remaining"] == 82
          and edith_ag["quota"]["reset_at"].startswith("2099"))
    check("timeline present", len(data["timeline"]) >= 2)
    check("metrics", data["metrics"]["total"] == 2
          and "success_rate" in data["metrics"]
          and "latency_p50_s" in data["metrics"],
          str(data.get("metrics")))
    check("heatmap 7x24", len(data["heatmap"]["cells"]) == 7
          and all(len(r) == 24 for r in data["heatmap"]["cells"])
          and sum(sum(r) for r in data["heatmap"]["cells"]) == 2)
    check("series 24h", all(len(data["series"][k]) == 24
          for k in ("created", "completed", "failed")))
    check("by agent/type", len(data["by_agent"]) == 2
          and len(data["by_type"]) == 2)
    check("shell panels", all(x in body for x in (
          "aui-agent-list", "aui-metrics", "aui-heatmap",
          "aui-sparks", "aui-legend", "aui-live",
          "aui-approvals", "Live log")))
    check("payload never leaked",
          "SECRET-TASK-TEXT" not in r.get_data(as_text=True))

    etag = r.headers["ETag"]
    r2 = client.get("/agents/data",
                    headers={"If-None-Match": etag})
    check("etag 304", r2.status_code == 304 and not r2.data)

    r = client.get("/agents/data?agent=FRIDAY&status=pending"
                   "&type=health")
    jobs = r.get_json()["jobs"]
    check("filters", len(jobs) == 1
          and jobs[0]["agent"] == "FRIDAY", str(jobs))

    # Approve: browser POST without CSRF is rejected, with token ok.
    r = client.post(f"/agents/jobs/{gated['id']}/approve",
                    headers={"Origin": "http://localhost"})
    check("approve csrf enforced", r.status_code == 403)
    page = client.get("/agents").get_data(as_text=True)
    token = re.search(r'name="csrf-token" content="([^"]+)"',
                      page).group(1)
    r = client.post(f"/agents/jobs/{gated['id']}/approve",
                    data={"csrf_token": token},
                    headers={"Origin": "http://localhost"})
    check("approve works", r.status_code == 200
          and r.get_json()["status"] == "pending",
          r.get_data(as_text=True))

    # Quota alerts (50/20/5) + screenshot expiry visibility.
    with app_mod.app.app_context():
        db = get_db()
        low = create_job(db, {"agent": "FRIDAY", "type": "health",
                              "payload": {},
                              "quota_after": {"percent_remaining": 4}})
        shot = create_job(db, {"agent": "EDITH", "type": "screenshot",
                               "payload": {}})
        db.execute(
            "INSERT INTO job_screenshots (job_id, agent, rel_path, "
            "mime_type, size_bytes, sha256, status, created_at, "
            "expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (shot["id"], "EDITH", "2026/12/13/EDITH/job-x.png",
             "image/png", 123, "0"*64, "stored", "2026-12-13T00:00:00Z",
             "2099-01-01T00:00:00Z"))
        db.commit()
    data = client.get("/agents/data").get_json()
    check("quota alert critical at 4%",
          data["quota"]["FRIDAY"]["alert_level"] == "critical"
          and any(a["agent"] == "FRIDAY"
                  for a in data["quota_alerts"]), str(data["quota"]))
    shot_job = [j for j in data["jobs"] if j["id"] == shot["id"]][0]
    check("screenshot expiry visible in overview",
          shot_job["screenshot"]["status"] == "stored"
          and shot_job["screenshot"]["expires_at"].startswith("2099")
          and shot_job["screenshot"]["seconds_until_expiry"] > 0,
          str(shot_job))
    check("screenshot server path never leaked",
          "rel_path" not in str(data) and "job-x.png" not in str(data))
    check("job timeout visible", shot_job["timeout_seconds"] == 300)

    config.AGENTS_UI_ENABLED = False
    try:
        check("flag off 404s page",
              client.get("/agents").status_code == 404)
        check("flag off 404s data",
              client.get("/agents/data").status_code == 404)
    finally:
        config.AGENTS_UI_ENABLED = True

    print(f"\n{sum(CHECKS)}/{len(CHECKS)} checks passed")
    return 0 if all(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
