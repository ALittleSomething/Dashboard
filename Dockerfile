# Dashboard — single-container Flask app (Python 3.12 slim)
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py schema.sql seed.py ./
COPY dashboard ./dashboard
COPY templates ./templates
COPY migrations ./migrations
COPY tools/tailwind-input.css tools/build-tailwind.sh ./tools/

# Tailwind CSS (roadmap item 6): compile the utilities stylesheet at
# image-build time with the standalone CLI (v3.4.17, linux-x64). The
# 43 MB CLI binary cannot ride the snapshot push (UTF-8 files only,
# 16 MiB cap), so the build downloads it from GitHub releases instead
# of vendoring it; the generated dashboard/static/css/tailwind.css is
# also committed, so a plain checkout works without running the CLI.
# No Node in the image, no CDN at runtime. Regenerate locally with
# ./tools/build-tailwind.sh (same CLI command, local binary).
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && curl -sSL -o /tmp/tailwindcss https://github.com/tailwindlabs/tailwindcss/releases/download/v3.4.17/tailwindcss-linux-x64 \
 && chmod +x /tmp/tailwindcss \
 && /tmp/tailwindcss -i tools/tailwind-input.css -o dashboard/static/css/tailwind.css --content "templates/**/*.html" --minify \
 && rm /tmp/tailwindcss

# SQLite lives in /data (a named volume in compose); never baked into the image.
ENV DASHBOARD_DB=/data/dashboard.db
VOLUME /data
EXPOSE 8080

CMD ["python", "app.py"]
