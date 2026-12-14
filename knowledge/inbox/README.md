---
title: Inbox - proposal flow
tags: [inbox, process]
---
# Inbox: proposal-write flow

1. Agent drafts a note/skill/command update.
2. `POST /api/knowledge/propose` writes it to the inbox volume
   (unique filename, never overwrites, target folder recorded).
3. JARVIS reviews: accuracy, no secrets/personal data, right folder.
4. Approved -> committed into the vault by git (audit trail),
   deployed with the dashboard. Rejected -> left in inbox with a
   note, or removed by Wenura. Nothing auto-promotes.
