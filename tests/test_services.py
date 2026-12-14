#!/usr/bin/env python3
"""Services / links page tests.

Run: ~/workspace/.dash-venv/bin/python tests/test_services.py
"""
import os
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
TMP = tempfile.mkdtemp(prefix="services-test-")
os.makedirs(os.path.join(TMP, "data"))
os.environ["DASHBOARD_DB"] = os.path.join(TMP, "data", "dashboard.db")
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name
          + (f" — {extra}" if extra and not cond else ""))


def main():
    app_mod.init_db()
    client = app_mod.app.test_client()

    check("services logged out -> login redirect",
          client.get("/services").status_code == 302)

    base = "http://100.86.98.93:8080"
    client.post("/login", data={"password": "test-pass"}, base_url=base)
    page = client.get("/services", base_url=base)
    body = page.data.decode()
    check("services loads logged in",
          page.status_code == 200 and "Services" in body)

    # External services: same host as dashboard, verified ports.
    for name, url in [
            ("Jellyfin", "http://100.86.98.93:8097/"),
            ("FileBrowser", "http://100.86.98.93:8081/"),
            ("Syncthing", "http://100.86.98.93:8384/"),
            ("Cockpit", "https://100.86.98.93:9090/"),
            ("Portainer", "https://100.86.98.93:9443/"),
            ("CloudPanel", "https://100.86.98.93:8443/")]:
        check(f"{name} listed with verified URL",
              name in body and url in body)

    # Loopback-only services must not be linked.
    check("Open-WebUI not listed", "Open-WebUI" not in body
          and ":3000" not in body)
    check("Ollama not listed", "11434" not in body)
    check("retired native Jellyfin 8096 not listed",
          ":8096" not in body)

    # Dashboard pages/tabs.
    for label, url in [
            ("Overview", "/dashboard?tab=overview"),
            ("Calories", "/dashboard?tab=calories"),
            ("Finance", "/dashboard?tab=finance"),
            ("Groceries", "/dashboard?tab=groceries"),
            ("Work", "/dashboard?tab=work"),
            ("Tickets", "/dashboard?tab=tickets"),
            ("System map", "/agents"),
            ("Knowledge", "/knowledge"),
            ("Library", "/library")]:
        check(f"dashboard link {label}", url in body)

    check("external links open safely in new tab",
          'target="_blank" rel="noopener noreferrer"' in body)
    check("groups present", all(
        g in body for g in ("Media &amp; files", "System &amp; admin",
                            "Dashboard")))

    # MagicDNS host carries through; dashboard port is dropped.
    magic = "http://arc-server.tail1234.ts.net:8080"
    client.post("/login", data={"password": "test-pass"},
                base_url=magic)
    page2 = client.get("/services", base_url=magic)
    check("MagicDNS host reused for service URLs",
          "http://arc-server.tail1234.ts.net:8097/"
          in page2.data.decode())

    # Nav link on the main dashboard.
    dash = client.get("/dashboard", base_url=base).data.decode()
    check("dashboard nav links to /services",
          'href="/services"' in dash)

    print(f"\n{sum(CHECKS)}/{len(CHECKS)} checks passed")
    return 0 if all(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
