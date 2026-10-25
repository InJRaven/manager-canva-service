"""FastAPI app factory for the Canva Service internal API (:8080, /v1)."""

from fastapi import FastAPI

from app.api.routes import router as api_router


def create_app() -> FastAPI:
    app = FastAPI(title="vhps-canva-service")
    app.include_router(api_router, prefix="/v1")

    @app.get("/v1/healthz")
    async def healthz() -> dict:
        # STUB: sub-component checks not wired up yet (no DB/worker/sheets
        # integration in this phase). api is the only thing we can actually
        # vouch for here.
        return {
            "status": "ok",
            "api": "ok",
            "worker": "unknown",
            "sheets": "unknown",
            "accounts": "unknown",
            "teams": "unknown",
        }

    return app


app = create_app()
