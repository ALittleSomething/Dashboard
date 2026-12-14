#!/usr/bin/env python3
"""Services / links page (session login only, Tailscale-only host).

GET /services   one page linking every private service on this VPS
                plus the dashboard's own tabs/pages.

External service URLs are built from the Host the dashboard was
reached on, so the same page works via the Tailscale IP or a
MagicDNS name; only scheme + port differ per service. Every port
below was verified live over Tailscale before listing (14 Dec
2026). Open-WebUI / Ollama are loopback-only on the VPS, so they
are deliberately NOT listed — linking them would not work and
exposing them is a separate decision.

Removal: delete this file, templates/services.html,
static/services-ui.css, the import line in routes/__init__.py and
the nav link in templates/dashboard.html.
"""
from flask import render_template, request

from ..auth import login_required
from ..flask_app import app

# (name, description, icon, scheme, port) — verified live 14 Dec 2026:
# Jellyfin 302, FileBrowser 200, Syncthing 200, Cockpit 200,
# Portainer 200, CloudPanel 302 (all via the Tailscale address).
_EXTERNAL = [
    ("Media & files", [
        ("Jellyfin", "Movies, TV, music and photos", "image",
         "http", 8097),
        ("FileBrowser", "Browse, upload and download shared files",
         "box", "http", 8081),
        ("Syncthing", "Folder sync between PC, phone and VPS",
         "swap", "http", 8384),
    ]),
    ("System & admin", [
        ("Cockpit", "VPS terminal, services and logs", "server",
         "https", 9090),
        ("Portainer", "Docker containers and stacks", "box",
         "https", 9443),
        ("CloudPanel", "Sites and certificates", "gear",
         "https", 8443),
    ]),
]

# Dashboard's own pages/tabs (relative links, same origin).
_INTERNAL = ("Dashboard", [
    ("Overview", "Today at a glance", "grid", "/dashboard?tab=overview"),
    ("Calories", "Food log", "flame", "/dashboard?tab=calories"),
    ("Finance", "Spending and budgets", "wallet",
     "/dashboard?tab=finance"),
    ("Groceries", "Stock and expiry", "basket",
     "/dashboard?tab=groceries"),
    ("Monthly", "Month view", "calendar", "/dashboard?tab=monthly"),
    ("Work", "Shifts, tickets and payslips", "clock",
     "/dashboard?tab=work"),
    ("Tickets", "Split-ticket finder", "receipt",
     "/dashboard?tab=tickets"),
    ("Agents", "Agent roster and queue", "bot",
     "/dashboard?tab=agents"),
    ("System map", "Agent city — live jobs and quota", "nodes",
     "/agents"),
    ("Knowledge", "Vault, search and proposal inbox", "nodes",
     "/knowledge"),
    ("Uploads", "Photo upload queue", "upload",
     "/dashboard?tab=uploads"),
    ("Library", "Database tables", "box", "/library"),
])


def _host():
    """Hostname the dashboard was reached on, without its port.

    Keeps IPv6 literals bracketed. Falls back to localhost so a
    malformed Host header can never produce a broken/foreign URL
    beyond the same machine the user already reached.
    """
    host = (request.host or "").strip()
    if host.startswith("["):
        end = host.find("]")
        return host[:end + 1] if end != -1 else "localhost"
    name = host.split(":", 1)[0]
    # Only plain hostnames / IPs; anything exotic -> localhost.
    if name and all(c.isalnum() or c in ".-_" for c in name):
        return name
    return "localhost"


def service_groups():
    host = _host()
    groups = []
    for title, items in _EXTERNAL:
        groups.append({"title": title, "items": [
            {"name": name, "desc": desc, "icon": icon,
             "url": f"{scheme}://{host}:{port}/",
             "meta": f"{scheme} · port {port}", "external": True}
            for name, desc, icon, scheme, port in items]})
    title, items = _INTERNAL
    groups.append({"title": title, "items": [
        {"name": name, "desc": desc, "icon": icon, "url": url,
         "meta": "this dashboard", "external": False}
        for name, desc, icon, url in items]})
    return groups


@app.route("/services")
@login_required
def services_page():
    return render_template("services.html", groups=service_groups())
