FROM python:3.13-alpine

LABEL org.opencontainers.image.title="StackPulse" \
      org.opencontainers.image.description="CPU, memory, network, disk I/O and disk space per Docker Compose stack, across hosts" \
      org.opencontainers.image.source="https://github.com/HexLions/stackpulse" \
      org.opencontainers.image.licenses="AGPL-3.0-only"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080

RUN adduser -D -H -u 10001 stackpulse
WORKDIR /app
COPY app/ /app/

# Runs unprivileged by default. To measure bind mounts through /hostfs, run as root (see README).
USER 10001
EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s --start-period=180s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8080'), timeout=4)"

CMD ["python", "/app/stackpulse.py"]
