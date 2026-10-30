"""Canva Service API client for Telegram Bot.

Interacts with the Canva Service REST API (:8080/v1) using X-API-Key authentication.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class CanvaApiClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.headers = {
            "X-API-Key": self.api_key,
            "Content-Type": "application/json",
            "User-Agent": "VHPS-Canva-TelegramBot/1.0",
        }

    async def get_stock(self, pool: str = "canva_default") -> int:
        """Get the number of available free seats in the pool."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(
                    f"{self.base_url}/stock",
                    params={"pool": pool},
                    headers=self.headers,
                )
                if res.status_code == 200:
                    data = res.json()
                    return int(data.get("available", 0))
                logger.error("get_stock failed: %s %s", res.status_code, res.text)
                return 0
        except Exception as exc:
            logger.error("get_stock network error: %s", exc)
            return 0

    async def get_teams(self) -> list[dict[str, Any]]:
        """Get the list of all active Canva teams and their capacity/seats."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(
                    f"{self.base_url}/teams",
                    headers=self.headers,
                )
                if res.status_code == 200:
                    return res.json().get("teams", [])
                logger.error("get_teams failed: %s %s", res.status_code, res.text)
                return []
        except Exception as exc:
            logger.error("get_teams network error: %s", exc)
            return []

    async def create_invite(
        self,
        order_code: str,
        email: str,
        pool: str = "canva_default",
        attempt: int = 1,
    ) -> dict[str, Any]:
        """Admit an order and request an invite for the customer email."""
        payload = {
            "order_code": order_code,
            "email": email.strip().lower(),
            "pool": pool,
            "attempt": attempt,
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    f"{self.base_url}/invites",
                    json=payload,
                    headers=self.headers,
                )
                if res.status_code in (200, 201):
                    return {"success": True, "data": res.json()}
                return {
                    "success": False,
                    "status_code": res.status_code,
                    "error": res.json().get("detail", res.text) if res.headers.get("content-type") == "application/json" else res.text,
                }
        except Exception as exc:
            logger.error("create_invite error: %s", exc)
            return {"success": False, "error": str(exc)}

    async def get_invite(self, order_code: str) -> dict[str, Any]:
        """Fetch status and details of an invite/order."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(
                    f"{self.base_url}/invites/{order_code}",
                    headers=self.headers,
                )
                if res.status_code == 200:
                    return {"success": True, "data": res.json()}
                if res.status_code == 404:
                    return {"success": False, "error": "not_found"}
                return {"success": False, "error": res.text}
        except Exception as exc:
            logger.error("get_invite error: %s", exc)
            return {"success": False, "error": str(exc)}

    async def reinvite(self, order_code: str) -> dict[str, Any]:
        """Re-send invite for an order."""
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    f"{self.base_url}/invites/{order_code}/reinvite",
                    json={},
                    headers=self.headers,
                )
                if res.status_code == 200:
                    return {"success": True, "data": res.json()}
                return {"success": False, "error": res.text}
        except Exception as exc:
            logger.error("reinvite error: %s", exc)
            return {"success": False, "error": str(exc)}

