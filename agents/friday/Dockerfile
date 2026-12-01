# FRIDAY — VPS operations agent (Python 3.12 slim)
#
# Build context is the REPO ROOT (set in docker-compose.yml:
# build.context ../..), because the image needs scripts/
# payment_parsers.py as well as agents/friday/ — FRIDAY imports the
# shared ACCOUNT_ALIASES map from it instead of carrying a hand-synced
# local copy (see friday.py). All COPY paths below are repo-root
# relative for that reason.
FROM python:3.12-slim

WORKDIR /app

COPY agents/friday/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# openssh-client: FRIDAY talks to the host over SSH (own keypair, forced
# command wrapper — see docs/agents-design.md). No other apt packages.
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Shared payment-parser module (single source for ACCOUNT_ALIASES).
# Copied, not volume-mounted, so the image is self-contained.
COPY scripts/payment_parsers.py ./payment_parsers.py

COPY agents/friday/friday.py .

# DASHBOARD_URL + DASHBOARD_API_KEY come from the environment (compose
# reads DASHBOARD_API_KEY from the dashboard's .env). No secrets baked in.
CMD ["python", "friday.py"]
