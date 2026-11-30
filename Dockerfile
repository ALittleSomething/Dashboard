# Dashboard — single-container Flask app (Python 3.12 slim)
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py schema.sql seed.py ./
COPY dashboard ./dashboard
COPY templates ./templates
COPY migrations ./migrations

# SQLite lives in /data (a named volume in compose); never baked into the image.
ENV DASHBOARD_DB=/data/dashboard.db
VOLUME /data
EXPOSE 8080

CMD ["python", "app.py"]
