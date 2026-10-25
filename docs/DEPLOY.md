# Deploy

## Networks

Two external networks, created once, outside this compose file:

```bash
docker network create --internal canva-net   # Bot <-> canva-service, internal API only
docker network create proxy                  # Caddy edge network (skip if Caddy stack already made it)
```

`canva-net` is `--internal`: no egress, no route to the internet. That's right for
Bot<->Service traffic but wrong for canva-service itself — it also has to reach
canva.com and Google Sheets. So canva-service joins THREE networks:

- `default` (plain bridge, compose-managed) — egress to canva.com / sheets API
- `canva-net` (external, internal) — Bot calls internal API on :8080
- `proxy` (external) — Caddy reaches Admin UI on :8081

Only :8080 and :8081 are `expose`d (container-to-container), never `ports:` (no host
publish). Caddy's upstream config must point only at :8081 — nothing on `proxy`
should ever reach :8080.

Single-container tradeoff: Admin UI and internal API run in the same `canva-service`
container (simplest). Stronger isolation (separate `canva-admin` sidecar process,
still same image) is optional later if :8081 needs to be reachable without also
giving that process whatever capabilities the API/worker process holds.

## Build & run

```bash
cp .env.example .env   # fill in secrets; .env is gitignored, never commit it
docker compose build
docker compose up -d
```

## Env

`docker-compose.yml` reads `env_file: .env`. Copy `.env.example` -> `.env` and fill
in real values. Do not put secrets in compose or the Dockerfile.

## TODO for operator

- `app.main:app` (FastAPI entrypoint) does not exist yet — Dockerfile CMD and the
  healthcheck both assume it. Image will build but container will fail to start
  until it's written.
- No `admin_ui` entrypoint wired into `app.main` yet either (needed for :8081 to
  actually serve something).
- Verify base image tag `v1.64.1-noble` still exists at build time
  (`mcr.microsoft.com/playwright/python`) — matches `playwright==1.64.1` pinned in
  `uv.lock` as of 2026-10-25.
