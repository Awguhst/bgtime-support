FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    WEB_CONCURRENCY=2

WORKDIR /srv

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY context ./context
COPY static ./static

RUN useradd --create-home --uid 10001 bot && chown -R bot:bot /srv
USER bot

# PORT is set by the platform (Railway, Heroku, Cloud Run); 8000 when run by hand.
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/healthz', timeout=3)"

# One worker per CPU core is a good start (WEB_CONCURRENCY); the service is stateless, so run as many
# replicas as needed.
CMD exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$PORT" \
    --workers "$WEB_CONCURRENCY" --proxy-headers --forwarded-allow-ips "*" --no-access-log
