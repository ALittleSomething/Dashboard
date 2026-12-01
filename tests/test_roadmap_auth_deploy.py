#!/usr/bin/env python3
"""Roadmap items 8 + 10 tests (system analysis §5): deploy script +
DB/server hardening + first-tier auth hardening.

Run: /tmp/dash-venv/bin/python tests/test_roadmap_auth_deploy.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- busy_timeout=30000 on new connections (dashboard/db.py)
- Waitress threads=8 at the serve() call site (app.py)
- session cookie flags on the app config (flask_app.py)
- app fails loudly without DASHBOARD_SECRET_KEY (subprocess, env unset)
- login rate-limit: 5 failures per IP per 15 min, 6th -> 429, and the
  window expires so a correct login works again afterwards
- CSRF: browser-like POSTs (Origin header present, as a real browser
  always sends) without a token -> 403, with a wrong token -> 403,
  with the token from a rendered form -> accepted; GET forms carry
  the hidden token field. Non-browser POSTs (no Origin/Referer) are
  allowed token-less by design — see dashboard/auth.py.
- scripts/deploy.sh: bash -n clean, executable, backup before pull
  before build before migrate before smoke-test, rollback present.
"""
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

TMP = tempfile.mkdtemp(prefix="roadmap-auth-deploy-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)
from dashboard import auth as auth_mod  # noqa: E402
from dashboard.db import connect_db  # noqa: E402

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


def token_from(html):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return m.group(1) if m else None


def main():
    # -- 0. deploy.sh (static checks, no live system touched) --------
    deploy = os.path.join(REPO, "scripts", "deploy.sh")
    check("scripts/deploy.sh exists and is executable",
          os.path.isfile(deploy) and os.access(deploy, os.X_OK))
    r = subprocess.run(["bash", "-n", deploy],
                       capture_output=True, text=True)
    check("scripts/deploy.sh passes bash -n", r.returncode == 0, r.stderr)
    src = open(deploy, encoding="utf-8").read()
    check("deploy.sh uses set -euo pipefail",
          "set -euo pipefail" in src)
    check("deploy.sh backs up with the sqlite .backup API",
          ".backup" in src)
    check("deploy.sh documents it runs on the VPS in ~/stacks/dashboard",
          "~/stacks/dashboard" in src)
    order = ['step "backup', 'step "git pull', 'step "rebuild',
             'step "migrate"', 'step "smoke test"']
    idx = [src.find(s) for s in order]
    check("deploy.sh order: backup -> pull -> build -> migrate -> smoke",
          all(i >= 0 for i in idx) and idx == sorted(idx),
          str(idx))
    check("deploy.sh rolls back (restore backup + previous commit)",
          "rollback" in src and "PREV_COMMIT" in src
          and "git checkout" in src)
    check("deploy.sh smoke-tests /login + /api/summary + user_version",
          "/login" in src and "/api/summary" in src
          and "user_version" in src)
    check("deploy.sh fails loudly on a detached HEAD (HEAD != origin/main)",
          "git rev-parse origin/main" in src
          and "checkout main and re-run" in src)
    check("deploy.sh checks out main before pulling (rollback detaches HEAD)",
          "git checkout main" in src
          and src.find("git checkout main") < src.find("git pull --ff-only"))
    check("deploy.sh waits for the app to answer after the restart,"
          " before the smoke test (migration 011 / B20: the app is"
          " stopped while the migration runs, so there is nothing to"
          " wait for until after the restart)",
          'step "wait for app to answer"' in src
          and src.find('step "migrate"')
          < src.find('step "wait for app to answer"')
          < src.find('step "smoke test"')
          and "did not answer /login within 90s" in src)
    check("deploy.sh migrates in a one-off container from the new"
          " image, before the app restarts (B20: new code must never"
          " read a column the migration has not created yet)",
          "run --rm" in src
          and "python migrations/migrate.py" in src
          and src.find('step "migrate"') < src.find('step "restart app')
          and "up -d" not in src[src.find('step "rebuild'):
                                  src.find('step "migrate"')])
    mig_src = open(os.path.join(REPO, "migrations", "migrate.py"),
                   encoding="utf-8").read()
    check("migrate.py sets busy_timeout=30000 (same as connect_db)",
          "PRAGMA busy_timeout=30000" in mig_src)

    # -- 1. busy_timeout ----------------------------------------------
    conn = connect_db(os.path.join(TMP, "probe.db"))
    busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.close()
    check("connect_db sets busy_timeout=30000", busy == 30000, str(busy))

    # -- 2. Waitress threads ------------------------------------------
    app_src = open(os.path.join(REPO, "app.py"), encoding="utf-8").read()
    check("serve() passes explicit threads=8",
          "threads=8" in app_src)
    check("serve() host/port binding unchanged",
          'host="0.0.0.0"' in app_src and "port=config.PORT" in app_src)

    # -- 3. cookie flags + secret key ---------------------------------
    app = app_mod.app
    check("SESSION_COOKIE_HTTPONLY is True",
          app.config.get("SESSION_COOKIE_HTTPONLY") is True)
    check("SESSION_COOKIE_SAMESITE is Lax",
          app.config.get("SESSION_COOKIE_SAMESITE") == "Lax")
    check("SESSION_COOKIE_SECURE is False (plain HTTP over Tailscale)",
          app.config.get("SESSION_COOKIE_SECURE") is False)
    env = dict(os.environ)
    env.pop("DASHBOARD_SECRET_KEY", None)
    env["DASHBOARD_DB"] = os.path.join(TMP, "nosecret.db")
    r = subprocess.run(
        [sys.executable, "-c", "import dashboard.flask_app"],
        capture_output=True, text=True, cwd=REPO, env=env)
    check("app fails loudly without DASHBOARD_SECRET_KEY",
          r.returncode != 0 and "DASHBOARD_SECRET_KEY" in r.stderr,
          f"rc={r.returncode} stderr={r.stderr[-200:]}")

    # -- 4. live server: CSRF + login rate-limit ----------------------
    app_mod.init_db()
    srv = start_server(app)
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        s = requests.Session()
        # -- CSRF: forms carry the token ------------------------------
        r = s.get(base + "/login")
        login_token = token_from(r.text)
        check("login form carries a CSRF hidden field",
              r.status_code == 200 and login_token
              and len(login_token) >= 32, str(r.status_code))
        # browser-like POST (Origin present) without a token -> 403
        r = s.post(base + "/login",
                   data={"password": "test-pass"},
                   headers={"Origin": base}, allow_redirects=False)
        check("browser POST /login without CSRF token -> 403",
              r.status_code == 403, str(r.status_code))
        # browser-like POST with a wrong token -> 403
        r = s.post(base + "/login",
                   data={"password": "test-pass", "csrf_token": "nope"},
                   headers={"Origin": base}, allow_redirects=False)
        check("browser POST /login with wrong CSRF token -> 403",
              r.status_code == 403, str(r.status_code))
        # browser-like POST with the real token + wrong password -> 200
        r = s.post(base + "/login",
                   data={"password": "wrong", "csrf_token": login_token},
                   headers={"Origin": base})
        check("browser POST /login with valid token reaches the login",
              r.status_code == 200 and "Wrong password" in r.text,
              str(r.status_code))
        # dashboard forms carry the token too
        r = s.post(base + "/login",
                   data={"password": "test-pass",
                         "csrf_token": login_token},
                   headers={"Origin": base}, allow_redirects=False)
        check("browser POST /login with valid token logs in",
              r.status_code == 302, str(r.status_code))
        r = s.get(base + "/dashboard?tab=finance")
        dash_token = token_from(r.text)
        check("dashboard forms carry a CSRF hidden field",
              r.status_code == 200 and dash_token
              and dash_token == login_token, str(r.status_code))
        check("Ask FRIDAY form carries a CSRF hidden field",
              'id="ask-friday-form"' in r.text
              and 'name="csrf_token"' in r.text)
        # browser POST /settings without token -> 403, with token -> 302
        r = s.post(base + "/settings",
                   data={"monthly_budget": "100", "tab": "overview"},
                   headers={"Origin": base}, allow_redirects=False)
        check("browser POST /settings without CSRF token -> 403",
              r.status_code == 403, str(r.status_code))
        r = s.post(base + "/settings",
                   data={"monthly_budget": "100", "tab": "overview",
                         "csrf_token": dash_token},
                   headers={"Origin": base}, allow_redirects=False)
        check("browser POST /settings with valid token accepted",
              r.status_code == 302, str(r.status_code))
        # non-browser POST (no Origin/Referer) stays allowed — the
        # carve-out the older suites rely on (see auth.py).
        r = s.post(base + "/settings",
                   data={"monthly_budget": "101", "tab": "overview"},
                   allow_redirects=False)
        check("non-browser POST /settings without token still allowed",
              r.status_code == 302, str(r.status_code))

        # -- login rate-limit -----------------------------------------
        auth_mod.reset_login_attempts()
        auth_mod.LOGIN_WINDOW_SECONDS = 2
        try:
            t = requests.Session()
            for i in range(5):
                r = t.post(base + "/login",
                           data={"password": "wrong"},
                           allow_redirects=False)
                check(f"failed login {i + 1} of 5 is a normal rejection",
                      r.status_code == 200
                      and "Wrong password" in r.text,
                      str(r.status_code))
            r = t.post(base + "/login", data={"password": "wrong"},
                       allow_redirects=False)
            check("6th failed login in-window -> 429",
                  r.status_code == 429, str(r.status_code))
            r = t.post(base + "/login", data={"password": "test-pass"},
                       allow_redirects=False)
            check("correct password is also 429 while rate-limited",
                  r.status_code == 429, str(r.status_code))
            time.sleep(2.2)
            r = t.post(base + "/login", data={"password": "test-pass"},
                       allow_redirects=False)
            check("login succeeds after the window expires",
                  r.status_code == 302, str(r.status_code))
        finally:
            auth_mod.LOGIN_WINDOW_SECONDS = 15 * 60
            auth_mod.reset_login_attempts()
    finally:
        srv.shutdown()

    failed = [n for n, ok in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for n in failed:
            print(" -", n)
        sys.exit(1)
    print("ALL ROADMAP AUTH/DEPLOY TESTS PASSED")


if __name__ == "__main__":
    main()
