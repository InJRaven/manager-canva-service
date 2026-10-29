# Multi-stage Dockerfile for vhps-canva-service
#
# Targets:
#   1. `service` (default): Lightweight 100% browserless Python image (~150MB)
#      for running the Internal API (:8080), Admin UI (:8081), and Worker loop.
#      Mints Castle (`B`) and Fingerprint (`F`) tokens in pure Python and fetches
#      reCAPTCHA Enterprise (`I`) tokens over HTTP from `CANVA_I_TOKEN_URL`.
#   2. `itoken`: Linux container with Chromium + Xvfb virtual display for running
#      the account-independent `tools/i_token_server.py` microservice (:8787).

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install curl for container healthchecks
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY pyproject.toml ./
RUN pip install --upgrade pip && \
    pip install \
        "bcrypt>=5.0.0" \
        "cryptography>=50.0.2" \
        "curl-cffi>=0.16.3" \
        "email-validator>=2.3.0" \
        "fastapi>=0.162.0" \
        "google-auth>=2.62.0" \
        "gspread>=6.2.1" \
        "httpx>=0.28.1" \
        "jinja2>=3.1.6" \
        "pydantic>=2.14.1" \
        "python-multipart>=0.0.32" \
        "uvicorn[standard]>=0.54.0"

COPY app ./app
COPY admin_ui ./admin_ui
COPY sheets ./sheets
COPY worker ./worker
COPY tools ./tools
COPY tests ./tests

RUN mkdir -p /app/data /app/secrets

# -----------------------------------------------------------------------------
# Target 1: `service` (100% browserless API / Admin UI / Worker)
# -----------------------------------------------------------------------------
FROM base AS service

EXPOSE 8080 8081

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]

# -----------------------------------------------------------------------------
# Target 2: `itoken` (Chromium + Xvfb headful-in-RAM I-Token Microservice)
# -----------------------------------------------------------------------------
FROM base AS itoken

RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium \
    xvfb \
    xauth \
    fonts-liberation \
    libnss3 \
    libxss1 \
    libasound2 \
    libatk-bridge2.0-0 \
    libgtk-3-0 \
    libdrm2 \
    libgbm1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install "playwright>=1.50.0"

ENV CHROME_BIN=/usr/bin/chromium

EXPOSE 8787

CMD ["xvfb-run", "--auto-servernum", "--server-args=-screen 0 1920x1080x24", "python", "tools/i_token_server.py", "--host", "0.0.0.0", "--port", "8787"]
