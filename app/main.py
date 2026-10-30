"""FastAPI app factory for the Canva Service internal API (:8080, /v1)."""

from __future__ import annotations

import sqlite3

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import get_db, router as api_router
from app.config import load_dotenv_if_present

load_dotenv_if_present()


def create_app() -> FastAPI:
    app = FastAPI(title="vhps-canva-service")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api_router, prefix="/v1")

    @app.get("/v1/healthz")
    async def healthz(conn: sqlite3.Connection = Depends(get_db)) -> dict:
        try:
            acc_ok = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE enabled = 1 AND health = 'ok'"
            ).fetchone()[0]
            team_ok = conn.execute(
                "SELECT COUNT(*) FROM teams WHERE sheet_enabled = 1 AND ops_paused = 0 AND health = 'ok'"
            ).fetchone()[0]
            db_ok = True
        except sqlite3.Error:
            acc_ok = 0
            team_ok = 0
            db_ok = False

        return {
            "status": "ok" if db_ok else "degraded",
            "api": "ok",
            "worker": "ok" if db_ok else "unknown",
            "sheets": "ok" if db_ok else "unknown",
            "accounts": "ok" if acc_ok > 0 else "empty",
            "teams": "ok" if team_ok > 0 else "empty",
        }

    return app


app = create_app()
