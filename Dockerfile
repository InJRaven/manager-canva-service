# syntax=docker/dockerfile:1

# Base: Playwright's official Python image, pinned to match playwright==1.64.1
# (see pyproject.toml / uv.lock). Confirmed tag exists via
# `curl https://mcr.microsoft.com/v2/playwright/python/tags/list` (2026-10-25).
FROM mcr.microsoft.com/playwright/python:v1.64.1-noble

# Node.js 20.x — worker shells out to `node` for the vendored anti-bot VM (worker/vm_port/).
# xvfb — real (non-headless) Chromium needs a virtual display; Canva blocks headless via Cloudflare.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs xvfb \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# uv — pinned, used to install from the lockfile.
RUN pip install --no-cache-dir uv==0.13.5

WORKDIR /app

# Non-root user. Owns /app so `uv sync` and runtime writes (sqlite db, secrets/) work.
RUN groupadd -r canva \
    && useradd -r -g canva -d /app -s /usr/sbin/nologin canva \
    && mkdir -p /app/data /app/secrets \
    && chown -R canva:canva /app

COPY --chown=canva:canva pyproject.toml uv.lock ./
USER canva
RUN uv sync --frozen --no-dev

COPY --chown=canva:canva . .

EXPOSE 8080 8081

# Internal API healthcheck (stdlib only, no curl needed in the running container).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/v1/healthz', timeout=3).status == 200 else 1)"

# app.main:app is pending (not written yet) — see docs/DEPLOY.md.
# xvfb-run wraps uvicorn so Playwright gets a real X display instead of --headless.
CMD ["xvfb-run", "-a", "uv", "run", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
