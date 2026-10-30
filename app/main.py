"""FastAPI app factory for the Canva Service internal API (:8080, /v1)."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import get_db, router as api_router
from app.config import load_dotenv_if_present
from app.schemas.api import (
    HealthCheckResponse,
    HealthDatabaseStats,
    HealthIntegrationGuide,
    HealthITokenStatus,
    HealthStockSnapshot,
)
from app.service import outbox, stock

load_dotenv_if_present()


def create_app() -> FastAPI:
    app = FastAPI(
        title="vhps-canva-service",
        version="1.0.0",
        description=(
            "Headless Core API & Worker Service cho hệ thống quản lý Canva Teams, "
            "giữ ghế (Stock Reservation), gửi lời mời tự động và đồng bộ sự kiện Outbox."
        ),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api_router, prefix="/v1")

    @app.get(
        "/v1/health",
        response_model=HealthCheckResponse,
        tags=["Health & Discovery"],
        summary="Kiểm tra sức khỏe hệ thống & Thông tin đấu nối API (Health Check)",
    )
    @app.get(
        "/v1/healthz",
        response_model=HealthCheckResponse,
        tags=["Health & Discovery"],
        summary="Alias kiểm tra sức khỏe hệ thống (Kubernetes / Docker Liveness Probe)",
    )
    @app.get(
        "/health",
        response_model=HealthCheckResponse,
        tags=["Health & Discovery"],
        include_in_schema=False,
    )
    async def healthz(
        pool: str = Query(
            default="canva_default",
            description="Tên Pool cần kiểm tra nhanh số lượng ghế trống (`stock.available_seats`).",
        ),
        check_itoken: bool = Query(
            default=False,
            description="Đặt `true` để ping kiểm tra kết nối trực tiếp tới I-Token sidecar (`CANVA_I_TOKEN_URL`).",
        ),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> HealthCheckResponse:
        """Endpoint kiểm tra trạng thái sống (Health Check) và khám phá dịch vụ (Service Discovery).

        - **Không yêu cầu xác thực** (Public probe cho Docker, Uptime monitor, hoặc bước handshake đầu tiên từ WebUI / Telegram Bot).
        - **Input (Query Params):**
          - `pool` (mặc định `"canva_default"`): Kiểm tra số ghế trống khả dụng của pool.
          - `check_itoken` (mặc định `false`): Nếu `true`, thực hiện HTTP GET tới I-Token microservice.
        - **Output (`HealthCheckResponse`):**
          - Trạng thái tổng thể (`status`), thống kê SQLite (`database`), số ghế trống (`stock`), trạng thái I-Token (`itoken_service`) và chỉ dẫn đấu nối (`integration_guide`).
        """
        try:
            acc_total = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            acc_ok = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE enabled = 1 AND health = 'ok'"
            ).fetchone()[0]
            team_total = conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0]
            team_ok = conn.execute(
                "SELECT COUNT(*) FROM teams WHERE sheet_enabled = 1 AND ops_paused = 0 AND health = 'ok'"
            ).fetchone()[0]
            queued_cnt = conn.execute(
                "SELECT COUNT(*) FROM invites WHERE status = 'queued'"
            ).fetchone()[0]
            invited_cnt = conn.execute(
                "SELECT COUNT(*) FROM invites WHERE status = 'invited'"
            ).fetchone()[0]
            latest_seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM events"
            ).fetchone()
            latest_seq = int(latest_seq_row[0]) if latest_seq_row else 0
            acked_seq = outbox.get_ack_seq(conn)
            avail_seats, inv_rev = stock.pool_available(conn, pool)
            inv_rev = max(1, inv_rev)
            db_ok = True
        except sqlite3.Error:
            acc_total = 0
            acc_ok = 0
            team_total = 0
            team_ok = 0
            queued_cnt = 0
            invited_cnt = 0
            latest_seq = 0
            acked_seq = 0
            avail_seats = 0
            inv_rev = 1
            db_ok = False

        itoken_url = os.environ.get("CANVA_I_TOKEN_URL", "http://127.0.0.1:8787/mint-i")
        itoken_status = "skipped"
        if check_itoken:
            import httpx

            health_url = itoken_url.rsplit("/", 1)[0] + "/health" if "/" in itoken_url else itoken_url
            try:
                async with httpx.AsyncClient(timeout=2.5) as client:
                    r = await client.get(health_url)
                    itoken_status = "ok" if r.status_code < 500 else "unreachable"
            except Exception:
                itoken_status = "unreachable"

        return HealthCheckResponse(
            status="ok" if db_ok else "degraded",
            service="vhps-canva-service",
            version="1.0.0",
            timestamp=datetime.now(UTC),
            api="ok",
            worker="ok" if db_ok else "unknown",
            sheets="ok" if db_ok else "unknown",
            accounts="ok" if acc_ok > 0 else "empty",
            teams="ok" if team_ok > 0 else "empty",
            database=HealthDatabaseStats(
                connected=db_ok,
                inventory_revision=inv_rev,
                accounts_total=acc_total,
                accounts_healthy=acc_ok,
                teams_total=team_total,
                teams_sellable=team_ok,
                active_invites_queued=queued_cnt,
                active_invites_invited=invited_cnt,
                outbox_latest_seq=latest_seq,
                outbox_acked_seq=acked_seq,
            ),
            stock=HealthStockSnapshot(
                pool=pool,
                available_seats=avail_seats,
                inventory_revision=inv_rev,
            ),
            itoken_service=HealthITokenStatus(
                configured_url=itoken_url,
                status=itoken_status,
            ),
            integration_guide=HealthIntegrationGuide(
                base_path="/v1",
                docs_url="/docs",
                openapi_url="/openapi.json",
                auth_methods=[
                    "Header: X-API-Key: <CANVA_API_SECRET>",
                    "Header: Authorization: Bearer <CANVA_API_SECRET>",
                    "HMAC-SHA256: X-Timestamp, X-Nonce, X-Signature",
                ],
                core_endpoints={
                    "health": "GET /v1/health",
                    "stock": "GET /v1/stock?pool=canva_default",
                    "list_teams": "GET /v1/teams?include_roster=true",
                    "create_team": "POST /v1/teams",
                    "scan_all_teams": "POST /v1/teams/scan-all",
                    "scan_team": "POST /v1/teams/{team_id}/scan",
                    "team_roster": "GET /v1/teams/{team_id}/roster",
                    "team_ops_pause": "POST /v1/teams/{team_id}/ops-pause",
                    "team_direct_invite": "POST /v1/teams/{team_id}/invite",
                    "team_remove_member": "POST /v1/teams/{team_id}/members/remove",
                    "team_member_expiration": "POST /v1/teams/{team_id}/members/expiration",
                    "team_delete_pending": "POST /v1/teams/{team_id}/pending/delete",
                    "expiring_members": "GET /v1/members/expiring",
                    "expire_sweep": "POST /v1/members/expire-sweep",
                    "list_sessions": "GET /v1/sessions",
                    "import_session": "POST /v1/sessions/import",
                    "import_session_form": "POST /v1/sessions/import-form",
                    "pause_account_teams": "POST /v1/sessions/{account_id}/pause-all-teams",
                    "list_invites": "GET /v1/invites?reveal=true&limit=200",
                    "create_invite": "POST /v1/invites",
                    "get_invite": "GET /v1/invites/{order_code}",
                    "reinvite": "POST /v1/invites/{order_code}/reinvite",
                    "extend_invite": "POST /v1/invites/{order_code}/extend",
                    "cancel_invite": "POST /v1/invites/{order_code}/cancel",
                    "resolve_invite": "POST /v1/invites/{order_code}/resolve",
                    "events_stream": "GET /v1/events?after=0&limit=100",
                },
            ),
        )

    return app


app = create_app()
