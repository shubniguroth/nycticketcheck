# syntax=docker/dockerfile:1.7
#
# NYCTicketCheck container. Pure Python, no native deps, runs as non-root.
#
# Default behavior: read .env (via --env-file), query SODA, write
# /data/state.json, email on change. Override the CMD to run differently.
#
# Build:
#   docker build -t nycticketcheck .
#
# Run (one-shot):
#   docker run --rm \
#       --env-file .env \
#       -v $(pwd)/data:/data \
#       ghcr.io/shubniguroth/nycticketcheck:latest
#
# State persists in the volume so --notify-on-change works across runs.

FROM python:3.14-slim-bookworm

LABEL org.opencontainers.image.source="https://github.com/shubniguroth/nycticketcheck" \
      org.opencontainers.image.description="NYC parking and camera ticket monitor with email notifications" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Non-root user. Numeric UID/GID makes Synology + Kubernetes volume permissions saner.
RUN groupadd -r -g 1000 app \
 && useradd  -r -u 1000 -g app -d /app -s /sbin/nologin app

WORKDIR /app

# Deps in their own layer for build cache hits when only source changes.
COPY requirements.txt ./
RUN pip install -r requirements.txt

# Source. Listed explicitly so adding scratch files locally never bloats the image.
COPY check.py soda_lookup.py models.py notify.py ./

# State directory. Mount a volume here so state.json survives container restarts.
RUN mkdir -p /data && chown app:app /data
VOLUME ["/data"]

USER app

ENTRYPOINT ["python", "/app/check.py"]
CMD ["--save", "/data/state.json", "--notify-on-change"]
