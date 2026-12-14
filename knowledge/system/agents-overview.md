---
title: Agents overview
tags: [system, agents]
---
# Agents overview

- **JARVIS** — coordinator. Plans, approves, talks to Wenura.
- **FRIDAY** — VPS agent. Server checks, dashboard, local models.
- **EDITH** — PC agent. Long-polls the dashboard jobs queue
  (outbound only, works with NordVPN on; no inbound PC port).
- **DUM-E** — local Ollama model on the VPS. Classify/summarise/
  embed filter; never decides security, money or deletions.
- **FRIDAY-AG / EDITH-AG** — Antigravity coding agents, plan mode
  by default, quota tracked per account (alerts at 50/20/5%).

Routing: scripts first, then DUM-E, then Antigravity, then JARVIS.
