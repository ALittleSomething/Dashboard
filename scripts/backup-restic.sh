#!/usr/bin/env bash
# Restic backup for dashboard DB + knowledge vault (plan 15.5).
#
# DRY-RUN BY DEFAULT: prints exactly what would happen and changes
# nothing. Real run needs ALL of:
#   --execute
#   restic installed
#   RESTIC_REPOSITORY set (repo location, e.g. a DrivePool path
#     mounted/synced on the PC, or an S3/B2 bucket Wenura chose)
#   RESTIC_PASSWORD_FILE set to an existing file (mode 600) whose
#     contents are the repo password — created by Wenura, stored in
#     his password manager + offline copy. This script never
#     creates, prints or logs a password. Lose it = data gone.
#
# Retention: keep-daily 7, keep-weekly 4, keep-monthly 6.
# Prune is separate (--prune) so a backup run never deletes data
# as a side effect. Secrets (.env) are NEVER backed up here.
#
# The DB is snapshotted with SQLite's .backup API first (consistent
# even with WAL writes in flight), then the snapshot + knowledge
# vault are backed up. On the VPS the live DB is in the dashboard
# docker volume: point BACKUP_DB_PATH at a host copy, or run the
# snapshot inside the container (see docs/knowledge-and-backup.md).
#
#   scripts/backup-restic.sh [--execute] [--prune]
# Env: BACKUP_DB_PATH, KNOWLEDGE_DIR, BACKUP_EXTRA_PATHS (colon-sep),
#      BACKUP_STAGING_DIR, RESTIC_REPOSITORY, RESTIC_PASSWORD_FILE
set -euo pipefail

EXECUTE=0; PRUNE=0
for arg in "$@"; do
    case "$arg" in
        --execute) EXECUTE=1 ;;
        --prune) PRUNE=1 ;;
        *) echo "unknown arg: $arg" >&2; exit 2 ;;
    esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_PATH="${BACKUP_DB_PATH:-$REPO_ROOT/data/dashboard.db}"
KNOWLEDGE_DIR="${KNOWLEDGE_DIR:-$REPO_ROOT/knowledge}"
STAGING="${BACKUP_STAGING_DIR:-/tmp/dashboard-backup-staging}"
SNAPSHOT="$STAGING/dashboard.db.snapshot"
KEEP="--keep-daily 7 --keep-weekly 4 --keep-monthly 6"

say() { echo "[backup] $*"; }
[ "$EXECUTE" = "1" ] || say "DRY-RUN (no changes; pass --execute to run)"

# --- Checks (read-only) -------------------------------------------
if command -v restic >/dev/null 2>&1; then
    say "restic: $(restic version 2>/dev/null | head -1)"
else
    say "restic: NOT INSTALLED (waiting: install on VPS/PC)"
fi
if [ -n "${RESTIC_REPOSITORY:-}" ]; then
    say "repository: set (value not printed)"
else
    say "repository: RESTIC_REPOSITORY not set (waiting: Wenura picks destination)"
fi
if [ -n "${RESTIC_PASSWORD_FILE:-}" ] && [ -f "${RESTIC_PASSWORD_FILE:-}" ]; then
    say "password file: present (contents never read by this script's output)"
else
    say "password file: not set/found (waiting: Wenura creates it; never in git/chat)"
fi
[ -f "$DB_PATH" ] && say "db: $DB_PATH ($(du -h "$DB_PATH" | cut -f1))" \
    || say "db: $DB_PATH not found on this host (on VPS it is in the docker volume)"
[ -d "$KNOWLEDGE_DIR" ] && say "knowledge: $KNOWLEDGE_DIR ($(find "$KNOWLEDGE_DIR" -name '*.md' | wc -l) notes)" \
    || say "knowledge: $KNOWLEDGE_DIR not found"
say "plan: sqlite .backup -> $SNAPSHOT"
say "plan: restic backup $SNAPSHOT $KNOWLEDGE_DIR ${BACKUP_EXTRA_PATHS:-}"
say "plan: restic forget $KEEP$([ "$PRUNE" = "1" ] && echo ' --prune' || echo ' (no prune)')"
say "plan: restic check (weekly subset) + monthly restore drill are separate scheduled steps"

[ "$EXECUTE" = "1" ] || exit 0

# --- Execute (only with every precondition met) --------------------
command -v restic >/dev/null || { echo "restic not installed" >&2; exit 1; }
[ -n "${RESTIC_REPOSITORY:-}" ] || { echo "RESTIC_REPOSITORY unset" >&2; exit 1; }
[ -n "${RESTIC_PASSWORD_FILE:-}" ] && [ -f "$RESTIC_PASSWORD_FILE" ] \
    || { echo "RESTIC_PASSWORD_FILE unset/missing" >&2; exit 1; }
[ -f "$DB_PATH" ] || { echo "DB not found: $DB_PATH" >&2; exit 1; }
[ -d "$KNOWLEDGE_DIR" ] || { echo "knowledge dir not found" >&2; exit 1; }

mkdir -p "$STAGING"; chmod 700 "$STAGING"
python3 -c "import sqlite3,sys; sqlite3.connect(sys.argv[1]).backup(sqlite3.connect(sys.argv[2]))" \
    "$DB_PATH" "$SNAPSHOT"
chmod 600 "$SNAPSHOT"
# shellcheck disable=SC2086
restic backup --tag dashboard "$SNAPSHOT" "$KNOWLEDGE_DIR" \
    ${BACKUP_EXTRA_PATHS:+$(echo "$BACKUP_EXTRA_PATHS" | tr ':' ' ')}
if [ "$PRUNE" = "1" ]; then
    # shellcheck disable=SC2086
    restic forget $KEEP --prune
else
    # shellcheck disable=SC2086
    restic forget $KEEP
fi
say "done. Verify: restic snapshots; restore drill monthly (docs/knowledge-and-backup.md)"
