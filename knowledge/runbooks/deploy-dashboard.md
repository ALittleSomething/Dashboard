---
title: Deploy the dashboard
tags: [runbook, deploy, dashboard]
---
# Deploy the dashboard

On the VPS: `cd ~/stacks/dashboard && ./scripts/deploy.sh <label>`

The script backs up the live DB first, pulls main, rebuilds,
migrates in a one-off container, restarts, smoke-tests /login and
/api/summary, and rolls back to the previous commit + DB backup on
any failure. Before deploying: tests green locally, commit pushed,
HEAD == origin/main. After: verify /login 200 over Tailscale and
note the commit + backup name in the job/report.
