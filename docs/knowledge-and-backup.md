# Knowledge hub v1 + backup (plan §15)

## Knowledge hub v1 — done

- Vault: `knowledge/` in this repo (Markdown in git, baked into the
  dashboard image). Folders: `people/ projects/ system/ runbooks/
  skills/ commands/ decisions/ inbox/`, seeded with generic
  system/runbook/skill notes only — no personal or finance data.
- Search: SQLite FTS5, built in-memory from the vault files and
  cached by file fingerprint. No DB migration; the index is a
  rebuildable cache, the Markdown is the source of truth.
- API (admin `X-Api-Key`, Tailscale-only host):
  - `GET /api/knowledge` — list notes (`?folder=`)
  - `GET /api/knowledge/search?q=deploy` — FTS5 keyword search
  - `GET /api/knowledge/note?path=runbooks/deploy-dashboard.md`
  - `POST /api/knowledge/propose` `{title, body, folder, proposed_by}`
- Proposal-write flow: proposals land in the data volume
  (`/data/knowledge-inbox/`, unique names, never overwrite, never
  into `people/`). JARVIS reviews; approved notes are promoted into
  the vault by git commit and deployed. Nothing auto-promotes, and
  there is no delete/overwrite endpoint.
- Later (not v1): per-agent scoped tokens/MCP, sqlite-vec
  embeddings via DUM-E, wikilink graph, Syncthing/Obsidian copy.

## Backup — dry-run ready, waiting on Wenura

`scripts/backup-restic.sh` is dry-run by default and changes
nothing. It snapshots the DB with SQLite `.backup`, then would
`restic backup` the snapshot + knowledge vault with retention
**daily 7 / weekly 4 / monthly 6** (`forget`; `--prune` separate).
`.env`/secrets are never included.

Waiting for Wenura before any real backup:
1. Destination choice (DrivePool repo via PC, offline USB, or
   encrypted cloud) → sets `RESTIC_REPOSITORY`.
2. Restic password created by Wenura, kept in password manager +
   offline copy, supplied as `RESTIC_PASSWORD_FILE` (mode 600).
   Never in chat/git. Lose it and the backup is unrecoverable.
3. Install restic where the backup runs (not installed on the VPS
   as of 13 Dec 2026).

On the VPS the live DB sits in the `dashboard_dashboard_data`
docker volume, so a host-side run needs `BACKUP_DB_PATH` pointing
at a snapshot taken in the container, e.g.
`docker exec dashboard python -c "import sqlite3; sqlite3.connect('/data/dashboard.db').backup(sqlite3.connect('/data/backup-snapshot.db'))"`,
then copy that file out over Tailscale. Weekly `restic check` and a
monthly restore drill (restore to temp + open the DB) get logged
in the hub once backups are live.
