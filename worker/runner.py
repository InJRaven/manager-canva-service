r"""Background worker loop runner for vhps-canva-service.

Executes in a continuous cycle:
  1. `recover_stale_leases`: recover any crashed `inviting` / `revoking` leases.
  2. `reconcile_cancel_requests`: process any pending `/cancel` requests (`cancel_requested=1`).
  3. `process_queued_invites`: send pure-Python HTTP Canva invites (`assess` -> `create`) for `queued` orders.
  4. `reconcile_active_invites`: scan `invited` / `vanished` orders for join or 30m TTL revoke.
  5. `deliver_due_webhooks`: push undelivered events from the outbox to `BOT_INTERNAL_URL`.

Usage:
  .\.venv\Scripts\python.exe -m worker.runner
  .\.venv\Scripts\python.exe -m worker.runner --once
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import time

from app.api.routes import _resolve_db_path
from app.config import load_dotenv_if_present
from app.db.connection import connect
from app.db.migrate import apply_schema
from worker.canva_client import CanvaClientProtocol, HttpCanvaClient
from worker.reconcile import (
    process_queued_invites,
    reconcile_active_invites,
    reconcile_cancel_requests,
    reconcile_expired_memberships,
    recover_stale_leases,
)
from worker.webhook import deliver_due_webhooks

logger = logging.getLogger("canva.worker")


def run_worker_tick(
    conn: sqlite3.Connection,
    client: CanvaClientProtocol | None = None,
    *,
    worker_id: str = "worker-main",
) -> dict:
    """Run one complete tick of the worker & webhook pipeline."""
    canva_client = client or HttpCanvaClient()
    ttl_minutes = int(os.environ.get("CANVA_INVITE_TTL_MINUTES", "30"))
    lease_seconds = int(os.environ.get("CANVA_OPERATION_LEASE_SECONDS", "180"))
    max_attempts = int(os.environ.get("CANVA_MAX_WORKER_ATTEMPTS", "3"))
    role = os.environ.get("CANVA_DEFAULT_ROLE", "B")

    recovered = recover_stale_leases(conn, canva_client, ttl_minutes=ttl_minutes)
    cancelled = reconcile_cancel_requests(conn, canva_client)
    processed = process_queued_invites(
        conn,
        canva_client,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        ttl_minutes=ttl_minutes,
        max_worker_attempts=max_attempts,
        role=role,
    )
    reconciled = reconcile_active_invites(
        conn,
        canva_client,
        worker_id=worker_id,
        lease_seconds=lease_seconds,
    )
    expired_kicked = reconcile_expired_memberships(conn, canva_client)
    webhooks = deliver_due_webhooks(conn)

    return {
        "recovered": recovered,
        "cancelled": cancelled,
        "processed": processed,
        "reconciled": reconciled,
        "expired_kicked": expired_kicked,
        "webhooks": webhooks,
    }


def main() -> None:
    load_dotenv_if_present()
    parser = argparse.ArgumentParser(description="Run vhps-canva-service background worker loop")
    parser.add_argument("--once", action="store_true", help="Run a single tick and exit")
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("CANVA_SCAN_SECONDS", "15")),
        help="Seconds between worker ticks (default: CANVA_SCAN_SECONDS or 15s)",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    db_path = _resolve_db_path()
    logger.info("Starting worker against SQLite DB: %s", db_path)
    client = HttpCanvaClient()

    while True:
        conn = connect(db_path)
        try:
            apply_schema(conn)
            summary = run_worker_tick(conn, client)
            if any(
                [
                    summary["recovered"],
                    summary["cancelled"],
                    summary["processed"],
                    summary["reconciled"],
                    summary["webhooks"]["delivered"],
                    summary["webhooks"]["failed"],
                ]
            ):
                logger.info("Worker tick summary: %s", summary)
        except Exception:
            logger.exception("Error during worker tick")
        finally:
            conn.close()

        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
