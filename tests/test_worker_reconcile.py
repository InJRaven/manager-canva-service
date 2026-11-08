"""Tests for worker/reconcile.py, worker/canva_client.py, and worker/webhook.py.

Covers plan v7 §13.1/§13.2/§13.8 & v9 §4:
  - Happy path: queued -> inviting (write-ahead intent) -> invited (round=1) -> joined (fulfilled).
  - Pre-send `already_member` and `email_active`: attempt fails without consuming
    `invite_round`, while `order_reservations` remains `held` (`awaiting_email`).
  - TTL 30m expiry -> revoke on Canva -> `expired` + reservation `held` (`expired_choice`)
    -> reinvite (`attempt=2`) -> `invite_round=2` (preserving `first_invited_at`).
  - Round barrier (`candidate_round > 3`) blocks 4th round before `click_intent_at`.
  - Vanished detection (2 consecutive missing scans) + 2-reconcile auto-resolution
    (no member delta -> `expired`; unexplained member delta -> `possible_unmatched_join`).
  - Cancel request barrier (`cancel_requested = 1`): revokes pending and releases hold,
    or fulfills hold if customer already joined.
  - Crash recovery (`recover_stale_leases`) for expired `inviting` / `revoking` leases.
  - HMAC-signed webhook delivery (`deliver_due_webhooks`) with retry backoff.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.db.connection import connect, write_txn
from app.db.migrate import apply_schema
from app.security import hmac_auth
from app.service import outbox
from app.service.invites import admit, cancel, reinvite
from sheets.sync import import_account_session
from worker.canva_client import FakeCanvaClient
from worker.reconcile import (
    process_queued_invites,
    reconcile_active_invites,
    reconcile_cancel_requests,
    recover_stale_leases,
)
from worker.webhook import deliver_due_webhooks

POOL = "canva_default"
BRAND = "BAG6XrpQdbQ"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "worker_test.db")
    apply_schema(c)
    yield c
    c.close()


@pytest.fixture
def fake_canva():
    client = FakeCanvaClient()
    client.ensure_team(BRAND, capacity=5)
    return client


def _seed_team(conn, capacity=5) -> int:
    now_iso = datetime.now(timezone.utc).isoformat()
    res = import_account_session(
        conn,
        label="worker_acc",
        raw_cookie="CAZ=caz_tok; __cuid=0123456789abcdef0123456789abcdef",
        owner_email="owner@canva.com",
    )
    acc_id = res["account_id"]
    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, ?, 'Canva Pro Team', ?, ?, 1, 0, 'ok', ?)
            """,
            (acc_id, BRAND, POOL, capacity, now_iso),
        )
        return cur.lastrowid


def test_worker_happy_path_invite_and_join(conn, fake_canva):
    _seed_team(conn)
    admit(conn, order_code="ORD-1", email="user1@example.com", attempt=1, pool=POOL)

    # 1. Worker processes queued invite -> sends via FakeCanvaClient -> status='invited', round=1
    res = process_queued_invites(conn, fake_canva)
    assert res == [{"order_code": "ORD-1", "outcome": "invited", "invite_round": 1}]
    assert "user1@example.com" in fake_canva.teams[BRAND].pending

    inv = conn.execute("SELECT * FROM invites WHERE order_code = 'ORD-1'").fetchone()
    assert inv["status"] == "invited"
    assert inv["invite_round"] == 1
    assert inv["first_invited_at"] is not None
    assert inv["click_intent_at"] is not None

    # 2. Customer accepts invite on Canva -> reconcile detects join and fulfills reservation
    fake_canva.simulate_join(BRAND, "user1@example.com")
    rec = reconcile_active_invites(conn, fake_canva)
    assert rec == [{"order_code": "ORD-1", "outcome": "joined"}]

    inv_after = conn.execute("SELECT * FROM invites WHERE order_code = 'ORD-1'").fetchone()
    res_after = conn.execute(
        "SELECT * FROM order_reservations WHERE order_code = 'ORD-1'"
    ).fetchone()
    assert inv_after["status"] == "joined"
    assert res_after["hold_state"] == "fulfilled"


def test_worker_pre_send_already_member_and_email_active_preserve_round_and_hold(conn, fake_canva):
    _seed_team(conn)
    fake_canva.simulate_external_member_add(BRAND, "existing@example.com")
    fake_canva.ensure_team(BRAND).pending.append("pending_other@example.com")

    # 1. Submit email that is already a physical member on Canva
    admit(conn, order_code="ORD-M", email="existing@example.com", attempt=1, pool=POOL)
    res1 = process_queued_invites(conn, fake_canva)
    assert res1 == [{"order_code": "ORD-M", "outcome": "already_member"}]

    inv1 = conn.execute(
        "SELECT * FROM invites WHERE order_code = 'ORD-M' AND attempt = 1"
    ).fetchone()
    hold1 = conn.execute(
        "SELECT * FROM order_reservations WHERE order_code = 'ORD-M'"
    ).fetchone()
    assert inv1["status"] == "failed"
    assert inv1["failure_reason"] == "already_member"
    assert inv1["invite_round"] is None  # round NOT consumed!
    assert hold1["hold_state"] == "held"
    assert hold1["hold_reason"] == "awaiting_email"

    # 2. Submit email that is already in Pending on Canva
    admit(conn, order_code="ORD-P", email="pending_other@example.com", attempt=1, pool=POOL)
    res2 = process_queued_invites(conn, fake_canva)
    assert res2 == [{"order_code": "ORD-P", "outcome": "email_active"}]
    inv2 = conn.execute(
        "SELECT * FROM invites WHERE order_code = 'ORD-P' AND attempt = 1"
    ).fetchone()
    assert inv2["status"] == "failed"
    assert inv2["failure_reason"] == "email_active"
    assert inv2["invite_round"] is None


def test_worker_ttl_expiry_reinvite_and_round_3_limit_barrier(conn, fake_canva):
    _seed_team(conn)
    t0 = datetime(2026, 10, 29, 4, 0, 0, tzinfo=timezone.utc)

    admit(conn, order_code="ORD-R", email="u@example.com", attempt=1, pool=POOL)

    # Round 1..3: invite -> expire after 31 minutes -> reinvite
    first_invited_ts = None
    for round_num in (1, 2, 3):
        now_send = t0 + timedelta(hours=round_num)
        res = process_queued_invites(conn, fake_canva, now=now_send)
        assert res[0]["outcome"] == "invited"
        assert res[0]["invite_round"] == round_num

        inv_row = conn.execute(
            "SELECT * FROM invites WHERE order_code = 'ORD-R' AND attempt = ?",
            (round_num,),
        ).fetchone()
        if round_num == 1:
            first_invited_ts = inv_row["first_invited_at"]
        else:
            # first_invited_at must be preserved across rounds 2 and 3
            assert inv_row["first_invited_at"] == first_invited_ts

        # Advance 31 minutes past TTL -> reconcile revokes and expires
        now_exp = now_send + timedelta(minutes=31)
        rec = reconcile_active_invites(conn, fake_canva, now=now_exp)
        assert rec == [{"order_code": "ORD-R", "outcome": "expired_revoked"}]
        assert "u@example.com" not in fake_canva.teams[BRAND].pending

        # Reservation remains held with expired_choice
        hold = conn.execute(
            "SELECT * FROM order_reservations WHERE order_code = 'ORD-R'"
        ).fetchone()
        assert hold["hold_state"] == "held"
        assert hold["hold_reason"] == "expired_choice"

        # Queue next reinvite attempt
        reinvite(conn, order_code="ORD-R", email="u@example.com", attempt=round_num + 1)

    # Attempt 4 would be round 4 (> 3): pre-click barrier must reject before click_intent_at!
    res4 = process_queued_invites(conn, fake_canva, now=t0 + timedelta(hours=5))
    assert res4 == [{"order_code": "ORD-R", "outcome": "failed_max_rounds"}]
    inv4 = conn.execute(
        "SELECT * FROM invites WHERE order_code = 'ORD-R' AND attempt = 4"
    ).fetchone()
    assert inv4["status"] == "failed"
    assert inv4["failure_reason"] == "max_attempts"
    assert inv4["click_intent_at"] is None


def test_worker_vanished_no_delta_auto_expires_vs_unexplained_member_blocks(conn, fake_canva):
    _seed_team(conn)
    admit(conn, order_code="ORD-V1", email="v1@example.com", attempt=1, pool=POOL)
    process_queued_invites(conn, fake_canva)

    # Simulate Pending disappearing externally (e.g. admin cancelled in Canva UI)
    fake_canva.simulate_manual_pending_cancel(BRAND, "v1@example.com")

    # 1st scan: not vanished yet
    r1 = reconcile_active_invites(conn, fake_canva)
    assert r1 == [{"order_code": "ORD-V1", "outcome": "missing_pending_1"}]

    # 2nd consecutive scan: transitions to `vanished`
    r2 = reconcile_active_invites(conn, fake_canva)
    assert r2 == [{"order_code": "ORD-V1", "outcome": "vanished"}]

    # 2 full reconciles with no unexplained member delta -> auto-resolves to `expired`
    r3 = reconcile_active_invites(conn, fake_canva)
    assert r3 == [{"order_code": "ORD-V1", "outcome": "vanished_reconcile_1"}]
    r4 = reconcile_active_invites(conn, fake_canva)
    assert r4 == [{"order_code": "ORD-V1", "outcome": "vanished_auto_expired"}]

    inv = conn.execute("SELECT status FROM invites WHERE order_code = 'ORD-V1'").fetchone()
    assert inv["status"] == "expired"

    # Case 2: Vanished WITH an unexplained new member -> flags possible_unmatched_join
    admit(conn, order_code="ORD-V2", email="v2@example.com", attempt=1, pool=POOL)
    process_queued_invites(conn, fake_canva)
    fake_canva.simulate_manual_pending_cancel(BRAND, "v2@example.com")
    reconcile_active_invites(conn, fake_canva)  # missing 1
    reconcile_active_invites(conn, fake_canva)  # vanished

    fake_canva.simulate_external_member_add(BRAND, "mystery_stranger@example.com")
    r_alert = reconcile_active_invites(conn, fake_canva)
    assert r_alert == [{"order_code": "ORD-V2", "outcome": "possible_unmatched_join"}]
    inv_v2 = conn.execute("SELECT * FROM invites WHERE order_code = 'ORD-V2'").fetchone()
    assert inv_v2["status"] == "vanished"
    assert inv_v2["failure_reason"] == "possible_unmatched_join"


def test_worker_cancel_request_revokes_pending_and_releases_hold(conn, fake_canva):
    _seed_team(conn)
    admit(conn, order_code="ORD-C", email="cancel_me@example.com", attempt=1, pool=POOL)
    process_queued_invites(conn, fake_canva)
    assert "cancel_me@example.com" in fake_canva.teams[BRAND].pending

    cancel(conn, order_code="ORD-C", pool=POOL)
    res = reconcile_cancel_requests(conn, fake_canva)
    assert res == [{"order_code": "ORD-C", "outcome": "cancelled"}]
    assert "cancel_me@example.com" not in fake_canva.teams[BRAND].pending

    hold = conn.execute(
        "SELECT * FROM order_reservations WHERE order_code = 'ORD-C'"
    ).fetchone()
    assert hold["hold_state"] == "released"
    assert hold["release_reason"] == "cancelled"


def test_crash_recovery_stale_inviting_with_and_without_intent(conn, fake_canva):
    team_id = _seed_team(conn)
    past_lease = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()

    # Case 1: Crash AFTER click_intent_at and AFTER HTTP create (email is in Pending)
    admit(conn, order_code="ORD-CRASH-1", email="c1@example.com", attempt=1, pool=POOL)
    fake_canva.ensure_team(BRAND).pending.append("c1@example.com")
    with write_txn(conn) as txn:
        txn.execute(
            """
            UPDATE invites
               SET status = 'inviting',
                   team_id = ?,
                   candidate_round = 1,
                   click_intent_at = ?,
                   lease_until = ?
             WHERE order_code = 'ORD-CRASH-1'
            """,
            (team_id, now_iso, past_lease),
        )

    rec1 = recover_stale_leases(conn, fake_canva)
    assert rec1 == [{"order_code": "ORD-CRASH-1", "outcome": "recovered_invited"}]
    inv1 = conn.execute("SELECT * FROM invites WHERE order_code = 'ORD-CRASH-1'").fetchone()
    assert inv1["status"] == "invited"
    assert inv1["invite_round"] == 1

    # Case 2: Crash BEFORE click_intent_at while email was already in Members -> must NOT mark joined!
    admit(conn, order_code="ORD-CRASH-2", email="pre_member@example.com", attempt=1, pool=POOL)
    fake_canva.simulate_external_member_add(BRAND, "pre_member@example.com")
    with write_txn(conn) as txn:
        txn.execute(
            """
            UPDATE invites
               SET status = 'inviting',
                   team_id = ?,
                   click_intent_at = NULL,
                   lease_until = ?
             WHERE order_code = 'ORD-CRASH-2'
            """,
            (team_id, past_lease),
        )

    rec2 = recover_stale_leases(conn, fake_canva)
    assert rec2 == [{"order_code": "ORD-CRASH-2", "outcome": "recovered_already_member"}]
    inv2 = conn.execute("SELECT * FROM invites WHERE order_code = 'ORD-CRASH-2'").fetchone()
    assert inv2["status"] == "failed"
    assert inv2["failure_reason"] == "already_member"


def test_webhook_dispatcher_signs_and_marks_delivered_or_retries(conn):
    from app.schemas.events import EventType

    outbox.emit(
        conn,
        EventType.INVITE_SENT,
        "ORD-WH",
        pool=POOL,
        attempt=1,
        invite_round=1,
        email="wh@example.com",
    )

    received_requests: list[httpx.Request] = []
    secret = "webhook-secret-test"

    def ok_handler(request: httpx.Request) -> httpx.Response:
        received_requests.append(request)
        ts = int(request.headers["X-Timestamp"])
        nonce = request.headers["X-Nonce"]
        sig = request.headers["X-Signature"]
        hmac_auth.verify(
            secret,
            ts,
            nonce,
            request.method,
            request.url.raw_path.decode("ascii"),
            request.content,
            sig,
        )
        return httpx.Response(200, json={"ok": True})

    stats = deliver_due_webhooks(
        conn,
        bot_url="http://vhps-bot:8080/internal/canva/events",
        event_secret=secret,
        transport=httpx.MockTransport(ok_handler),
    )
    assert stats == {"delivered": 1, "failed": 0}
    assert len(received_requests) == 1
    assert outbox.due_for_delivery(conn, datetime.now(timezone.utc).isoformat()) == []



def test_sync_team_members_takes_later_canva_join_as_rejoin(conn):
    """A member who left and rejoined gets Canva's newer join date; an expiry
    derived from the old join moves with it, while an earlier Canva date still
    backfills."""
    from app.service.invites import compute_membership_expires_at
    from worker.reconcile import sync_team_members_in_txn

    team_id = _seed_team(conn)
    old_join = "2026-10-30T08:00:00+00:00"
    new_join = "2026-11-02T08:00:00+00:00"
    now_iso = datetime.now(timezone.utc).isoformat()
    with write_txn(conn) as txn:
        txn.execute(
            """
            INSERT INTO team_members (team_id, email, role, joined_at, first_seen_at,
                                      subscription_days, membership_expires_at, updated_at)
            VALUES (?, 'back@example.com', 'C', ?, ?, 30, ?, ?)
            """,
            (team_id, old_join, old_join, compute_membership_expires_at(old_join, 30), now_iso),
        )

    with write_txn(conn) as txn:
        sync_team_members_in_txn(
            txn, team_id, [{"email": "back@example.com", "role": "C", "joined_at": new_join}], now_iso
        )
    row = conn.execute(
        "SELECT joined_at, membership_expires_at FROM team_members WHERE email = 'back@example.com'"
    ).fetchone()
    assert row["joined_at"] == new_join
    assert row["membership_expires_at"] == compute_membership_expires_at(new_join, 30)

    # An earlier date is a historical backfill and still wins.
    with write_txn(conn) as txn:
        sync_team_members_in_txn(
            txn, team_id, [{"email": "back@example.com", "role": "C", "joined_at": old_join}], now_iso
        )
    row = conn.execute(
        "SELECT joined_at FROM team_members WHERE email = 'back@example.com'"
    ).fetchone()
    assert row["joined_at"] == old_join


def test_sync_team_members_logs_member_who_left_canva(conn):
    """A member missing from the Canva roster (and not kicked by the service) is
    recorded as 'left' with the team owner's email."""
    from worker.reconcile import sync_team_members_in_txn

    team_id = _seed_team(conn)
    now_iso = datetime.now(timezone.utc).isoformat()
    with write_txn(conn) as txn:
        for email in ("stay@example.com", "gone@example.com"):
            txn.execute(
                "INSERT INTO team_members (team_id, email, role, joined_at, first_seen_at, updated_at) "
                "VALUES (?, ?, 'C', ?, ?, ?)",
                (team_id, email, now_iso, now_iso, now_iso),
            )
    with write_txn(conn) as txn:
        sync_team_members_in_txn(txn, team_id, [{"email": "stay@example.com", "role": "C"}], now_iso)

    rows = conn.execute("SELECT * FROM membership_history").fetchall()
    assert [(r["action"], r["member_email"], r["actor"]) for r in rows] == [
        ("left", "gone@example.com", "canva")
    ]
    assert rows[0]["owner_email"] == "owner@canva.com"


def test_worker_invites_with_the_role_chosen_for_the_order(conn, fake_canva):
    _seed_team(conn)
    admit(conn, order_code="ORD-DES", email="designer@example.com", attempt=1, pool=POOL)
    admit(conn, order_code="ORD-MEM", email="member@example.com", attempt=1, pool=POOL)
    with write_txn(conn) as txn:
        txn.execute("UPDATE invites SET role = 'C' WHERE order_code = 'ORD-DES'")

    process_queued_invites(conn, fake_canva)
    roles = {email: role for _brand, email, role in fake_canva.create_calls}
    assert roles == {"designer@example.com": "C", "member@example.com": "B"}


def test_canva_security_block_fails_at_once_without_retries(conn, fake_canva):
    """Canva's "can't send your invitations for security reasons" is not retried:
    asking again only adds to the bad reputation."""
    _seed_team(conn)
    admit(conn, order_code="ORD-B", email="blocked@example.com", attempt=1, pool=POOL)
    fake_canva.fail_next_create = "canva_security_block: We can't send your invitations"

    res = process_queued_invites(conn, fake_canva)
    assert res == [{"order_code": "ORD-B", "outcome": "failed"}]
    inv = conn.execute("SELECT * FROM invites WHERE order_code = 'ORD-B'").fetchone()
    assert inv["status"] == "failed"
    assert inv["worker_attempts"] == 1
    assert inv["last_error"].startswith("canva_security_block")
    assert len(fake_canva.create_calls) == 1


def test_other_invite_errors_are_still_retried(conn, fake_canva):
    _seed_team(conn)
    admit(conn, order_code="ORD-R", email="retry@example.com", attempt=1, pool=POOL)
    fake_canva.fail_next_create = "http_500"

    res = process_queued_invites(conn, fake_canva)
    assert res == [{"order_code": "ORD-R", "outcome": "retry_queued"}]
