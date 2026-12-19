# syntax=docker/dockerfile:1
# Multi-stage. Dependencies are pinned; the runtime image carries no build tools.

FROM python:3.13-slim AS builder
WORKDIR /build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt .
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# The Docker *client* only. The sandbox launches sibling containers through a
# mounted socket, so the image needs the CLI; without it SandboxRunner finds no
# docker binary and silently refuses to run any analysis.
FROM docker:28-cli AS dockercli

FROM python:3.13-slim AS runtime
LABEL org.opencontainers.image.title="Dossier" \
      org.opencontainers.image.description="Incident triage agent. Proposes; never applies." \
      org.opencontainers.image.source="https://github.com/khaledabubukker/dossier" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app/src \
    APP_PORT=8080

# DOCKER_GID must match the group of /var/run/docker.sock on the host, or the
# non-root app user cannot reach it.
#   Linux:                   stat -c '%g' /var/run/docker.sock   (often 999)
#   Docker Desktop (mac/Win): 0 — the socket is proxied and root-owned
ARG DOCKER_GID=999
RUN set -eu; \
    groupadd --system --gid 10001 app; \
    useradd  --system --uid 10001 --gid app --no-create-home app; \
    existing="$(getent group "${DOCKER_GID}" | cut -d: -f1 || true)"; \
    if [ -n "$existing" ]; then \
      # The gid already exists (gid 0 is root, which is the Docker Desktop case).
      # Join that group. NEVER rename it: renaming root to "docker" breaks the image.
      usermod -aG "$existing" app; \
    else \
      groupadd --system --gid "${DOCKER_GID}" docker; \
      usermod -aG docker app; \
    fi

COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=app:app src/ ./src/
COPY --chown=app:app config/ ./config/
COPY --chown=app:app web/ ./web/
COPY --chown=app:app data/corpus/ ./data/corpus/
RUN mkdir -p /app/data && chown -R app:app /app/data

USER app
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=4s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=3).status==200 else 1)"

CMD ["python", "-m", "uvicorn", "dossier.api.main:app", "--host", "0.0.0.0", "--port", "8080"]
