---
title: Skill - jobs queue
tags: [skill, jobs]
---
# Skill: jobs queue

Purpose: hand work to EDITH/FRIDAY safely. Inputs: agent, type,
payload, mode. Steps: create job via API (plan mode auto-runs;
fix/destructive needs approval), agent long-polls and claims once,
result + quota readings posted back, audit event per transition.
Timeouts: antigravity defaults 3600s, powershell/uia 900s, others
300s; explicit timeout_seconds wins (max 7200s). Screenshots are
private files, auto-deleted after 3 days, expiry shown in Agents UI.
Risk: read for plan/health/screenshot; fix tier for edits.
