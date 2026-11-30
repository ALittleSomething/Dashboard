# FRIDAY — VPS operations agent (Python 3.12 slim)
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# openssh-client: FRIDAY talks to the host over SSH (own keypair, forced
# command wrapper — see docs/agents-design.md). No other apt packages.
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

COPY friday.py .

# DASHBOARD_URL + DASHBOARD_API_KEY come from the environment (compose
# reads DASHBOARD_API_KEY from the dashboard's .env). No secrets baked in.
CMD ["python", "friday.py"]
