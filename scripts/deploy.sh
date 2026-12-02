#!/usr/bin/env bash
# Deploy the dashboard on the VPS — backup -> pull -> build -> migrate
# (one-off container, before the app restarts) -> restart -> smoke-test,
# with automatic rollback on ANY failure.
#
# WHY migrate before restart (migration 011 / audit B20): the new code
# reads category_id, and the migration drops the old text `category`
# column. If the app restarted first, new code would read a column
# that does not exist yet (budget math reads 0 spent, the rollover
# then over-moves money) — and the still-running old code would read
# a column the migration just dropped. So: build the new image, stop
# the old container, migrate in a one-off container from the NEW
# image, and only then start the app. The migration code is baked
# into the image, so the new image must exist before migrations run.
# Downtime is the migration itself (seconds on this size of DB).
#
# RUNS ON THE VPS ONLY, from ~/stacks/dashboard/ (the git checkout
# there). Do NOT run this from a laptop / this VM: it talks to the
# live container and the live database.
#
#   cd ~/stacks/dashboard && ./scripts/deploy.sh [label]
#
# The optional label (default: deploy) is part of the backup name.
# Nothing destructive happens before the backup step succeeds: the
# script exits immediately if the backup cannot be made, and every
# later step rolls back to the backup + the previous git commit.
#
# Requirements on the host: git, docker compose, curl, and a .env
# with DASHBOARD_API_KEY (used only for the /api/summary smoke check).
# The container needs no sqlite3 CLI: the backup uses Python's
# sqlite3 .backup API inside the container, so the copy is a
# consistent snapshot even while the app is running (a plain file
# copy of dashboard.db could miss writes still in the -wal file).
set -euo pipefail

LABEL="${1:-deploy}"
# The repo root is the parent of this script's directory.
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

COMPOSE="docker compose"
CONTAINER="dashboard"
DB_CONTAINER_PATH="/data/dashboard.db"
BACKUP="/data/dashboard.db.bak-$(date +%Y%m%d-%H%M%S)-${LABEL}"
HOST="100.86.98.93"
PORT="${PORT:-8080}"
BASE_URL="http://${HOST}:${PORT}"

PREV_COMMIT=""
BACKUP_OK=0

step() { echo "== $* =="; }

smoke_test() {
    # Login page must answer 200, the API summary must answer 200
    # with the key, and the DB must report the migrated version.
    local login_code api_code version
    login_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 \
        "${BASE_URL}/login")"
    [ "$login_code" = "200" ] \
        || { echo "smoke: /login returned ${login_code}, want 200"; return 1; }
    api_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 \
        -H "X-Api-Key: ${DASHBOARD_API_KEY}" "${BASE_URL}/api/summary")"
    [ "$api_code" = "200" ] \
        || { echo "smoke: /api/summary returned ${api_code}, want 200"; return 1; }
    version="$(${COMPOSE} exec -T "${CONTAINER}" python -c \
        "import sqlite3; print(sqlite3.connect('${DB_CONTAINER_PATH}').execute('PRAGMA user_version').fetchone()[0])")"
    echo "smoke: user_version=${version}"
    [ -n "$version" ] && [ "$version" -gt 0 ] \
        || { echo "smoke: bad user_version '${version}'"; return 1; }
}

rollback() {
    trap - EXIT
    echo "!! deploy failed — rolling back to ${PREV_COMMIT} + ${BACKUP}"
    if [ -n "$PREV_COMMIT" ]; then
        git checkout "$PREV_COMMIT" --quiet \
            || echo "!! rollback: git checkout ${PREV_COMMIT} failed"
    fi
    ${COMPOSE} up -d --build || echo "!! rollback: rebuild failed"
    if [ "$BACKUP_OK" = "1" ]; then
        # Restore with the .backup API (backup -> live DB), not a raw
        # file copy: it takes the write lock, so no app write can
        # land half-restored, and it works while the app is running.
        ${COMPOSE} exec -T "${CONTAINER}" python -c \
            "import sqlite3; sqlite3.connect('${BACKUP}').backup(sqlite3.connect('${DB_CONTAINER_PATH}'))" \
            || echo "!! rollback: DB restore failed — restore ${BACKUP} by hand"
    fi
    # Wait for the app to answer before judging the rollback: the
    # container needs ~30s to start, and a bare smoke test here
    # reports a false failure (this bit the 1 Dec redesign deploy —
    # the rollback had actually restored service, but the immediate
    # probe hit a still-starting app and claimed otherwise).
    step "rollback: wait for app to answer"
    code=""
    for _ in $(seq 1 30); do
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "${BASE_URL}/login" || true)"
        [ "$code" = "200" ] && break
        sleep 3
    done
    [ "$code" = "200" ] \
        || echo "!! rollback: app did not answer /login within 90s"
    if smoke_test; then
        echo "rollback: smoke test passed on the previous version"
    else
        echo "!! rollback: smoke test STILL failing — manual recovery needed"
        echo "   backup is at ${BACKUP} (inside the dashboard data volume)"
    fi
}

# Roll back on any failure after this point. The trap is armed only
# once the backup exists (BACKUP_OK=1) or a commit is recorded, so a
# failure during the backup itself just exits — nothing has changed.
trap 'rc=$?; trap - EXIT; if [ $rc -ne 0 ] && { [ "$BACKUP_OK" = "1" ] || [ -n "$PREV_COMMIT" ]; }; then rollback; fi; exit $rc' EXIT

# --- 0. Preconditions (read-only, before anything changes) ---------
step "preconditions"
command -v git >/dev/null || { echo "git not found"; exit 1; }
command -v curl >/dev/null || { echo "curl not found"; exit 1; }
[ -f .env ] || { echo ".env not found in ${REPO_ROOT}"; exit 1; }
# shellcheck disable=SC1091
set -a; . ./.env; set +a
[ -n "${DASHBOARD_API_KEY:-}" ] \
    || { echo "DASHBOARD_API_KEY is not set in .env"; exit 1; }
git rev-parse --is-inside-work-tree >/dev/null \
    || { echo "not a git checkout: ${REPO_ROOT}"; exit 1; }
# The pre-deploy commit: the working version a rollback returns to.
# Normally the HEAD this run started at; a re-exec (see step 2) passes
# the ORIGINAL pre-deploy commit through DEPLOY_PREV_COMMIT, because
# after the pull HEAD is already the new commit and re-reading it
# would make a rollback "restore" the new (broken) code.
PREV_COMMIT="${DEPLOY_PREV_COMMIT:-$(git rev-parse HEAD)}"
echo "current commit: $(git rev-parse HEAD) (rollback target: ${PREV_COMMIT})"

# --- 1. Backup (must succeed before anything destructive) ----------
step "backup live DB -> ${BACKUP}"
${COMPOSE} exec -T "${CONTAINER}" python -c \
    "import sqlite3; sqlite3.connect('${DB_CONTAINER_PATH}').backup(sqlite3.connect('${BACKUP}'))"
BACKUP_OK=1
echo "backup done: ${BACKUP}"

# --- 2. Pull --------------------------------------------------------
step "git pull"
# Always deploy from main: a rollback leaves HEAD detached at the
# pre-deploy commit (its `git checkout $PREV_COMMIT`), and a
# `git pull` on a detached HEAD fetches without moving the checkout —
# the build would then silently deploy stale code. Checking out main
# first keeps the pull honest; the HEAD guard below is the backstop.
git checkout main
git pull --ff-only
# Guard against a detached HEAD: `git pull` on a detached checkout
# fetches but leaves the working tree on the old commit, so the build
# would silently deploy stale code (this bit the roadmap deploy
# twice — the VPS was detached at 63aac53 while origin/main was at
# 648af9d7). Fail loudly instead of deploying the wrong commit.
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] \
    || { echo "!! HEAD ($(git rev-parse --short HEAD)) != origin/main ($(git rev-parse --short origin/main)) — checkout main and re-run"; exit 1; }

# --- 2b. Re-exec if the pull replaced this script -------------------
# bash reads this file as it executes, from the inode it opened at
# startup. `git pull` replaces the file (new inode), so the running
# process keeps executing the OLD script for the rest of the run —
# and the old script restarts new code before migrating, which
# crash-loops the app on the unmigrated DB (this bit the 2 Dec
# redesign deploy: the new build -> migrate -> start script never
# ran, and the liveness watch found the app down). If the pull
# changed this file, hand over to the new version. The re-exec'd
# instance re-runs preconditions (taking a second backup — harmless)
# and the pull (a no-op), then continues with the new steps;
# DEPLOY_REEXEC stops it re-execing again.
if [ -z "${DEPLOY_REEXEC:-}" ] && ! git diff --quiet "$PREV_COMMIT" HEAD -- scripts/deploy.sh; then
    echo "deploy.sh changed in the pull — re-execing the new version"
    DEPLOY_REEXEC=1 DEPLOY_PREV_COMMIT="$PREV_COMMIT" exec bash scripts/deploy.sh "$@"
fi

# --- 3. Rebuild the image BEFORE migrating (no restart yet) --------
# The migration code is baked into the image, so the new image must
# exist before migrations run against the live DB. `build` only —
# `up -d` would restart the app on new code before the DB has the
# columns that code reads (B20).
step "rebuild image (docker compose build — no restart yet)"
${COMPOSE} build

# --- 4. Migrate (one-off container from the new image) --------------
# Stop the old container first: while it runs, old code would read
# columns the migration is about to drop. Then run the migration in
# a throwaway container from the new image (`run --rm` mounts the
# same data volume and env, publishes no ports). The app container
# itself is not restarted until the DB is migrated.
step "stop old app container"
${COMPOSE} stop "${CONTAINER}"
step "migrate"
${COMPOSE} run --rm "${CONTAINER}" python migrations/migrate.py

# Verify the migration actually landed before starting the app on
# it: new code against an unmigrated DB crash-loops in init_db
# (2 Dec incident — the liveness watch found it down). The migrate
# step exiting 0 is not proof enough; check the version the one-off
# container just wrote, and fail loudly (→ rollback) if it is not
# the target.
step "verify migration landed"
NEW_VERSION="$(${COMPOSE} run --rm "${CONTAINER}" python -c \
    "import sqlite3; print(sqlite3.connect('${DB_CONTAINER_PATH}').execute('PRAGMA user_version').fetchone()[0])")"
TARGET_VERSION="$(grep -E '^TARGET_VERSION *= *[0-9]+' migrations/migrate.py | sed 's/[^0-9]//g')"
[ -n "$TARGET_VERSION" ] && [ "$NEW_VERSION" = "$TARGET_VERSION" ] \
    || { echo "!! migration did not land: user_version ${NEW_VERSION}, want ${TARGET_VERSION}"; exit 1; }
echo "user_version=${NEW_VERSION} (want ${TARGET_VERSION})"

# --- 5. Restart the app on the migrated DB --------------------------
step "restart app (docker compose up -d)"
${COMPOSE} up -d

# Wait for the app to answer before smoke-testing:
# `up -d` returns as soon as the container starts, not when the app
# is listening — the smoke test used to race startup and trigger a
# spurious rollback. Retry /login for up to ~90s.
step "wait for app to answer"
code=""
for _ in $(seq 1 30); do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "${BASE_URL}/login" || true)"
    [ "$code" = "200" ] && break
    sleep 3
done
[ "$code" = "200" ] \
    || { echo "!! app did not answer /login within 90s"; exit 1; }

# --- 6. Smoke-test --------------------------------------------------
step "smoke test"
smoke_test

trap - EXIT
step "deploy OK: $(git rev-parse --short HEAD), backup ${BACKUP}"
