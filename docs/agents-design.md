# Agents — design

The dashboard is the home base for Wenura's crew of personified agents.
Five agents, one shared brainboard: this app's SQLite database + API.
Nothing here is a mock — a status, a "thinking" line or an event only
exists because a real agent wrote it. Agents that aren't built yet say so.

## The roster

| Agent | Role | Host | Status |
|---|---|---|---|
| JARVIS | Orchestrator — the one Wenura talks to in Muse chat. Makes decisions, logs food/finance, talks to the other agents through the API. | Muse | `online` (seeded; JARVIS updates its own row when doing dashboard work) |
| EDITH | Phone agent — notifications, calls, location on the S25 Ultra. | S25 Ultra | `off` — not built yet |
| FRIDAY | VPS operations — maintenance, debugging, optimisation, keeping services up, queue watcher. **The one built in this slice.** | arc-server | `off` until it heartbeats |
| DUM-E | Hands / worker — processes upload-queue items into the DB (future). | arc-server | `off` — not built yet |
| U | Role TBD — candidate: dedicated queue manager. FRIDAY watches the queue and hands items to U once U exists; until then FRIDAY holds them for JARVIS. | TBD | `off` — not built yet |

Statuses: `online` (awake, idle), `working` (awake, doing a task),
`standby` (awake, paused), `warning` (awake, something needs attention),
`off` (not running / not built yet).

## The brainboard — how agents talk

Three tables (migration 002, schema v3):

- `agents` — the roster. One row per agent: `name` (unique), `role`,
  `host`, `status`, `current_task`, `last_action`, `last_seen`, `created_at`.
- `agent_events` — the activity feed. `agent`, `level` (`info` / `warn` /
  `alert`), `event` (one plain line), `created_at`. Latest 20 shown on
  the Agents tab.
- `upload_queue` — items waiting to be processed into the DB (the upload
  queue): `kind` (`food` / `groceries` / `receipt` / `other` / `auto`),
  `source`, `payload` (JSON text), `description` (the uploader's own
  words), `files` (JSON array of relative paths, e.g.
  `["uploads/7/photo.jpg"]` — the photos live on disk under
  `<data-dir>/uploads/<queue-id>/`, never in the repo),
  `result_summary` (one line written by the resolving agent), `status`
  (`pending` / `processing` / `done` / `needs_review` / `failed`,
  default `pending`), `processed_by`, `created_at`. FRIDAY claims one
  pending item at a time, analyses its photos with the local vision
  model and writes the results through the API (see "Phase 2" below).

API (all `/api/*` need the existing `X-Api-Key` header, except
`POST /api/uploads`, which uses the logged-in session):

- `GET /api/agents` — the roster, seed order.
- `GET /api/agents/events` — latest 20 events, newest first.
- `POST /api/agents/heartbeat` — `{name, status, current_task}` (optional
  `last_action`). Updates that agent's row + `last_seen`. The agent must
  already exist in the roster; unknown names get 404.
- `POST /api/agents/event` — `{agent, level, event}`. Logs the event and
  updates that agent's `last_action`. Unknown agents / bad levels get 400.
- `GET /api/queue/pending` — `{"pending": N}`.
- `POST /api/uploads` — session auth, multipart: `images` (multiple
  image files), `description` (text), `kind`. Creates a pending queue
  row + stores the files. At least one image, at most 10, JPG/PNG/WebP/
  GIF only, 32 MB per batch.
- `GET /api/queue[?status=]` — queue items, newest first, with `files`
  (relative paths) and `file_urls` (`/uploads/<id>/<file>`).
- `POST /api/queue/<id>/claim` — `{"agent": "FRIDAY"}`. Atomically
  moves `pending` → `processing`; a second claim gets 409, so two
  agents can never process the same item.
- `POST /api/queue/<id>/resolve` — `{"status": "done" | "needs_review" |
  "failed", "result_summary": "..."}`. Only from `processing` (else
  409), so a result can never be recorded twice.

Rules:

- **Nobody fakes activity.** A "thinking" line on a card is a real
  `current_task` written by that agent's heartbeat. If an agent is off,
  the card says it is off.
- **Heartbeats are the liveness signal.** If an agent stops heartbeating,
  its `last_seen` goes stale — the dashboard shows the timestamp, it does
  not invent a status.
- **Every action is logged.** Anything an agent does to the server is an
  event in `agent_events`, so the feed is the audit trail.

## FRIDAY — VPS operations agent (built now)

Service: `agents/friday/` — Python 3.12, Docker SDK + `requests` +
`openssh-client`, runs as its own container (`friday`) on the VPS.
Loop: heartbeat every 60 s, full check every 5 min. First heartbeat +
check run immediately on start so the tab lights up fast. The check
round also runs the daily budget rollover: on the first check after
midnight FRIDAY calls POST /api/budgets/rollover for the day that just
ended (once per day, in-memory guard; the endpoint is idempotent, so a
restart or a double call moves nothing twice). She never computes the
rollover herself and never writes to the DB directly — the endpoint
does all of it server-side. She also answers "roll over the budgets"
from the Ask FRIDAY task inbox.

### Access model — real terminal access, through a whitelist

FRIDAY has its OWN SSH keypair and talks to the host as user `friday`
at `100.86.98.93`. It never gets an open shell: the host side pins the
key to a forced command — `scripts/friday-shell` (installed at
`/usr/local/bin/friday-shell`, root-owned, not writable by `friday`) —
which checks every command against a whitelist and rejects + logs
anything else. The key is also restricted in `authorized_keys`
(`no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty`).

The wrapper (`scripts/friday-shell`) permits ONLY these commands:

| Command | Notes |
|---|---|
| `systemctl restart\|status\|is-active <svc>` | `<svc>` ∈ `jellyfin`, `nginx`, `mysql`, `tailscaled`, `docker` |
| `systemctl list-units --failed` | |
| `journalctl -u <svc> --since <when> --no-pager` | `<svc>` as above; `--since` must be a compact value (`1h`, `30min`, `today`, a date, ISO datetime); `--lines <n>` optional, max 200 — the wrapper always enforces the cap |
| `docker ps` | |
| `docker logs --tail <n≤500> <container>` | container ∈ `dashboard`, `portainer`, `ollama`, `open-webui` |
| `docker restart <container>` | same watch list |
| `df -h`, `free -m`, `uptime` | |
| `openssl s_client -connect <domain>:443 -servername <domain>` | `<domain>` ∈ `jellyfin.mynetw0rk.com`, `cockpit.mynetw0rk.com`, `wenz.mynetw0rk.com`, same in both spots; the wrapper prints only the expiry date |

Everything else is rejected with a logged message (syslog, tag
`friday-shell`). No `apt`, no file writes, no editing SSH / firewall /
`authorized_keys` / CloudPanel config, no `sudo` in FRIDAY's commands,
no pipes, redirects or shell metacharacters (`; & | $ \` < > ( ) { } *
? ~ ' " \` and newlines are all rejected before any parsing).

One subtlety: `systemctl restart` needs root, so the wrapper itself
runs it via `sudo` — under a tightly-scoped sudoers entry that allows
exactly `/usr/bin/systemctl restart <svc>` for the five services and
nothing else (see the deploy checklist). FRIDAY's own commands never
contain `sudo`; the elevation happens inside the trusted wrapper only.
`systemctl status` / `is-active` / `list-units` need no sudo.
`journalctl -u` needs the `friday` user in the `systemd-journal`
group; `docker ...` needs it in the `docker` group.

FRIDAY uses the SSH path for: restarting host services
(`jellyfin`/`nginx`/`mysql`/`tailscaled`), reading their logs for
debugging, disk/memory/load checks, cert checks, and as a fallback for
container restarts when the Docker socket is unavailable. It KEEPS the
HTTP health checks (the real user-facing signal) and the Docker-socket
container restarts (fastest path for containers).

Every SSH command FRIDAY runs is logged as an agent_event (level
`info`, including the command and its result) — the activity feed is
the audit trail for its terminal access. Note the trade-off: a full
check runs ~10 SSH commands, so routine `SSH systemctl is-active …`
lines will fill the feed (latest 20 on the tab). Real problems are
still logged as `warn`/`alert` and are easy to spot; a future step
could filter routine SSH lines out of the feed view.

Checks (all read-only except restarting a watched service/container):

- **Host services** (jellyfin, nginx, mysql, tailscaled): `systemctl
  is-active` over SSH; if one is not active, restart it. Max 3
  restarts per service per day, then alert-only — never a loop. On a
  failed restart, pull `systemctl status` + `journalctl` for the debug
  snippet and log it.
- **Failed units**: `systemctl list-units --failed` over SSH; warn with
  the unit names.
- **Containers** (watch list: `dashboard`, `portainer`, `ollama`,
  `open-webui`): via the Docker socket first; if the socket is
  unavailable, SSH `docker ps` / `docker restart` as fallback. Same
  3-restarts-per-day cap, every restart logged as an event.
- **HTTP health**: dashboard `http://100.86.98.93:8080/login` (expect 200),
  Jellyfin `https://jellyfin.mynetw0rk.com/` (expect 302), Cockpit
  `https://100.86.98.93:9090` (expect 200, ignore cert), CloudPanel
  `https://100.86.98.93:8443` (expect 302, ignore cert). Failures logged
  as `warn`/`alert` events.
- **Host resources**: `df -h` (warn if root over 85%), `free -m`
  (warn if memory over 90% used), `uptime` (warn if 1-min load over 4.0
  on the 4-vCPU VPS).
- **Cert expiry**: TLS handshake to `jellyfin.mynetw0rk.com`,
  `cockpit.mynetw0rk.com`, `wenz.mynetw0rk.com` on 443 — via SSH
  `openssl s_client` when SSH is available, else Python `ssl`. Warn
  if a cert expires in under 30 days (at most once per domain per day).
  The current certs expire 26–27 Dec 2026, so this **will** warn on
  first run — that is correct behaviour, not a bug.
- **Queue**: `GET /api/queue/pending`. If items are pending and no queue
  worker (DUM-E or U) is `online`/`working`, log an `info` event:
  "N item(s) waiting in the upload queue — no queue worker online,
  holding for JARVIS". Only logged when the count changes (or hourly),
  not every check. When FRIDAY's own queue processing is enabled (the
  default — see "Phase 2" below), this watch stays quiet: the processor
  logs its own events per item instead.
- **Queue processing** (phase 2): every 2 min FRIDAY polls
  `GET /api/queue?status=pending`, claims one item, analyses its photos
  with the local vision model and writes the results through the API —
  see the "Phase 2" section below for the full flow and the confidence
  rules.
- **Optional local-LLM summary**: if a problem is found, one
  `docker exec` into the ollama container (`ollama run dolphin-mistral`,
  60 s timeout) to summarise the problem in one plain line. Any failure
  → skip silently and log the plain facts instead. Never blocks the loop.

Safety rules (hard, enforced by design — FRIDAY has no code path for them):

- NEVER touches SSH config, `authorized_keys`, UFW/firewall rules, MySQL
  data, CloudPanel config, or user passwords. Never installs or removes
  packages, never writes files on the host, never runs `sudo` itself.
- Only restarts services/containers from the watch lists. Never deletes data.
- If the dashboard API is unreachable, it retries with backoff and keeps
  its last state; if SSH is unavailable (no key), host checks are
  skipped and the loop keeps running on HTTP + socket checks; it never
  crashes the loop on one failed check.

### Deploy checklist (run on the VPS — nothing here is automated)

Do these in order, from `~/stacks/dashboard/` after `git pull`:

1. **Back up the live DB** and run migrations 002 + 003 (see the
   "Deployment" section below).
2. **Create the `friday` user** (no password, no shell login):
   ```
   sudo adduser --disabled-password --gecos "" friday
   sudo usermod -aG systemd-journal,docker friday
   ```
3. **Generate FRIDAY's keypair** (no passphrase — the container must
   use it unattended; the key is useless without the host-side
   restrictions anyway):
   ```
   sudo ssh-keygen -t ed25519 -f /home/ubuntu/friday_key -N "" -C "friday-agent"
   sudo chmod 600 /home/ubuntu/friday_key
   ```
   The private key stays at `/home/ubuntu/friday_key` and is mounted
   read-only into the container (see the compose file). Never commit it,
   never paste it in chat.
4. **Install the wrapper**:
   ```
   sudo cp scripts/friday-shell /usr/local/bin/friday-shell
   sudo chown root:root /usr/local/bin/friday-shell
   sudo chmod 755 /usr/local/bin/friday-shell
   ```
5. **Lock the sudoers entry** (restart only, nothing else):
   ```
   echo "friday ALL=(root) NOPASSWD: /usr/bin/systemctl restart jellyfin, /usr/bin/systemctl restart nginx, /usr/bin/systemctl restart mysql, /usr/bin/systemctl restart tailscaled, /usr/bin/systemctl restart docker" | sudo tee /etc/sudoers.d/friday
   sudo chmod 440 /etc/sudoers.d/friday
   sudo visudo -cf /etc/sudoers.d/friday
   ```
6. **Install the restricted key** for the `friday` user:
   ```
   sudo mkdir -p ~friday/.ssh && sudo chmod 700 ~friday/.ssh
   echo 'command="/usr/local/bin/friday-shell",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty '"$(sudo cat /home/ubuntu/friday_key.pub)" | sudo tee ~friday/.ssh/authorized_keys
   sudo chmod 600 ~friday/.ssh/authorized_keys
   sudo chown -R friday:friday ~friday/.ssh
   ```
7. **Test the restrictions by hand** (from any machine with the key):
   ```
   ssh -i /home/ubuntu/friday_key friday@100.86.98.93 'uptime'            # must work
   ssh -i /home/ubuntu/friday_key friday@100.86.98.93 'systemctl is-active jellyfin'  # must work
   ssh -i /home/ubuntu/friday_key friday@100.86.98.93 'rm -rf /'         # must be rejected
   ssh -i /home/ubuntu/friday_key friday@100.86.98.93                    # no command: must be rejected
   ```
   Check the audit trail: `sudo journalctl -t friday-shell --since 5min`.
8. **Start FRIDAY**:
   ```
   docker compose -f agents/friday/docker-compose.yml up -d --build
   docker logs friday --tail 30
   ```
   Then open the dashboard Agents tab: FRIDAY should flip to Online
   within a minute, with events in the feed. If SSH is misconfigured,
   FRIDAY still runs (HTTP + socket checks) and logs a warning — the
   container log will say "SSH key not found" or show SSH errors.
9. **To remove FRIDAY's access later**: `sudo userdel -r friday`,
   delete `/etc/sudoers.d/friday` and `/home/ubuntu/friday_key*`, and
   `docker compose -f agents/friday/docker-compose.yml down`.

## Deployment (dashboard app)

From `~/stacks/dashboard/` on the VPS, after `git pull`:

```
# 1. Back up the live DB
docker cp dashboard:/data/dashboard.db ./dashboard.db.bak-YYYYMMDD
# 2. Rebuild + restart the dashboard FIRST — the code is baked into the
#    Docker image (COPY), not volume-mounted, so migrating before the
#    rebuild would run the OLD image's migrate.py and apply nothing
docker compose up -d --build
# 3. Migrate (user_version 1 -> 4: 002 seeds the 5 agents, 003 adds the
#    upload-queue file columns, 004 adds agent_messages + agent_tasks
#    and the agent_events reason/detail columns; idempotent, keeps
#    all rows)
docker compose exec dashboard python migrations/migrate.py
# 4. Start FRIDAY (after the checklist above)
docker compose -f agents/friday/docker-compose.yml up -d --build
# 5. Phase 2 only: pull the vision model, then restart FRIDAY so it
#    joins the ai-core network + data volume (see "Phase 2" above)
docker exec ollama ollama pull llava
docker compose -f agents/friday/docker-compose.yml up -d --build
```
## Phase 2 — Uploads + FRIDAY queue processing (built now)

### The flow

1. Wenura opens the **Uploads tab** (6th tab), picks 1–10 photos, writes
   a description ("weekly shop at Tesco", "lunch — cheeseburger,
   840 kcal"), picks a kind (food / groceries / receipt / other / auto)
   and submits.
2. `POST /api/uploads` (session auth) creates a pending `upload_queue`
   row and stores the photos under `<data-dir>/uploads/<id>/`.
3. FRIDAY polls `GET /api/queue?status=pending` every 2 min, claims one
   item (`pending` → `processing`, atomic — a second claim gets 409).
4. FRIDAY reads the photos from the dashboard data volume (mounted
   read-only at `/data`) and the description, and sends them to the
   local vision model.
5. FRIDAY writes the results ONLY through the dashboard API
   (`POST /api/calories`, `/api/transactions`, `/api/groceries`) and
   resolves the item (`done` / `needs_review` / `failed`) with a
   one-line summary, plus an `agent_event` per item.

### The vision model

- **llava**, running on Ollama (the `ai-core_ai-core` network — FRIDAY
  joins it and calls `http://ollama:11434`). Only `dolphin-mistral` was
  on Ollama before; deploy pulls llava (~5 GB, disk has 137 GB free).
- Photos are downscaled to 1024px JPEG before sending (CPU inference is
  slow; a phone photo at full resolution would take far too long). Up to
  6 photos per analysis; more than that and the summary notes only the
  first 6 were read.
- Timeout 300 s per analysis. If Ollama is unreachable or llava is
  missing, the item resolves to `needs_review` — never a faked result.

### What gets written (and what never does)

- **Groceries:** item names/quantities read from packaging → grocery
  rows (expiry only when printed and readable; price only when visible;
  storage only for obvious items — frozen → freezer, milk/meat → fridge,
  bread/pasta → cupboard, else left unset). A confident shop + total
  also creates the shopping transaction and links the items to it.
- **Receipts:** a confident shop + total → transaction; item lines →
  grocery rows linked to it; calories only when printed on the receipt.
- **Food:** a calorie row is written ONLY when calories come from a
  visible label/menu in the photo or from the user's own description
  ("cheeseburger, 840 kcal" — user-stated facts are ground truth). A
  dish identified with no calorie source → `needs_review` ("identified
  as X but no calorie figure is visible — needs JARVIS to add
  calories"). No guessed calories, ever.
- **Confidence rule (hard):** the model reports a 0–100 confidence;
  below 70 the item goes to `needs_review` with what WAS found. A clash
  between the uploader's kind and the model's type at under 90%
  confidence also goes to `needs_review`. Items with nothing
  identifiable → `needs_review`, never `done`.

### FRIDAY's access for this (new in phase 2)

- Joins the external `ai-core_ai-core` network (Ollama's network) so it
  can reach `http://ollama:11434`.
- Mounts the dashboard's data volume read-only
  (`dashboard_data:/data:ro`). The volume's real Docker name is
  `dashboard_dashboard_data` (project `dashboard` + volume
  `dashboard_data`) — verify with `docker volume ls | grep dashboard`
  at deploy time and override `DASHBOARD_DATA_VOLUME` if it differs. If
  the mount is missing, FRIDAY logs a warning at startup and queue items
  resolve to `needs_review` ("no readable photos").
- Env: `OLLAMA_URL` (default `http://ollama:11434`),
  `FRIDAY_VISION_MODEL` (default `llava`), `FRIDAY_QUEUE_SECONDS`
  (default 120), `FRIDAY_QUEUE_ENABLED` (1/0), `FRIDAY_DATA_DIR`
  (default `/data`).
- Pillow added to FRIDAY's requirements (image downscaling).

### Deploy steps for phase 2 (on the VPS, in `~/stacks/dashboard/`, after `git pull`)

1. Back up the live DB, run migration 003 (user_version 2 → 3;
   idempotent, keeps all rows — see Deployment below).
2. Pull the vision model: `docker exec ollama ollama pull llava`
   (about 5 GB; takes a few minutes — it downloads, no inference yet).
3. Verify the data volume name: `docker volume ls | grep dashboard` —
   expect `dashboard_dashboard_data`. If it differs, set
   `DASHBOARD_DATA_VOLUME=<actual name>` in the shell before starting
   FRIDAY (or in `.env` — compose reads it).
4. Rebuild + restart the dashboard: `docker compose up -d --build`
   (new code has the Uploads tab + queue API).
5. Restart FRIDAY with the new compose (network + volume):
   `docker compose -f agents/friday/docker-compose.yml up -d --build`.
6. Check: `docker logs friday --tail 30` (should show queue 120s,
   ollama `http://ollama:11434`, no data-volume warning); open the
   Uploads tab, upload a test photo, watch it flip to done/needs_review
   within ~2 min (the first vision call on CPU can take a couple of
   minutes).

## Phase 3 — Thought logs, crew talk, Ask FRIDAY, Agents hub (built now)

The reference images for this phase: a dark AgentOS-style dashboard
(gauges + activity), a workflow node view, and a 3D node-graph canvas.
The hub is designed dark-first — the dashboard's light/dark toggle
still works, but the green glow, rounded cards and node graph are
built for dark mode.

### FRIDAY thinks out loud

Every check/action now logs a thought triple on `agent_events` —
`event` stays the short headline, `reason` is WHY she did it, `detail`
is WHAT she did + WHAT happened, all in plain English, the way JARVIS
explains things:

- Thought: "Jellyfin hasn't answered for two checks, so it may have
  crashed — I'll look at its recent logs before restarting it, in case
  the logs say why." Action: "Restarted the jellyfin service."
  Result: "Jellyfin is answering again (302)."
- A healthy check round logs exactly **one** calm line —
  "Health check: all clear — nothing to fix" — with the round's notes
  as its detail ("Checked: host services active: jellyfin, nginx…;
  disk 30% used; …"), not a wall of per-check lines.

The per-command SSH lines no longer go to the feed at all: they go to
container stdout (`docker logs friday` is the audit trail for her
terminal access). The one-line local-LLM summary (dolphin-mistral,
60 s timeout, template fallback) is still only for non-routine
problems, appended to the detail — it never blocks the loop.

### Agents talk to each other

`agent_messages` — `id, from_agent, to_agent, kind, message, created_at`.
FRIDAY posts a message whenever she hands something off: to JARVIS
when she finds something she can't fix ("Certs expire in 26 days —
flagging for renewal"), to DUM-E when queue work is waiting, to JARVIS
when an upload needs a human look. Handoffs are deduped to once per
key per day so a persistent problem doesn't spam the feed. JARVIS
posts messages from chat the same way (`POST /api/agents/message`,
key auth). Nothing is seeded — only real messages appear.

### Ask FRIDAY — the task inbox

`agent_tasks` — `id, agent, request, requested_by, status
(pending / working / done / declined), reply, created_at, updated_at`.
The Agents tab has a text box ("Ask FRIDAY…") that posts to
`POST /api/agents/tasks` (session auth — the web form). FRIDAY polls
the inbox every 60 s (`FRIDAY_TASK_SECONDS`) and maps the request to
her whitelisted capabilities:

- restart a service/container (jellyfin / nginx / mysql / tailscaled /
  docker / dashboard / portainer / ollama / open-webui)
- status/health report, disk/memory/load report, certificate report,
  upload-queue status, "what are you doing"

She executes through her existing SSH/docker paths, then replies via
the task reply + an `agent_message` to the requester + an event with
the thought triple. Two hard limits: **restarting docker or
tailscaled is always declined** — either would cut her own connection
— and restarts still respect the 3-per-day cap. Requests outside her
capabilities get a polite decline listing what she CAN do — never a
fake success, never an invented result.

### The Agents hub (redesigned tab)

- **Top:** the five agent cards (same roster), each with a status pill,
  current task with animated thinking dots, and connector chips
  (FRIDAY: Docker, SSH, Ollama, Dashboard API; JARVIS: Chat, Calendar,
  Gmail; EDITH: Phone; DUM-E: Upload queue; U: —).
- **FRIDAY health gauges:** checks run, restarts performed, queue items
  processed, warnings — computed live from `agent_events` /
  `agent_tasks` / `upload_queue`, simple numbers + bars, nothing faked.
- **Middle:** a live node graph (inline SVG, fixed node positions,
  curved edges). When a message passes between two agents, the edge
  between them pulses/glows green for a few seconds.
- **Bottom, two columns:** (a) the live conversation feed
  ("FRIDAY → JARVIS: certs expire in 26 days…", newest first);
  (b) the thought log — FRIDAY's thought → action → result cards,
  newest first.
- **Ask FRIDAY** box with the open tasks + their replies underneath.
- **Dynamic:** JavaScript polls `GET /api/hub` (session auth — one
  bundle: roster, events, messages, tasks, gauges) every 10 s and
  updates the tab in place, no reload, with smooth CSS transitions.
  The other five tabs are untouched.

### Migration 004

`migrations/004_agent_talk.sql` + `migrations/migrate.py`
(`TARGET_VERSION = 4`, idempotent, same pattern as 001–003): creates
`agent_messages` + `agent_tasks`, adds `agent_events.reason` and
`agent_events.detail`. `schema.sql` is updated to v4 for fresh installs.

### Deploy steps for phase 3 (on the VPS, in `~/stacks/dashboard/`, after `git pull`)

```
# 1. Back up the live DB
docker cp dashboard:/data/dashboard.db ./dashboard.db.bak-YYYYMMDD
# 2. Rebuild the dashboard FIRST (code is baked into the image —
#    migrating before the rebuild runs the old migrate.py)
docker compose up -d --build
# 3. Migrate (user_version 3 -> 4; idempotent, keeps all rows)
docker compose exec dashboard python migrations/migrate.py
# 4. Rebuild + restart FRIDAY (new thought logging + task inbox)
docker compose -f agents/friday/docker-compose.yml up -d --build
# 5. Check: docker logs friday --tail 30 (one calm "Health check:
#    all clear" line per healthy round, no per-command event spam);
#    open the Agents tab, ask FRIDAY "how's the disk?" and watch the
#    task flip to done with her reply within ~1 min.
```

## U — the queue manager (not built yet)

FRIDAY processes the queue itself now (phase 2), so U's role is open.
The standing candidate: dedicated queue manager — taking the queue off
FRIDAY so FRIDAY stays focused on ops, or running a smarter/bigger
vision model for the hard items FRIDAY marks `needs_review`. Until U
exists, FRIDAY does the queue work and JARVIS picks up the
`needs_review` items from chat.

## EDITH — phone agent (not built yet)

A phone can't run a local AI agent 24/7, so EDITH's realistic shape is:
the S25 Ultra streams notifications/events to the VPS, the agents decide
there, and actions on the phone go through JARVIS (Muse device control)
or Tasker. Not built in this slice — the roster row is the placeholder.

## DUM-E — worker (not built yet)

The hands that do the doing once the upload queue exists: take a queued
photo/receipt, work out what it is, write the row(s) into the DB, mark
the item done. Items it can't identify stay queued and flagged rather
than guessed. FRIDAY does this job for now (phase 2); DUM-E remains the
candidate for a dedicated worker if the queue grows beyond what FRIDAY
can chew through alongside ops.

## The Agents tab

The mission-control hub (redesigned in phase 3 — see "Phase 3"
above). Five agent cards on top — icon, name, role, status pill with a
pulsing dot when online/working, current-task line (animated
"thinking" dots while working), connector chips showing what each
agent is wired to, last seen, last action — then FRIDAY's health
gauges (checks run, restarts, queue items processed, warnings), a
live node graph where the edge between two agents glows when a
message passes between them, an "Ask FRIDAY" box with the open tasks
+ replies underneath, and two columns below: the live conversation
feed and FRIDAY's thought log (why / what she did / what happened).
The tab polls `GET /api/hub` every 10 s and updates in place. Off
agents are dimmed and say "Still off — not built yet."

## The Uploads tab

Sixth tab on the dashboard (after Agents). Upload form (1–10 photos +
description + kind) and the queue list underneath: each item shows its
photos as thumbnails, description, kind, status pill
(pending / processing / done / needs_review / failed), the resolving
agent's one-line summary, and who processed it. The nav badge counts
pending items.

## Deliberately left out of this slice

- No phone agent, no PC agent.
- No local-LLM decision-making in the ops loop — the ollama call there
  is a one-line summary helper only, and only when something is already
  wrong. (The vision model IS used for queue analysis — that is its job.)
- No auto-fix beyond container/service restarts. Anything else is an
  event for JARVIS to look at.
- No heartbeat "reaper" that marks stale agents off automatically — the
  tab shows `last_seen` and lets the human read it. (A reaper is a
  sensible next step once FRIDAY has run for a while.)
- No retry/re-queue for items stuck in `processing` (e.g. FRIDAY killed
  mid-analysis). They stay visible in the queue list; a reaper or a
  manual resolve is a future step.
