#!/usr/bin/env python3
"""Roadmap item 6 tests — HTMX (vendored) + Tailwind (standalone CLI)
frontend foundation, Agents hub polling as the proof surface
(local only, temp DB).

Run:  ~/workspace/.dash-venv/bin/python tests/test_roadmap_frontend.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- vendored HTMX: dashboard/static/vendor/htmx.min.js exists, is a
  plausible minified bundle (~40-50 KB), carries a real htmx version
  string (1.9.12), and is served from /static/vendor/ (no CDN)
- Tailwind standalone CLI: tools/tailwindcss exists locally, is
  executable, reports tailwindcss v3.4.17; the Dockerfile downloads
  that same version at image-build time from GitHub releases (the
  43 MB binary cannot ride the snapshot push) and builds the CSS
  with it (no Node / npm anywhere in the image build); the generated
  dashboard/static/css/tailwind.css exists, is non-empty, and is
  regenerated in-test by ./tools/build-tailwind.sh (the same CLI
  command the Dockerfile runs)
- the dashboard shell loads both (htmx script + tailwind.css link)
  and no longer ships the hand-rolled hub poller (no refreshHub /
  setInterval / fetch('/api/hub') in the page)
- GET /hub-fragment (session auth): 200, renders the same hub data as
  the JSON bundle (agent names/statuses, thought log, conversation
  feed, health gauges, node graph), carries the HTMX polling
  attributes, and does NOT contain the Ask FRIDAY form (that card is
  not part of the polled fragment, by design)
- GET /api/hub is unchanged (same bundle, same keys, 5 agents)
- the Agents tab renders with #hub-live in place

NOT tested here: `docker build` / `docker compose up` — Docker is not
installed on this VM. The Dockerfile change is verified by parsing:
the Tailwind build step is present and its exact command is executed
locally in-test (build-tailwind.sh). The image build itself must be
verified at deploy time by the coordinator.
"""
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

TMP = tempfile.mkdtemp(prefix="roadmap-frontend-test-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)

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


def main():
    # -- 1. vendored HTMX --------------------------------------------
    htmx_path = os.path.join(REPO, "dashboard", "static", "vendor",
                             "htmx.min.js")
    check("vendored HTMX file exists",
          os.path.isfile(htmx_path))
    htmx_size = os.path.getsize(htmx_path) if os.path.isfile(htmx_path) else 0
    check("vendored HTMX is a plausible minified bundle (30-60 KB)",
          30000 <= htmx_size <= 60000, f"got {htmx_size} bytes")
    htmx_src = open(htmx_path, encoding="utf-8", errors="replace").read() \
        if os.path.isfile(htmx_path) else ""
    m = re.search(r"version\s*:\s*[\"'](\d+\.\d+\.\d+)[\"']", htmx_src)
    check("vendored HTMX carries a real htmx version string",
          m is not None, f"got {m.group(1) if m else 'no match'}")
    check("vendored HTMX is 1.9.12 (latest stable 1.x)",
          m is not None and m.group(1) == "1.9.12",
          f"got {m.group(1) if m else 'no match'}")
    check("vendored HTMX is the real bundle (htmx API surface)",
          htmx_src.count("htmx") > 10
          and "addTriggerHandler" in htmx_src
          and "XMLHttpRequest" in htmx_src)

    # -- 2. Tailwind standalone CLI ----------------------------------
    cli_path = os.path.join(REPO, "tools", "tailwindcss")
    check("Tailwind standalone CLI binary exists", os.path.isfile(cli_path))
    check("Tailwind CLI binary is executable",
          os.path.isfile(cli_path) and os.access(cli_path, os.X_OK))
    r = subprocess.run([cli_path, "--help"], capture_output=True, text=True)
    check("Tailwind CLI runs and reports v3.4.17",
          r.returncode == 0 and "tailwindcss v3.4.17" in (r.stdout + r.stderr),
          (r.stdout + r.stderr)[:120])
    check("Tailwind input CSS exists",
          os.path.isfile(os.path.join(REPO, "tools", "tailwind-input.css")))
    inp = open(os.path.join(REPO, "tools", "tailwind-input.css"),
               encoding="utf-8").read()
    check("Tailwind input uses utilities only (no Preflight/base)",
          "@tailwind utilities" in inp and "@tailwind base" not in inp)
    check("Tailwind input documents local regeneration",
          "build-tailwind.sh" in inp)

    # -- 3. generated CSS + the Dockerfile build step -----------------
    css_path = os.path.join(REPO, "dashboard", "static", "css",
                            "tailwind.css")
    check("generated tailwind.css exists", os.path.isfile(css_path))
    css_size = os.path.getsize(css_path) if os.path.isfile(css_path) else 0
    check("generated tailwind.css is non-empty", css_size > 0,
          f"got {css_size} bytes")
    css = open(css_path, encoding="utf-8").read() \
        if os.path.isfile(css_path) else ""
    check("generated tailwind.css has the HTMX helper class",
          ".htmx-indicator" in css)
    check("generated tailwind.css has utilities scanned from templates",
          ".min-w-0" in css and ".antialiased" in css)
    # Regenerate in-test with the same command the Dockerfile runs.
    r = subprocess.run(
        [os.path.join(REPO, "tools", "build-tailwind.sh")],
        capture_output=True, text=True, cwd=REPO)
    check("tools/build-tailwind.sh regenerates the CSS (exit 0)",
          r.returncode == 0, r.stderr[-300:])
    css2 = open(css_path, encoding="utf-8").read()
    check("regenerated tailwind.css is still non-empty + has the helper",
          len(css2) > 0 and ".htmx-indicator" in css2,
          f"got {len(css2)} bytes")
    dockerfile = open(os.path.join(REPO, "Dockerfile"), encoding="utf-8").read()
    check("Dockerfile copies the Tailwind input + build script",
          "COPY tools/tailwind-input.css" in dockerfile
          and "tools/build-tailwind.sh" in dockerfile)
    check("Dockerfile downloads the Tailwind CLI at build time (v3.4.17, arch-aware)",
          "tailwindcss/releases/download/v3.4.17/tailwindcss-linux-${TAILWIND_ARCH}"
          in dockerfile
          and "aarch64) TAILWIND_ARCH=arm64" in dockerfile
          and "x86_64) TAILWIND_ARCH=x64" in dockerfile)
    check("Dockerfile builds Tailwind CSS with the CLI",
          "/tmp/tailwindcss" in dockerfile
          and "-i tools/tailwind-input.css" in dockerfile
          and "-o dashboard/static/css/tailwind.css" in dockerfile
          and '--content "templates/**/*.html"' in dockerfile)
    check("Dockerfile build step uses no Node / npm",
          "npm install" not in dockerfile
          and "FROM node" not in dockerfile
          and "nodejs" not in dockerfile)

    # -- 4. seed a DB + start the app ---------------------------------
    app_mod.init_db()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0 on the seeded DB",
          r.returncode == 0, r.stderr[-300:])
    conn = sqlite3.connect(DB)
    check("5 agents seeded",
          conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 5)
    # One thought + one message, so the fragment has real content.
    conn.execute(
        "INSERT INTO agent_events (agent, level, event, reason, detail, "
        "created_at) VALUES ('FRIDAY', 'info', "
        "'Health check: all clear — nothing to fix', "
        "'Routine check.', 'Checked: disk, memory, queue.', "
        "'2026-12-01 02:00:00')")
    conn.execute(
        "INSERT INTO agent_messages (from_agent, to_agent, kind, message, "
        "created_at) VALUES ('FRIDAY', 'JARVIS', 'handoff', "
        "'Certs expire in 26 days — flagging for renewal', "
        "'2026-12-01 02:00:00')")
    conn.commit()
    conn.close()

    srv = start_server(app_mod.app)
    base = f"http://127.0.0.1:{srv.server_port}"
    s = requests.Session()
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("correct password logs in", r.status_code == 302,
          f"got {r.status_code}")

    # -- 5. static assets are served locally (no CDN) -----------------
    r = s.get(base + "/static/vendor/htmx.min.js")
    check("GET /static/vendor/htmx.min.js -> 200, real bundle",
          r.status_code == 200 and "1.9.12" in r.text
          and len(r.text) > 30000, f"got {r.status_code}, {len(r.text)} bytes")
    r = s.get(base + "/static/css/tailwind.css")
    check("GET /static/css/tailwind.css -> 200, non-empty",
          r.status_code == 200 and len(r.text) > 0
          and ".htmx-indicator" in r.text,
          f"got {r.status_code}, {len(r.text)} bytes")
    r = s.get(base + "/static/vendor/chart.umd.min.js")
    check("vendored Chart.js still served (untouched)",
          r.status_code == 200 and len(r.text) > 100000,
          f"got {r.status_code}")

    # -- 6. dashboard shell loads HTMX + Tailwind, poller gone --------
    r = s.get(base + "/dashboard?tab=agents")
    html = r.text
    check("Agents tab renders 200", r.status_code == 200,
          f"got {r.status_code}")
    check("dashboard shell loads vendored HTMX",
          "/static/vendor/htmx.min.js" in html)
    check("dashboard shell loads generated Tailwind CSS",
          "/static/css/tailwind.css" in html)
    check("dashboard shell loads no HTMX/Tailwind from a CDN",
          "unpkg.com" not in html and "cdn.jsdelivr.net" not in html
          and "cdn.tailwindcss.com" not in html)
    check("Agents tab has the HTMX live region #hub-live",
          'id="hub-live"' in html)
    check("#hub-live polls the fragment every 10s via HTMX",
          'hx-get="/hub-fragment"' in html
          and 'hx-trigger="every 10s"' in html
          and 'hx-swap="outerHTML"' in html)
    check("hand-rolled hub poller is gone (no refreshHub / setInterval)",
          "refreshHub" not in html and "setInterval(refreshHub" not in html)
    check("hand-rolled hub fetch is gone",
          "fetch('/api/hub'" not in html and 'fetch("/api/hub"' not in html)
    check("Agents tab still has the Ask FRIDAY box (untouched)",
          'id="ask-friday-form"' in html
          and 'id="ask-friday-input"' in html)
    check("Agents tab still shows all five agents",
          all(n in html for n in ("JARVIS", "EDITH", "FRIDAY", "DUM-E", "U")))

    # -- 7. GET /hub-fragment -----------------------------------------
    r = s.get(base + "/hub-fragment")
    frag = r.text
    check("GET /hub-fragment (session auth) -> 200",
          r.status_code == 200, f"got {r.status_code}")
    check("fragment is HTML, not JSON",
          r.headers.get("Content-Type", "").startswith("text/html"))
    check("fragment carries the HTMX polling attributes",
          'id="hub-live"' in frag and 'hx-get="/hub-fragment"' in frag
          and 'hx-trigger="every 10s"' in frag
          and 'hx-swap="outerHTML"' in frag)
    for name in ("JARVIS", "EDITH", "FRIDAY", "DUM-E", "U"):
        check(f"fragment shows agent {name}", name in frag)
    check("fragment shows agent statuses",
          ("Online" in frag or "online" in frag) and "Off" in frag)
    check("fragment carries the thought log (seeded health-check event)",
          'id="hub-thoughts"' in frag
          and "Health check: all clear" in frag
          and "Routine check." in frag)
    check("fragment carries the conversation feed (seeded message)",
          'id="hub-messages"' in frag
          and "Certs expire in 26 days" in frag)
    check("fragment carries the health gauges",
          'id="hub-gauges"' in frag and "Checks run" in frag)
    check("fragment carries the node graph",
          'id="hub-graph"' in frag
          and frag.count('class="hub-node"') == 5,
          f"got {frag.count('class=\"hub-node\"')} nodes")
    check("fragment does NOT contain the Ask FRIDAY form",
          'id="ask-friday-form"' not in frag
          and 'id="ask-friday-input"' not in frag)
    check("fragment is a fragment, not a full page",
          "<!doctype html>" not in frag.lower() and "<html" not in frag.lower())
    r = requests.get(base + "/hub-fragment", allow_redirects=False)
    check("GET /hub-fragment without a session redirects to login",
          r.status_code in (301, 302), f"got {r.status_code}")

    # -- 8. JSON /api/hub is unchanged ---------------------------------
    r = s.get(base + "/api/hub")
    check("GET /api/hub (session auth) still returns the hub bundle",
          r.status_code == 200
          and {"agents", "agent_events", "agent_messages", "agent_tasks",
               "agent_stats", "agent_positions", "agent_edges"}
          <= set(r.json().keys()), r.text[:200])
    hub = r.json()
    check("hub bundle still has 5 agents + the seeded thought/message",
          len(hub["agents"]) == 5
          and any(e["event"].startswith("Health check")
                  for e in hub["agent_events"])
          and any(m["message"].startswith("Certs expire")
                  for m in hub["agent_messages"]),
          f"agents={len(hub['agents'])}")
    check("hub bundle gauges count the seeded check run",
          hub["agent_stats"]["checks"] == 1,
          str(hub["agent_stats"]))
    r = requests.get(base + "/api/hub", allow_redirects=False)
    check("GET /api/hub without a session still redirects to login",
          r.status_code in (301, 302), f"got {r.status_code}")

    srv.shutdown()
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
