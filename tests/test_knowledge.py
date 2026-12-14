#!/usr/bin/env python3
"""Knowledge hub v1 + quota alerts + long-job timeout tests.

Run: ~/workspace/.dash-venv/bin/python tests/test_knowledge.py
"""
import os
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
TMP = tempfile.mkdtemp(prefix="knowledge-test-")
os.makedirs(os.path.join(TMP, "data"))
os.environ["DASHBOARD_DB"] = os.path.join(TMP, "data", "dashboard.db")
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"
os.environ["DASHBOARD_KNOWLEDGE_INBOX_DIR"] = os.path.join(TMP, "inbox")

import app as app_mod  # noqa: E402
from dashboard import config  # noqa: E402
from dashboard.db import get_db  # noqa: E402
from dashboard.services.agents_ui import quota_alert_level  # noqa: E402
from dashboard.services.jobs import create_job  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {extra}" if extra and not cond else ""))


def main():
    app_mod.init_db()
    client = app_mod.app.test_client()
    admin = {"X-Api-Key": "test-key"}

    # Auth: admin key only.
    check("list without key -> 401",
          client.get("/api/knowledge").status_code == 401)
    r = client.get("/api/knowledge", headers=admin)
    notes = r.get_json()["notes"]
    check("vault seeded", r.status_code == 200 and len(notes) >= 8,
          str(notes))
    folders = {n["folder"] for n in notes}
    check("all folders represented",
          folders == set(config.KNOWLEDGE_FOLDERS), str(folders))

    r = client.get("/api/knowledge/search?q=deploy+dashboard",
                   headers=admin)
    results = r.get_json()["results"]
    check("FTS5 search finds deploy runbook",
          any(x["path"] == "runbooks/deploy-dashboard.md"
              for x in results), str(results))
    r = client.get("/api/knowledge/search?q=%22+OR+*",
                   headers=admin)
    check("FTS syntax in query cannot break search",
          r.status_code in (200, 400))
    check("search empty query -> 400",
          client.get("/api/knowledge/search?q=",
                     headers=admin).status_code == 400)
    check("search bad folder -> 400",
          client.get("/api/knowledge/search?q=x&folder=etc",
                     headers=admin).status_code == 400)

    r = client.get("/api/knowledge/note",
                   query_string={"path": "system/security-baseline.md"},
                   headers=admin)
    check("read note", r.status_code == 200
          and "Tailscale-only" in r.get_json()["body"])
    for bad in ("../dashboard/config.py", "/etc/passwd",
                "system/../../etc/passwd", "secrets/x.md"):
        check(f"traversal refused: {bad}",
              client.get("/api/knowledge/note",
                         query_string={"path": bad},
                         headers=admin).status_code in (400, 404))

    # Proposal flow: inbox only, never overwrite, never people/.
    r = client.post("/api/knowledge/propose", headers=admin, json={
        "title": "Test proposal", "body": "hello hub",
        "folder": "runbooks", "proposed_by": "FRIDAY"})
    check("propose -> 201 awaiting_review", r.status_code == 201
          and r.get_json()["status"] == "awaiting_review", r.text[:200])
    first = r.get_json()["proposal"]
    r2 = client.post("/api/knowledge/propose", headers=admin, json={
        "title": "Test proposal", "body": "again", "folder": "runbooks"})
    check("second proposal does not overwrite",
          r2.status_code == 201
          and r2.get_json()["proposal"] != first)
    check("proposal file in inbox volume",
          os.path.isfile(os.path.join(TMP, "inbox", first)))
    check("propose into people/ refused",
          client.post("/api/knowledge/propose", headers=admin, json={
              "title": "x", "body": "y", "folder": "people"}
          ).status_code == 400)
    check("propose without key -> 401",
          client.post("/api/knowledge/propose",
                      json={"title": "x", "body": "y"}).status_code == 401)

    # Quota alert thresholds 50/20/5.
    check("quota levels", [quota_alert_level(p) for p in
          (100, 51, 50, 21, 20, 6, 5, 0, None)] ==
          ["ok", "ok", "notice", "notice", "warning", "warning",
           "critical", "critical", None])

    # Long-job timeout defaults + expiry covering the run window.
    with app_mod.app.app_context():
        db = get_db()
        ag = create_job(db, {"agent": "EDITH", "type": "antigravity",
                             "payload": {"mode": "plan"}})
        health = create_job(db, {"agent": "EDITH", "type": "health",
                                 "payload": {}})
        ps = create_job(db, {"agent": "EDITH", "type": "powershell",
                             "payload": {}})
        explicit = create_job(db, {"agent": "EDITH",
                                   "type": "antigravity",
                                   "payload": {"mode": "plan"},
                                   "timeout_seconds": 60})
    check("antigravity default timeout 3600",
          ag["timeout_seconds"] == 3600, str(ag["timeout_seconds"]))
    check("powershell default timeout 900",
          ps["timeout_seconds"] == 900)
    check("health default timeout 300", health["timeout_seconds"] == 300)
    check("explicit timeout wins", explicit["timeout_seconds"] == 60)
    from datetime import datetime, timezone
    def delta(job):
        exp = datetime.strptime(job["expires_at"], "%Y-%m-%dT%H:%M:%SZ")
        return (exp.replace(tzinfo=timezone.utc)
                - datetime.now(timezone.utc)).total_seconds()
    check("antigravity default expiry covers timeout+900",
          4400 < delta(ag) <= 4500, str(delta(ag)))
    check("health default expiry still ~1h",
          3500 < delta(health) <= 3600, str(delta(health)))

    print(f"\n{sum(CHECKS)}/{len(CHECKS)} checks passed")
    return 0 if all(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
