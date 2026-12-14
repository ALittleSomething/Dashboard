---
title: Security baseline
tags: [system, security]
---
# Security baseline

- Tailscale-only for dashboard/agents/UIs. No public ports, no
  Funnel, no port-forwarding. Dashboard binds the Tailscale IP.
- Secrets in vault/.env only — never chat, git, jobs or logs.
  Agent tokens stored as SHA-256 hashes server-side, rotatable.
- Plan/read jobs auto-run; fix/delete/admin/install stops at
  awaiting_approval. No skip-permissions, no password/2FA handling.
- Deploy = DB backup + tests + smoke test, automatic rollback.
  Never an action that could lock Wenura or JARVIS out; keep a
  fallback access path and verify after each change.
- Scans are report-only first: scan -> findings -> fix plan ->
  approval -> fix -> rescan.
