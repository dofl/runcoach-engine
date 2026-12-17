FROM python:3.12-slim

# openssl: VAPID key generation + Web Push encryption (integrations/web_push.py)
# tzdata: local-time schedules (weekly plan, briefings)
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssl tzdata \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Amsterdam \
    RUNCOACH_WEB_HOST=0.0.0.0 \
    RUNCOACH_WEB_PORT=8765

WORKDIR /app
COPY requirements*.txt ./
# requirements-garmin.txt (optional direct Garmin Connect integration) is installed when present
RUN pip install --no-cache-dir -r requirements.txt \
 && if [ -f requirements-garmin.txt ]; then pip install --no-cache-dir -r requirements-garmin.txt; fi

COPY . .
RUN useradd --system --uid 10001 --home-dir /app runcoach \
 && mkdir -p /app/data /app/config \
 && chown -R runcoach /app/data /app/config

USER runcoach
# data/   = SQLite DB, VAPID keys, audits, initial_credentials.txt
# config/ = env file written by the web UI (e.g. Strava app credentials)
VOLUME ["/app/data", "/app/config"]
EXPOSE 8765

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8765/login',timeout=4); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "cli.py", "web"]
