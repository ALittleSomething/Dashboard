---
title: VPS health check (read-only)
tags: [runbook, vps, audit]
---
# VPS health check (read-only)

Over Tailscale SSH, report only — no changes:
containers + status, Docker images/df, disk/RAM, listening ports
with bind addresses (flag any 0.0.0.0 beyond the documented web/
SSH/CloudPanel set), Ollama models + sizes, apt upgradable count
(from cached lists; do not run apt update in an audit), reboot-
required flag, firewall status. Never print .env or tokens.
