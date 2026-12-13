# Agents UI (`/agents`)

Feature-flagged, modular system-map page inspired by modern agent
monitoring dashboards (original layout/code, no copied assets).
Relay agent-city is the main guide: near-black indigo/violet,
glass KPI/agent column, node-map hero with legend + Live pill,
lime reserved for approvals, green healthy / red failed,
status icon + text, large light numerals, pill filters,
approval-card overlay. Secondary control-room/Aurora ideas:
right metrics + quota telemetry + activity heatmap, bottom
live log (sanitised audit events) + 24h sparklines, workflow
job cards. Metrics: success rate, throughput/h, latency
p50/p95 (claim to complete), quota; heatmap is jobs created
by weekday/hour UTC over 28 days. All aggregates only.

- Flag: `DASHBOARD_AGENTS_UI=0` disables page, data and approve
  routes (404). Default on.
- Data: session-authenticated `GET /agents/data`, sanitised job
  metadata only (no payload/result/error content), ETag/304,
  client polls every 5 s and pauses while the tab is hidden.
- Approve: session + CSRF POST, reuses the jobs approval gate.
- Last activity is the latest claim/report audit event per agent;
  empty long-polls leave no row, so it is not labelled a poll.

## Removal

Delete `dashboard/services/agents_ui.py`,
`dashboard/routes/agents_ui.py`, `templates/agents_ui.html`,
`dashboard/static/agents-ui.css`, `dashboard/static/agents-ui.js`,
`tests/test_agents_ui.py`, this file, the `agents_ui` import in
`dashboard/routes/__init__.py`, the flag in `dashboard/config.py`,
and the System map link in `templates/tabs/_agents.html`.
No schema or jobs API change is involved.
