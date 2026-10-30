"""Tests for Session/Cookie Crypto, 4-format Cookie Parser, Sheets Sync, and Admin UI."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from admin_ui.app import admin_app, mask_email
from app.api.routes import get_db
from app.db.connection import connect, write_txn
from app.db.migrate import apply_schema
from app.security.session_crypto import (
    SessionCryptoError,
    decrypt_cookies_dict,
    decrypt_storage_state,
    encrypt_storage_state,
)
from app.service.invites import admit
from app.service.stock import pool_available
from sheets.cookie_parser import (
    CookieValidationError,
    compute_cookie_hash,
    parse_canva_cookies,
)
from sheets.sync import (
    hash_member_email,
    import_account_session,
    rotate_account_cookies,
    sync_allowlist_for_team,
    sync_team_metadata_from_sheet,
)

NOW_ISO = datetime.now(timezone.utc).isoformat()


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "sheets_admin.db")
    apply_schema(c)
    yield c
    c.close()


@pytest.fixture
def admin_client(conn):
    def _override_db():
        yield conn

    admin_app.dependency_overrides[get_db] = _override_db
    client = TestClient(admin_app)
    yield client
    admin_app.dependency_overrides.clear()


# --- Cookie Parser (4 formats + domain filter + validation) -----------------


def test_parse_four_cookie_formats_and_filter_domain():
    # 1. Playwright storage_state JSON
    pw_json = json.dumps(
        {
            "cookies": [
                {"name": "CAZ", "value": "caz_val_1", "domain": ".canva.com"},
                {"name": "__cuid", "value": "cuid_val_1", "domain": "www.canva.com"},
                {"name": "NID", "value": "google_cookie", "domain": ".google.com"},
            ]
        }
    )
    ck1 = parse_canva_cookies(pw_json)
    assert ck1 == {"CAZ": "caz_val_1", "__cuid": "cuid_val_1"}

    # 2. Cookie-Editor JSON array
    ce_json = json.dumps(
        [
            {"name": "CAZ", "value": "caz_val_2", "domain": "canva.com"},
            {"name": "__cuid", "value": "cuid_val_2", "domain": ".canva.com"},
            {"name": "other", "value": "skip", "domain": "example.com"},
        ]
    )
    ck2 = parse_canva_cookies(ce_json)
    assert ck2 == {"CAZ": "caz_val_2", "__cuid": "cuid_val_2"}

    # 3. Netscape cookies.txt
    netscape = (
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.canva.com\tTRUE\t/\tTRUE\t1800000000\tCAZ\tcaz_val_3\n"
        ".canva.com\tTRUE\t/\tTRUE\t1800000000\t__cuid\tcuid_val_3\n"
        ".google.com\tTRUE\t/\tTRUE\t1800000000\tSID\tgoogle_sid\n"
    )
    ck3 = parse_canva_cookies(netscape)
    assert ck3 == {"CAZ": "caz_val_3", "__cuid": "cuid_val_3"}

    # 4. Raw Cookie header
    header = "Cookie: CAZ=caz_val_4; __cuid=cuid_val_4; cf_clearance=cf_4"
    ck4 = parse_canva_cookies(header)
    assert ck4["CAZ"] == "caz_val_4"
    assert ck4["__cuid"] == "cuid_val_4"


def test_parse_missing_required_cookies_never_leaks_values():
    secret_val = "SUPER_SECRET_COOKIE_VALUE_DO_NOT_LEAK"
    raw = f"CAU={secret_val}; cf_clearance=123"
    with pytest.raises(CookieValidationError) as exc_info:
        parse_canva_cookies(raw)
    msg = str(exc_info.value)
    assert "CAZ" in msg
    assert "__cuid" in msg
    assert secret_val not in msg


# --- Session Crypto ---------------------------------------------------------


def test_session_crypto_roundtrip():
    plain = '{"cookies":[{"name":"CAZ","value":"secret123"}]}'
    enc = encrypt_storage_state(plain, secret_key="key-A")
    assert "secret123" not in enc
    assert decrypt_storage_state(enc, secret_key="key-A") == plain
    assert decrypt_cookies_dict(enc, secret_key="key-A") == {"CAZ": "secret123"}

    with pytest.raises(SessionCryptoError):
        decrypt_storage_state(enc, secret_key="wrong-key")


# --- Sheets Sync (sheet_cookie_hash vs cookie_hash, team metadata) ----------


def test_sheet_cookie_sync_ignores_db_rotation_and_blank_cells(conn):
    raw_sheet_v1 = "CAZ=caz_v1; __cuid=cuid_v1"
    r1 = import_account_session(
        conn, label="acc1", raw_cookie=raw_sheet_v1, from_sheet=True
    )
    assert r1["action"] == "inserted"
    acc_id = r1["account_id"]

    # Blank cell on Sheet must not overwrite or delete DB session
    r_blank = import_account_session(conn, label="acc1", raw_cookie="   ", from_sheet=True)
    assert r_blank["action"] == "skipped_blank"

    # Worker rotates cookie in DB -> changes cookie_hash, leaves sheet_cookie_hash intact
    new_hash = rotate_account_cookies(
        conn, acc_id, {"CAZ": "caz_rotated", "__cuid": "cuid_v1"}
    )
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
    assert row["cookie_hash"] == new_hash
    assert row["sheet_cookie_hash"] == compute_cookie_hash(raw_sheet_v1)

    # Next Sheet poll still sees raw_sheet_v1 -> must skip, NOT overwrite rotated DB cookie!
    r_same = import_account_session(
        conn, label="acc1", raw_cookie=raw_sheet_v1, from_sheet=True
    )
    assert r_same["action"] == "skipped_unchanged"
    row_after = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
    assert decrypt_cookies_dict(row_after["storage_state"])["CAZ"] == "caz_rotated"

    # Admin updates Sheet with a brand-new cookie -> sheet_cookie_hash differs -> imports!
    raw_sheet_v2 = "CAZ=caz_v2_from_sheet; __cuid=cuid_v1"
    r_updated = import_account_session(
        conn, label="acc1", raw_cookie=raw_sheet_v2, from_sheet=True
    )
    assert r_updated["action"] == "updated"
    row_v2 = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
    assert decrypt_cookies_dict(row_v2["storage_state"])["CAZ"] == "caz_v2_from_sheet"


def test_team_metadata_sync_captures_baseline_and_emits_inventory_changed(conn):
    res = import_account_session(
        conn, label="acc1", raw_cookie="CAZ=1; __cuid=2", from_sheet=True
    )
    acc_id = res["account_id"]
    init_members = [hash_member_email("staff@example.com")]
    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, team_name, pool, capacity_detected, members_count,
                 members_snapshot, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, 'Team A', 'pool_a', 5, 1, ?, 0, 1, 'ok', ?)
            """,
            (acc_id, json.dumps(init_members), NOW_ISO),
        )
        team_id = cur.lastrowid

    # Enable team (0 -> 1) and move pool_a -> pool_b with override=10
    sync_res = sync_team_metadata_from_sheet(
        conn, team_id=team_id, pool="pool_b", sheet_enabled=True, capacity_override=10
    )
    assert sync_res["changed"] is True
    assert sync_res["baseline_captured"] is True
    assert set(sync_res["affected_pools"]) == {"pool_a", "pool_b"}

    team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    assert team["sheet_enabled"] == 1
    assert team["ops_paused"] == 1  # untouched by Sheet sync!
    assert json.loads(team["baseline_members_snapshot"]) == init_members

    # Allowlist sync
    count = sync_allowlist_for_team(
        conn,
        team_id=team_id,
        entries=[{"email": "VIP@example.com", "note": "owner friend", "enabled": True}],
    )
    assert count == 1


# --- Admin UI (:8081) -------------------------------------------------------


def test_admin_ui_ops_pause_and_manual_resolve(admin_client, conn):
    # 1. Import session via Admin UI (write-only)
    resp = admin_client.post(
        "/admin/sessions/import",
        json={
            "label": "admin_acc",
            "raw_cookie": "CAZ=secret_caz; __cuid=cuid_123",
            "owner_email": "owner@canva.com",
        },
    )
    assert resp.status_code == 200
    acc_id = resp.json()["account_id"]

    # Verify GET /admin/sessions never exposes storage_state or secret_caz
    sess_resp = admin_client.get("/admin/sessions")
    assert sess_resp.status_code == 200
    assert "secret_caz" not in sess_resp.text
    assert "storage_state" not in sess_resp.text

    # Seed an enabled team for this account
    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, team_name, pool, capacity_detected, sheet_enabled,
                 ops_paused, health, profile_synced_at)
            VALUES (?, 'Design Team', 'canva_default', 5, 1, 0, 'ok', ?)
            """,
            (acc_id, NOW_ISO),
        )
        team_id = cur.lastrowid

    avail, _ = pool_available(conn, "canva_default")
    assert avail == 5

    # 2. Emergency ops_pause toggle from Admin UI -> stock drops to 0 immediately
    pause_resp = admin_client.post(
        f"/admin/teams/{team_id}/ops-pause",
        json={"ops_paused": True, "reason": "suspected cookie leak"},
    )
    assert pause_resp.status_code == 200
    avail_after, _ = pool_available(conn, "canva_default")
    assert avail_after == 0

    # Unpause -> stock restored to 5
    admin_client.post(
        f"/admin/teams/{team_id}/ops-pause",
        json={"ops_paused": False, "reason": "verified safe"},
    )
    assert pool_available(conn, "canva_default")[0] == 5

    # 3. Admit an order, check masked email in /admin/invites, and manual resolve
    admit(conn, order_code="ORD-ADMIN", email="customer@example.com", attempt=1, pool="canva_default")
    inv_list = admin_client.get("/admin/invites").json()["invites"]
    assert inv_list[0]["email_masked"] == mask_email("customer@example.com")
    assert "customer@example.com" not in json.dumps(inv_list)

    resolve_resp = admin_client.post(
        "/admin/invites/ORD-ADMIN/resolve",
        json={"resolution": "joined", "note": "verified screenshot"},
    )
    assert resolve_resp.status_code == 200
    assert resolve_resp.json()["status"] == "joined"



def test_admin_ui_cookie_import_form_minimal(admin_client, conn):
    # Test importing with only Brand ID and raw cookie (no label, no owner_email, no pool)
    resp = admin_client.post(
        "/admin/sessions/import-form",
        data={
            "external_team_id": "TEST_BRAND_99",
            "raw_cookie": "CAZ=secret_caz_99; __cuid=cuid_99",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["external_team_id"] == "TEST_BRAND_99"

    # Verify team created with default pool
    t = conn.execute("SELECT * FROM teams WHERE external_team_id = 'TEST_BRAND_99'").fetchone()
    assert t is not None
    assert t["pool"] == "canva_default"
    assert t["team_name"] == "team_TEST_BRAND_99"

    # Test importing with ONLY raw cookie containing CB (brand detected automatically)
    resp2 = admin_client.post(
        "/admin/sessions/import-form",
        data={
            "raw_cookie": "CAZ=secret_caz_100; __cuid=cuid_100; CB=DETECTED_BRAND_100",
        },
    )
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["status"] == "ok"
    assert data2["external_team_id"] == "DETECTED_BRAND_100"

    t2 = conn.execute("SELECT * FROM teams WHERE external_team_id = 'DETECTED_BRAND_100'").fetchone()
    assert t2 is not None
    assert t2["pool"] == "canva_default"
