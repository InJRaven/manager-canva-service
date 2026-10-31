"""Service -> Bot HMAC-signed webhook dispatcher (plan v7 §2.2, §4.6, §4.7).

Reads due events from `app.service.outbox.due_for_delivery`, signs each
event payload with `CANVA_EVENT_SECRET` using `app.security.hmac_auth.sign`,
and posts to `BOT_INTERNAL_URL`. Marks delivered on 2xx or schedules
exponential backoff retry on failure. Delivery is skipped while
`BOT_INTERNAL_URL` is unset.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import httpx

from app.security import hmac_auth
from app.service import outbox

_DEFAULT_EVENT_SECRET = "test-event-secret-do-not-use-in-prod"


def deliver_due_webhooks(
    conn: sqlite3.Connection,
    *,
    bot_url: str | None = None,
    event_secret: str | None = None,
    transport: httpx.BaseTransport | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Send all due outbox events to the Bot's internal webhook endpoint."""
    now_dt = now or datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    target_url = bot_url or os.environ.get("BOT_INTERNAL_URL")
    if not target_url:
        # No consumer configured: keep events pending in the outbox until one is.
        return {"delivered": 0, "failed": 0}
    secret = event_secret or os.environ.get("CANVA_EVENT_SECRET") or _DEFAULT_EVENT_SECRET

    parsed_url = httpx.URL(target_url)
    raw_target = parsed_url.raw_path.decode("ascii") or "/internal/canva/events"

    due_events = outbox.due_for_delivery(conn, now_iso)
    delivered = 0
    failed = 0

    with httpx.Client(transport=transport, timeout=10.0) as client:
        for ev in due_events:
            body_bytes = ev.model_dump_json().encode("utf-8")
            ts = int(time.time())
            nonce = secrets.token_hex(16)
            sig = hmac_auth.sign(secret, ts, nonce, "POST", raw_target, body_bytes)

            try:
                resp = client.post(
                    target_url,
                    content=body_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "X-Timestamp": str(ts),
                        "X-Nonce": nonce,
                        "X-Signature": sig,
                    },
                )
                if 200 <= resp.status_code < 300:
                    outbox.mark_delivered(conn, ev.seq)
                    delivered += 1
                else:
                    raise RuntimeError(f"webhook HTTP {resp.status_code}")
            except Exception:
                row = conn.execute(
                    "SELECT tries FROM events WHERE seq = ?", (ev.seq,)
                ).fetchone()
                tries = (row["tries"] if row else 0) + 1
                backoff_sec = min(3600, 15 * (2 ** min(tries, 8)))
                next_try = (now_dt + timedelta(seconds=backoff_sec)).isoformat()
                outbox.schedule_retry(conn, ev.seq, next_try)
                failed += 1

    return {"delivered": delivered, "failed": failed}

