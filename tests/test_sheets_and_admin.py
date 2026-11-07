"""Tests for Session/Cookie Crypto, 4-format Cookie Parser, Sheets Sync, and Headless Management API (/v1)."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.routes import get_db
from app.db.connection import connect, write_txn
from app.db.migrate import apply_schema
from app.main import app
from app.security.session_crypto import (
    SessionCryptoError,
    decrypt_cookies_dict,
    decrypt_storage_state,
    encrypt_storage_state,
)
from app.service.invites import admit
from app.service.stock import pool_available
from app.service import teams as teams_service
from app.service.teams import _scan_and_cache_team, mask_email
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
TEST_API_HEADERS = {"X-API-Key": "test-secret-do-not-use-in-prod"}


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

    app.dependency_overrides[get_db] = _override_db
    client = TestClient(app, headers=TEST_API_HEADERS)
    yield client
    app.dependency_overrides.clear()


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


# --- Headless Management API (/v1) ------------------------------------------


def test_admin_ui_ops_pause_and_manual_resolve(admin_client, conn):
    # 1. Import session via /v1/sessions/import (write-only)
    resp = admin_client.post(
        "/v1/sessions/import",
        json={
            "label": "admin_acc",
            "raw_cookie": "CAZ=secret_caz; __cuid=cuid_123",
            "owner_email": "owner@canva.com",
        },
    )
    assert resp.status_code == 200
    acc_id = resp.json()["account_id"]

    # Verify GET /v1/sessions never exposes storage_state or secret_caz
    sess_resp = admin_client.get("/v1/sessions")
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

    # 2. Emergency ops_pause toggle from /v1/teams/{team_id}/ops-pause -> stock drops to 0 immediately
    pause_resp = admin_client.post(
        f"/v1/teams/{team_id}/ops-pause",
        json={"ops_paused": True, "reason": "suspected cookie leak"},
    )
    assert pause_resp.status_code == 200
    avail_after, _ = pool_available(conn, "canva_default")
    assert avail_after == 0

    # Unpause -> stock restored to 5
    admin_client.post(
        f"/v1/teams/{team_id}/ops-pause",
        json={"ops_paused": False, "reason": "verified safe"},
    )
    assert pool_available(conn, "canva_default")[0] == 5

    # 3. Admit an order, check masked email in /v1/invites, and manual resolve
    admit(conn, order_code="ORD-ADMIN", email="customer@example.com", attempt=1, pool="canva_default")
    inv_list = admin_client.get("/v1/invites").json()["invites"]
    assert inv_list[0]["email_masked"] == mask_email("customer@example.com")
    assert "customer@example.com" not in json.dumps(inv_list)

    resolve_resp = admin_client.post(
        "/v1/invites/ORD-ADMIN/resolve",
        json={"resolution": "joined", "note": "verified screenshot"},
    )
    assert resolve_resp.status_code == 200
    assert resolve_resp.json()["status"] == "joined"


def test_admin_ui_cookie_import_form_minimal(admin_client, conn):
    # Test importing with only Brand ID and raw cookie (no label, no owner_email, no pool)
    resp = admin_client.post(
        "/v1/sessions/import-form",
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
        "/v1/sessions/import-form",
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


def test_canva_membership_events_and_auto_join_date_backfill(conn, monkeypatch):
    """Verify `findbrandmembershipevents` (`GET /_ajax/profile/memberships/events`)
    parses historical `ADD` `changeDate` timestamps and automatically backfills
    `joined_at` (clearing `is_initial = 0`) for all old and new team members.
    """
    import invite_lib

    res = import_account_session(
        conn,
        label="owner_acc",
        raw_cookie="CAZ=caz_1; __cuid=cuid_1",
        owner_email="owner@example.com",
        from_sheet=False,
    )
    acc_id = res["account_id"]

    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 sheet_enabled, ops_paused, health)
            VALUES (?, 'B_TEST_BRAND', 'Test Brand', 'canva_default', 50, 1, 0, 'ok')
            """,
            (acc_id,),
        )
        team_id = cur.lastrowid

        # Pre-seed an old member that was previously marked `is_initial = 1` with `joined_at = NULL`
        txn.execute(
            """
            INSERT INTO team_members
                (team_id, email, user_id, display_name, role, joined_at, first_seen_at, is_initial, updated_at)
            VALUES (?, 'oldmember@example.com', 'U_OLD_00001', 'Old Member', 'B', NULL, ?, 1, ?)
            """,
            (team_id, NOW_ISO, NOW_ISO),
        )

    class _FakeResp:
        def __init__(self, payload: dict, status_code: int = 200) -> None:
            self.status_code = status_code
            self.text = ")]}'\n" + json.dumps(payload)

    def _fake_http(method, path, brand, cookies, *, canva_request, data=None, params=None):
        if canva_request == "getbrandapi":
            return _FakeResp(
                {
                    "brand": {
                        "id": brand,
                        "displayName": "VHPS Pro Team",
                        "creationDate": 1704067200000,  # 2024-01-01T00:00:00+00:00
                        "settings": {"R": 100},
                        "memberCount": 3,
                    }
                }
            )
        if canva_request == "findbrandmembersv2":
            return _FakeResp(
                {
                    "members": [
                        {
                            "user": {"id": "U_OWN_00001", "displayName": "Team Owner"},
                            "email": "owner@example.com",
                            "role": "A",
                        },
                        {
                            "user": {"id": "U_OLD_00001", "displayName": "Old Member"},
                            "email": "oldmember@example.com",
                            "role": "B",
                        },
                        {
                            "user": {"id": "U_REJ_00002", "displayName": "Rejoined Member"},
                            "email": "rejoined@example.com",
                            "role": "B",
                        },
                    ]
                }
            )
        if canva_request == "findbrandmembershipevents":
            return _FakeResp(
                {
                    "events": [
                        # Old member joined on 2025-05-10T12:00:00Z (named protobuf keys)
                        {
                            "id": 101,
                            "brand": brand,
                            "user": "U_OLD_00001",
                            "type": "ADD",
                            "changeDate": 1746878400000,
                        },
                        # Rejoined member: earlier ADD, then REMOVE, then newer ADD (shortened keys)
                        {
                            "A": brand,
                            "B": "U_REJ_00002",
                            "C": "ADD",
                            "D": 1740000000000,
                            "E": 201,
                        },
                        {
                            "A": brand,
                            "B": "U_REJ_00002",
                            "C": "REMOVE",
                            "D": 1745000000000,
                            "E": 202,
                        },
                        {
                            "A": brand,
                            "B": "U_REJ_00002",
                            "C": "B",  # shortened enum for ADD
                            "D": 1750000000000,
                            "E": 203,
                        },
                    ]
                }
            )
        if canva_request == "findbrandinvitationsv2":
            return _FakeResp({"A": []})
        raise AssertionError(f"Unexpected canva_request: {canva_request}")

    monkeypatch.setattr(invite_lib, "_http", _fake_http)

    team_row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    roster = _scan_and_cache_team(conn, team_row)

    by_email = {m["email"]: m for m in roster["members"]}
    assert by_email["oldmember@example.com"]["joined_at"] == "2025-05-10T12:00:00+00:00"
    assert by_email["oldmember@example.com"]["is_initial"] == 0

    # Latest ADD event (1750000000000 -> 2025-06-15T15:06:40+00:00) wins over older ADD
    assert by_email["rejoined@example.com"]["joined_at"] == "2025-06-15T15:06:40+00:00"
    assert by_email["rejoined@example.com"]["is_initial"] == 0

    # Owner without explicit ADD event falls back to brand creationDate (2024-01-01T00:00:00+00:00)
    assert by_email["owner@example.com"]["joined_at"] == "2024-01-01T00:00:00+00:00"
    assert by_email["owner@example.com"]["is_initial"] == 0

    # Verify DB persistence in team_members
    db_rows = {
        r["email"]: dict(r)
        for r in conn.execute("SELECT * FROM team_members WHERE team_id = ?", (team_id,)).fetchall()
    }
    assert db_rows["oldmember@example.com"]["joined_at"] == "2025-05-10T12:00:00+00:00"
    assert db_rows["oldmember@example.com"]["is_initial"] == 0
    assert db_rows["rejoined@example.com"]["joined_at"] == "2025-06-15T15:06:40+00:00"
    assert db_rows["owner@example.com"]["joined_at"] == "2024-01-01T00:00:00+00:00"


def test_canva_pro_team_403_events_fallback_to_self_and_branduserreport(conn, monkeypatch):
    """Verify that on standard Canva Pro teams where `GET /_ajax/profile/memberships/events?brand=...`
    returns HTTP 403, `member_join_dates` automatically falls back to:
      1. `GET /_ajax/profile/memberships/events?user={self_uid}` (without `brand` param) for the logged-in user, and
      2. `GET /_ajax/brandreport/v2/branduserreport` (`getuserreportv2`, field `E` / `Pbk`) for existing members,
      3. `brand.creationDate` for the team owner when earlier than their last-active timestamp.
    """
    import invite_lib

    res = import_account_session(
        conn,
        label="pro_admin_acc",
        raw_cookie="CAZ=caz_pro; __cuid=cuid_pro; CAU=U_ADMIN_SELF",
        owner_email="admin@example.com",
        from_sheet=False,
    )
    acc_id = res["account_id"]

    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 sheet_enabled, ops_paused, health)
            VALUES (?, 'B_PRO_403_BRAND', 'Pro Team 403', 'canva_default', 50, 1, 0, 'ok')
            """,
            (acc_id,),
        )
        team_id = cur.lastrowid

    class _FakeResp:
        def __init__(self, payload: dict, status_code: int = 200) -> None:
            self.status_code = status_code
            self.text = ")]}'\n" + json.dumps(payload)

    def _fake_http(method, path, brand, cookies, *, canva_request, data=None, params=None):
        if canva_request == "getbrandapi":
            return _FakeResp(
                {
                    "brand": {
                        "id": brand,
                        "displayName": "Pro Team 403",
                        "creationDate": 1704067200000,  # 2024-01-01T00:00:00+00:00
                        "settings": {"R": 50},
                        "memberCount": 3,
                    }
                }
            )
        if canva_request == "findbrandmembersv2":
            return _FakeResp(
                {
                    "members": [
                        {
                            "user": {"id": "U_OWNER_01", "displayName": "Original Owner"},
                            "email": "owner@example.com",
                            "role": "A",
                        },
                        {
                            "user": {"id": "U_ADMIN_SELF", "displayName": "Admin Self"},
                            "email": "admin@example.com",
                            "role": "ADMIN",
                        },
                        {
                            "user": {"id": "U_OLD_PRO_02", "displayName": "Old Pro Member"},
                            "email": "oldpro@example.com",
                            "role": "B",
                        },
                    ]
                }
            )
        if canva_request == "findbrandmembershipevents":
            # Standard Canva Pro behavior: 403 if `brand` param is passed, 200 if only `user=self_uid`
            if isinstance(params, dict) and "brand" in params:
                return _FakeResp({"statusCode": 403, "error": "forbidden"}, status_code=403)
            if isinstance(params, dict) and params.get("user") == "U_ADMIN_SELF":
                return _FakeResp(
                    {
                        "events": [
                            {
                                "id": 9001,
                                "brand": brand,
                                "user": "U_ADMIN_SELF",
                                "type": "ADD",
                                "changeDate": 1741790075000,  # 2025-03-12T14:34:35+00:00
                            }
                        ]
                    }
                )
            return _FakeResp({"statusCode": 403, "error": "forbidden"}, status_code=403)
        if canva_request == "getminimumdatev2":
            return _FakeResp({"A": brand, "B": 1704067200000})
        if canva_request == "getuserreportv2":
            return _FakeResp(
                {
                    "A": [
                        {
                            "A": "U_OWNER_01",
                            "B": "Original Owner",
                            "C": "OWNER",
                            "D": "owner@example.com",
                            "E": 1760000000000,  # newer activity date than creationDate
                        },
                        {
                            "A": "U_OLD_PRO_02",
                            "B": "Old Pro Member",
                            "C": "MEMBER",
                            "D": "oldpro@example.com",
                            "E": 1743384720000,  # 2025-03-31T01:32:00+00:00
                        },
                    ]
                }
            )
        if canva_request == "findbrandinvitationsv2":
            return _FakeResp({"A": []})
        raise AssertionError(f"Unexpected canva_request: {canva_request}")

    monkeypatch.setattr(invite_lib, "_http", _fake_http)

    team_row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    roster = _scan_and_cache_team(conn, team_row)

    by_email = {m["email"]: m for m in roster["members"]}
    # Owner gets brand creationDate (earlier than last-active timestamp in branduserreport)
    assert by_email["owner@example.com"]["joined_at"] == "2024-01-01T00:00:00+00:00"
    assert by_email["owner@example.com"]["is_initial"] == 0
    # Logged-in admin gets exact ADD event changeDate from `?user=U_ADMIN_SELF`
    assert by_email["admin@example.com"]["joined_at"] == "2025-03-12T14:34:35+00:00"
    assert by_email["admin@example.com"]["is_initial"] == 0
    # `branduserreport` is LAST ACTIVE, not a join date: it is stored separately and
    # the member keeps the date we first saw them.
    assert by_email["oldpro@example.com"]["last_active_at"] == "2025-03-31T01:32:00+00:00"
    assert by_email["oldpro@example.com"]["joined_at"] != "2025-03-31T01:32:00+00:00"


def test_admin_remove_team_member_and_sync_state(conn, admin_client, monkeypatch):
    """Verify `POST /v1/teams/{team_id}/members/remove` calls Canva's
    `updatebrandmembers` (`POST /_ajax/profile/brands/members` with `{"brand": ..., "remove": [uid]}`),
    removes the member from `team_members`, cancels the matching `joined` invite,
    releases the `order_reservations` hold, and records an `audit` log.
    """
    import invite_lib

    res = import_account_session(
        conn,
        label="owner_acc_rem",
        raw_cookie="CAZ=caz_1; __cuid=cuid_1",
        owner_email="owner@example.com",
        from_sheet=False,
    )
    acc_id = res["account_id"]

    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 members_count, pending_count, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, 'B_REM_BRAND', 'Remove Test Brand', 'canva_default', 10, 2, 0, 1, 0, 'ok', ?)
            """,
            (acc_id, NOW_ISO),
        )
        team_id = cur.lastrowid

        txn.execute(
            """
            INSERT INTO order_reservations
                (order_code, pool, team_id, hold_state, hold_reason, service_accepted_at, accepted_revision, fulfilled_at)
            VALUES ('ORD-REM-1', 'canva_default', ?, 'fulfilled', 'active', ?, 1, ?)
            """,
            (team_id, NOW_ISO, NOW_ISO),
        )
        txn.execute(
            """
            INSERT INTO invites
                (order_code, attempt, invite_round, email, pool, team_id, status, joined_at)
            VALUES ('ORD-REM-1', 1, 1, 'target@example.com', 'canva_default', ?, 'joined', ?)
            """,
            (team_id, NOW_ISO),
        )

    live_members = [
        {
            "user": {"id": "U_OWN_00001", "displayName": "Team Owner"},
            "email": "owner@example.com",
            "role": "A",
        },
        {
            "user": {"id": "U_TGT_99999", "displayName": "Target Member"},
            "email": "target@example.com",
            "role": "B",
        },
    ]
    recorded_update_calls: list[dict] = []

    class _FakeResp:
        def __init__(self, payload: dict, status_code: int = 200) -> None:
            self.status_code = status_code
            self.text = ")]}'\n" + json.dumps(payload)

    def _fake_http(method, path, brand, cookies, *, canva_request, data=None, params=None):
        if canva_request == "getbrandapi":
            return _FakeResp(
                {
                    "brand": {
                        "id": brand,
                        "displayName": "Remove Test Brand",
                        "creationDate": 1704067200000,
                        "settings": {"R": 10},
                        "memberCount": len(live_members),
                    }
                }
            )
        if canva_request == "findbrandmembersv2":
            return _FakeResp({"members": list(live_members)})
        if canva_request == "findbrandmembershipevents":
            return _FakeResp(
                {
                    "events": [
                        {
                            "brand": brand,
                            "user": "U_TGT_99999",
                            "type": "ADD",
                            "changeDate": 1746878400000,
                        }
                    ]
                }
            )
        if canva_request == "findbrandinvitationsv2":
            return _FakeResp({"A": []})
        if canva_request == "updatebrandmembers":
            assert method == "POST"
            assert path == "profile/brands/members"
            body_json = json.loads(data)
            recorded_update_calls.append(body_json)
            for uid in body_json.get("remove") or []:
                live_members[:] = [
                    m for m in live_members if (m.get("user") or {}).get("id") != uid
                ]
            return _FakeResp({"type": "SUCCESS"}, status_code=200)
        raise AssertionError(f"Unexpected canva_request: {canva_request}")

    monkeypatch.setattr(invite_lib, "_http", _fake_http)

    # Initial scan populates team_members with both owner and target@example.com
    t_row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    _scan_and_cache_team(conn, t_row)
    assert (
        conn.execute("SELECT COUNT(*) FROM team_members WHERE team_id = ?", (team_id,)).fetchone()[0]
        == 2
    )

    # Call /v1 API to remove member by email (resolved to U_TGT_99999 automatically)
    with write_txn(conn) as txn:
        txn.execute(
            "UPDATE team_members SET customer_name = 'Chị Lan' WHERE team_id = ? AND email = 'target@example.com'",
            (team_id,),
        )
    resp = admin_client.post(
        f"/v1/teams/{team_id}/members/remove",
        json={"email": "target@example.com", "reason": "Không gia hạn"},
        headers={"X-Actor": "sep_tu"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["removed_user_id"] == "U_TGT_99999"
    assert body["removed_email"] == "target@example.com"
    assert body["affected_orders"] == ["ORD-REM-1"]
    assert body["members_count"] == 1
    assert body["free_seats"] == 9

    assert recorded_update_calls == [{"brand": "B_REM_BRAND", "remove": ["U_TGT_99999"]}]

    # Verify DB state updated cleanly
    rem_tm = conn.execute(
        "SELECT * FROM team_members WHERE team_id = ? AND email = 'target@example.com'",
        (team_id,),
    ).fetchone()
    assert rem_tm is None

    inv_after = conn.execute(
        "SELECT status, last_error FROM invites WHERE order_code = 'ORD-REM-1'"
    ).fetchone()
    assert inv_after["status"] == "cancelled"
    assert inv_after["last_error"] == "removed_from_team"

    res_after = conn.execute(
        "SELECT hold_state, release_reason FROM order_reservations WHERE order_code = 'ORD-REM-1'"
    ).fetchone()
    assert res_after["hold_state"] == "released"
    assert res_after["release_reason"] == "member_removed"

    audit_row = conn.execute(
        "SELECT * FROM audit WHERE team_id = ? AND kind = 'member_removed'",
        (team_id,),
    ).fetchone()
    assert audit_row is not None

    # The kick is in the membership history with who did it and the team owner,
    # and the rescan after it does not also log the member as having left.
    hist = conn.execute(
        "SELECT * FROM membership_history WHERE member_email = 'target@example.com'"
    ).fetchall()
    assert [(h["action"], h["actor"]) for h in hist] == [("kicked", "sep_tu")]
    assert hist[0]["owner_email"] == "owner@example.com"
    assert hist[0]["team_name"] == "Remove Test Brand"
    assert hist[0]["external_team_id"] == "B_REM_BRAND"
    assert hist[0]["order_code"] == "ORD-REM-1"
    assert hist[0]["reason"] == "removed_by_admin"
    assert hist[0]["note"] == "Không gia hạn"
    assert hist[0]["member_name"] == "Target Member"
    assert hist[0]["customer_name"] == "Chị Lan"


def test_timed_membership_countdown_starts_on_join_and_auto_kicks_on_expiry(conn):
    """Verify timed subscription lifecycle:
    1. Creating an invite with `subscription_days=30` leaves `membership_expires_at=None`
       while `queued` and `invited`.
    2. Countdown only starts when the user actually joins (`joined_at + 30 days`).
    3. Pre-existing / owner members without `subscription_days` are never auto-kicked.
    4. When `now >= membership_expires_at`, `reconcile_expired_memberships` calls
       `remove_member`, sets `invites.status = 'closed'`, releases the seat hold,
       emits `membership.closed`, and allows the email to re-buy afterwards.
    """
    from datetime import timedelta
    from worker.canva_client import FakeCanvaClient
    from worker.reconcile import (
        process_queued_invites,
        reconcile_active_invites,
        reconcile_expired_memberships,
    )

    acc_id = import_account_session(
        conn,
        label="acc-timed",
        owner_email="owner@example.com",
        raw_cookie="CAZ=caz_timed; __cuid=0123456789abcdef0123456789abcdef",
    )["account_id"]
    t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
    brand = "B_TIMED_BRAND"
    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 members_count, pending_count, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, ?, 'Timed Pro Team', 'canva_default', 5, 1, 0, 1, 0, 'ok', ?)
            """,
            (acc_id, brand, t0.isoformat()),
        )
        team_id = cur.lastrowid

    fake_canva = FakeCanvaClient()
    fake_canva.ensure_team(
        brand,
        members=["owner@example.com", "legacy_unlimited@example.com"],
        capacity=5,
    )

    # 1. Admit order with subscription_days=30
    res = admit(
        conn,
        order_code="ORD-30D-1",
        email="buyer30@example.com",
        attempt=1,
        pool="canva_default",
        subscription_days=30,
    )
    assert res["subscription_days"] == 30

    # Send invite at t0
    proc = process_queued_invites(conn, fake_canva, now=t0)
    assert proc[0]["outcome"] == "invited"

    # While still pending (`invited`), membership_expires_at MUST be None!
    inv_pending = conn.execute(
        "SELECT subscription_days, joined_at, membership_expires_at FROM invites WHERE order_code = 'ORD-30D-1'"
    ).fetchone()
    assert inv_pending["subscription_days"] == 30
    assert inv_pending["joined_at"] is None
    assert inv_pending["membership_expires_at"] is None

    # 2. Customer accepts invite 2 days later (`t_join = t0 + 2 days`)
    t_join = t0 + timedelta(days=2)
    fake_canva.simulate_join(brand, "buyer30@example.com", joined_at=t_join.isoformat())
    rec = reconcile_active_invites(conn, fake_canva, now=t_join)
    assert rec == [{"order_code": "ORD-30D-1", "outcome": "joined"}]

    expected_exp = (t_join + timedelta(days=30)).isoformat()
    inv_joined = conn.execute(
        "SELECT status, subscription_days, joined_at, membership_expires_at FROM invites WHERE order_code = 'ORD-30D-1'"
    ).fetchone()
    assert inv_joined["status"] == "joined"
    assert inv_joined["joined_at"] == t_join.isoformat()
    assert inv_joined["membership_expires_at"] == expected_exp

    tm_joined = conn.execute(
        "SELECT subscription_days, joined_at, membership_expires_at FROM team_members WHERE team_id = ? AND email = 'buyer30@example.com'",
        (team_id,),
    ).fetchone()
    assert tm_joined is not None
    assert tm_joined["subscription_days"] == 30
    assert tm_joined["membership_expires_at"] == expected_exp

    # Legacy member has NULL expiration (unlimited)
    tm_legacy = conn.execute(
        "SELECT subscription_days, membership_expires_at FROM team_members WHERE team_id = ? AND email = 'legacy_unlimited@example.com'",
        (team_id,),
    ).fetchone()
    assert tm_legacy["subscription_days"] is None
    assert tm_legacy["membership_expires_at"] is None

    # 3. At 29 days after join (31 days after invite sent!), member is NOT expired yet
    t_29d = t_join + timedelta(days=29, hours=23)
    kicked_early = reconcile_expired_memberships(conn, fake_canva, now=t_29d)
    assert kicked_early == []
    assert "buyer30@example.com" in fake_canva.teams[brand].members

    # 4. At 30 days + 1 minute after join, member is automatically kicked!
    t_expired = t_join + timedelta(days=30, minutes=1)
    kicked = reconcile_expired_memberships(conn, fake_canva, now=t_expired)
    assert len(kicked) == 1
    assert kicked[0]["email"] == "buyer30@example.com"
    assert kicked[0]["order_code"] == "ORD-30D-1"
    assert kicked[0]["outcome"] == "expired_kicked"

    # Removed from Canva team, while owner and legacy unlimited member remain untouched
    assert "buyer30@example.com" not in fake_canva.teams[brand].members
    assert "owner@example.com" in fake_canva.teams[brand].members
    assert "legacy_unlimited@example.com" in fake_canva.teams[brand].members

    # Invite row is now closed (`subscription_expired`), reservation is released
    inv_closed = conn.execute(
        "SELECT status, last_error, closed_at FROM invites WHERE order_code = 'ORD-30D-1'"
    ).fetchone()
    assert inv_closed["status"] == "closed"
    assert inv_closed["last_error"] == "subscription_expired"

    res_closed = conn.execute(
        "SELECT hold_state, release_reason FROM order_reservations WHERE order_code = 'ORD-30D-1'"
    ).fetchone()
    assert res_closed["hold_state"] == "released"
    assert res_closed["release_reason"] == "subscription_expired"

    # Outbox emitted membership.closed
    ev = conn.execute(
        "SELECT payload FROM events ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    ev_payload = json.loads(ev["payload"])
    assert ev_payload["type"] == "membership.closed"
    assert ev_payload["order_code"] == "ORD-30D-1"

    # 5. Same email can buy a brand new subscription afterwards without conflict!
    res_rebuy = admit(
        conn,
        order_code="ORD-30D-REBUY",
        email="buyer30@example.com",
        attempt=1,
        pool="canva_default",
        subscription_days=60,
    )
    assert res_rebuy["status"] == "queued"
    assert res_rebuy["subscription_days"] == 60


def test_timed_membership_api_endpoints_extend_expiring_and_sweep(admin_client, conn):
    """Test `/v1/invites/{order_code}/extend`, `/v1/teams/{team_id}/members/expiration`,
    `/v1/members/expiring`, and `/v1/members/expire-sweep`.
    """
    acc_id = import_account_session(
        conn,
        label="acc-api-exp",
        owner_email="owner@example.com",
        raw_cookie="CAZ=caz_exp; __cuid=0123456789abcdef0123456789abcdef",
    )["account_id"]
    with write_txn(conn) as txn:
        cur = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 members_count, pending_count, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, 'B_EXP_API', 'API Exp Team', 'canva_default', 10, 1, 0, 1, 0, 'ok', ?)
            """,
            (acc_id, NOW_ISO),
        )
        team_id = cur.lastrowid

    # 1. Create invite via POST /v1/invites with subscription_days=30
    create_resp = admin_client.post(
        "/v1/invites",
        json={
            "order_code": "ORD-API-30D",
            "email": "subuser@example.com",
            "attempt": 1,
            "pool": "canva_default",
            "subscription_days": 30,
        },
    )
    assert create_resp.status_code == 200
    assert create_resp.json()["subscription_days"] == 30

    # Manual resolve as joined -> starts the 30-day countdown from now
    res_resp = admin_client.post(
        "/v1/invites/ORD-API-30D/resolve",
        json={"resolution": "joined", "note": "joined ok"},
    )
    assert res_resp.status_code == 200
    res_data = res_resp.json()
    assert res_data["subscription_days"] == 30
    assert res_data["membership_expires_at"] is not None
    initial_exp = res_data["membership_expires_at"]

    # Seed team_members row for subuser@example.com
    with write_txn(conn) as txn:
        txn.execute(
            """
            INSERT INTO team_members
                (team_id, email, user_id, display_name, role, joined_at, first_seen_at,
                 is_initial, order_code, subscription_days, membership_expires_at, updated_at)
            VALUES (?, 'subuser@example.com', 'U_SUB_1', 'Sub User', 'B', ?, ?, 0, 'ORD-API-30D', 30, ?, ?)
            """,
            (team_id, res_data["joined_at"], NOW_ISO, initial_exp, NOW_ISO),
        )

    # 2. Extend by +15 days via POST /v1/invites/ORD-API-30D/extend
    ext_resp = admin_client.post(
        "/v1/invites/ORD-API-30D/extend",
        json={"extend_days": 15},
    )
    assert ext_resp.status_code == 200
    ext_data = ext_resp.json()
    assert ext_data["subscription_days"] == 45
    assert ext_data["membership_expires_at"] > initial_exp

    # 3. Check GET /v1/members/expiring?within_days=60
    exp_list = admin_client.get("/v1/members/expiring?within_days=60").json()
    assert exp_list["count"] == 1
    assert exp_list["members"][0]["email"] == "subuser@example.com"
    assert exp_list["members"][0]["subscription_days"] == 45
    assert exp_list["members"][0]["is_expired"] is False
    assert exp_list["members"][0]["days_remaining"] > 40

    # 4. Set member to unlimited via POST /v1/teams/{team_id}/members/expiration
    unlim_resp = admin_client.post(
        f"/v1/teams/{team_id}/members/expiration",
        json={"email": "subuser@example.com", "unlimited": True},
    )
    assert unlim_resp.status_code == 200
    assert unlim_resp.json()["subscription_days"] is None
    assert unlim_resp.json()["membership_expires_at"] is None
    assert admin_client.get("/v1/members/expiring").json()["count"] == 0

    # 5. Re-set member to 7-day trial via POST /v1/teams/{team_id}/members/expiration
    trial_resp = admin_client.post(
        f"/v1/teams/{team_id}/members/expiration",
        json={"email": "subuser@example.com", "subscription_days": 7},
    )
    assert trial_resp.status_code == 200
    assert trial_resp.json()["subscription_days"] == 7
    assert trial_resp.json()["membership_expires_at"] is not None
    assert admin_client.get("/v1/members/expiring?within_days=10").json()["count"] == 1



def test_member_customer_name_set_listed_and_preserved_on_upsert(admin_client, conn):
    """`/v1/teams/{team_id}/members/customer` stores a local label that the roster returns
    and that a roster re-scan upsert does not overwrite."""
    acc_id = import_account_session(
        conn,
        label="acc-cust",
        owner_email="owner@example.com",
        raw_cookie="CAZ=caz_cust; __cuid=0123456789abcdef0123456789abcdef",
    )["account_id"]
    with write_txn(conn) as txn:
        team_id = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 members_count, pending_count, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, 'B_CUST', 'Cust Team', 'PRO', 10, 1, 0, 1, 0, 'ok', ?)
            """,
            (acc_id, NOW_ISO),
        ).lastrowid
        txn.execute(
            """
            INSERT INTO team_members (team_id, email, display_name, role, first_seen_at, updated_at)
            VALUES (?, 'buyer@example.com', 'Canva Nick', 'C', ?, ?)
            """,
            (team_id, NOW_ISO, NOW_ISO),
        )
    # The roster scan cache is module-global; drop entries left by other tests.
    teams_service._TEAM_ROSTER_CACHE.pop(team_id, None)

    resp = admin_client.post(
        f"/v1/teams/{team_id}/members/customer",
        json={"email": " Buyer@Example.com ", "customer_name": "  Nguyễn Văn A  "},
    )
    assert resp.status_code == 200
    assert resp.json()["customer_name"] == "Nguyễn Văn A"

    roster = admin_client.get(f"/v1/teams/{team_id}/roster").json()
    assert roster["members"][0]["customer_name"] == "Nguyễn Văn A"

    # A scan-style upsert (as worker/reconcile does) must keep the local label.
    with write_txn(conn) as txn:
        txn.execute(
            """
            INSERT INTO team_members (team_id, email, display_name, role, first_seen_at, updated_at)
            VALUES (?, 'buyer@example.com', 'New Nick', 'C', ?, ?)
            ON CONFLICT(team_id, email) DO UPDATE SET
                display_name = excluded.display_name, updated_at = excluded.updated_at
            """,
            (team_id, NOW_ISO, NOW_ISO),
        )
    row = conn.execute(
        "SELECT customer_name FROM team_members WHERE team_id = ? AND email = 'buyer@example.com'",
        (team_id,),
    ).fetchone()
    assert row["customer_name"] == "Nguyễn Văn A"

    assert (
        admin_client.post(
            f"/v1/teams/{team_id}/members/customer",
            json={"email": "nobody@example.com", "customer_name": "X"},
        ).status_code
        == 404
    )

    cleared = admin_client.post(
        f"/v1/teams/{team_id}/members/customer",
        json={"email": "buyer@example.com", "customer_name": ""},
    )
    assert cleared.json()["customer_name"] is None


def test_roster_reflects_expiration_edit_without_rescan(admin_client, conn):
    """Editing a member's expiry must show in the roster even when the roster is
    served from a scan cache populated before the edit."""
    acc_id = import_account_session(
        conn,
        label="acc-exp-cache",
        owner_email="owner@example.com",
        raw_cookie="CAZ=caz_expc; __cuid=0123456789abcdef0123456789abcdef",
    )["account_id"]
    with write_txn(conn) as txn:
        team_id = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 members_count, pending_count, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, 'B_EXPC', 'Exp Team', 'PRO', 10, 1, 0, 1, 0, 'ok', ?)
            """,
            (acc_id, NOW_ISO),
        ).lastrowid
        txn.execute(
            """
            INSERT INTO team_members (team_id, email, display_name, role, joined_at, first_seen_at, updated_at)
            VALUES (?, 'buyer@example.com', 'Nick', 'C', ?, ?, ?)
            """,
            (team_id, NOW_ISO, NOW_ISO, NOW_ISO),
        )
    # Simulate a roster cached by an earlier scan, before any expiry was set.
    teams_service._TEAM_ROSTER_CACHE[team_id] = {
        "members": [
            {
                "email": "buyer@example.com",
                "role": "C",
                "joined_at": NOW_ISO,
                "subscription_days": None,
                "membership_expires_at": None,
            }
        ],
        "pending": [],
        "synced_at": NOW_ISO,
    }
    try:
        resp = admin_client.post(
            f"/v1/teams/{team_id}/members/expiration",
            json={"email": "buyer@example.com", "subscription_days": 30},
        )
        assert resp.status_code == 200

        member = admin_client.get(f"/v1/teams/{team_id}/roster").json()["members"][0]
        assert member["subscription_days"] == 30
        assert member["membership_expires_at"] is not None
    finally:
        teams_service._TEAM_ROSTER_CACHE.pop(team_id, None)


def test_invite_subscription_days_zero_means_unlimited_despite_default(
    admin_client, conn, monkeypatch
):
    """`subscription_days=0` must be accepted and mean unlimited, even when
    CANVA_DEFAULT_SUBSCRIPTION_DAYS would otherwise apply."""
    monkeypatch.setenv("CANVA_DEFAULT_SUBSCRIPTION_DAYS", "30")
    payload = {"order_code": "ORD-UNLIM", "email": "unlim@example.com", "attempt": 1, "pool": "PRO"}

    resp = admin_client.post("/v1/invites", json={**payload, "subscription_days": 0})
    assert resp.status_code == 200
    assert resp.json()["subscription_days"] is None

    resp_default = admin_client.post(
        "/v1/invites", json={**payload, "order_code": "ORD-DEF", "email": "def@example.com"}
    )
    assert resp_default.json()["subscription_days"] == 30


def test_membership_history_tracks_invite_join_expiry_and_api_filters(conn, admin_client):
    """invite.sent / invite.joined / expiry kick land in membership_history with the
    admin who created the order, the team and its owner's Canva email; GET /v1/history
    filters them."""
    from datetime import timedelta
    from worker.canva_client import FakeCanvaClient
    from worker.reconcile import (
        process_queued_invites,
        reconcile_active_invites,
        reconcile_expired_memberships,
    )

    acc_id = import_account_session(
        conn,
        label="acc-hist",
        owner_email="chu.team@example.com",
        raw_cookie="CAZ=caz_hist; __cuid=0123456789abcdef0123456789abcdef",
    )["account_id"]
    # invite.sent / invite.joined rows carry the real event time, so simulated
    # times start from now to keep the history in chronological order.
    t0 = datetime.now(timezone.utc) + timedelta(minutes=1)
    brand = "B_HIST_BRAND"
    with write_txn(conn) as txn:
        team_id = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 members_count, pending_count, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, ?, 'Hist Team', 'canva_default', 5, 1, 0, 1, 0, 'ok', ?)
            """,
            (acc_id, brand, t0.isoformat()),
        ).lastrowid
    fake_canva = FakeCanvaClient()
    fake_canva.ensure_team(brand, members=["chu.team@example.com"], capacity=5)

    resp = admin_client.post(
        "/v1/invites",
        json={
            "order_code": "ORD-HIST-1",
            "email": "khach@example.com",
            "attempt": 1,
            "pool": "canva_default",
            "subscription_days": 30,
        },
        headers={"X-Actor": "sep_ha"},
    )
    assert resp.status_code == 200, resp.text

    assert process_queued_invites(conn, fake_canva, now=t0)[0]["outcome"] == "invited"
    t_join = t0 + timedelta(days=1)
    fake_canva.simulate_join(brand, "khach@example.com", joined_at=t_join.isoformat())
    assert reconcile_active_invites(conn, fake_canva, now=t_join)[0]["outcome"] == "joined"
    kicked = reconcile_expired_memberships(conn, fake_canva, now=t_join + timedelta(days=30, minutes=1))
    assert kicked[0]["outcome"] == "expired_kicked"

    rows = conn.execute(
        "SELECT action, actor, team_id, team_name, owner_email, order_code, pool "
        "FROM membership_history WHERE member_email = 'khach@example.com' ORDER BY id"
    ).fetchall()
    assert [(r["action"], r["actor"]) for r in rows] == [
        ("invited", "sep_ha"),
        ("joined", "sep_ha"),
        ("expired_kicked", "worker"),
    ]
    for r in rows:
        assert r["team_id"] == team_id
        assert r["team_name"] == "Hist Team"
        assert r["owner_email"] == "chu.team@example.com"
        assert r["order_code"] == "ORD-HIST-1"
        assert r["pool"] == "canva_default"

    page = admin_client.get("/v1/history", params={"email": "KHACH@", "limit": 2}).json()
    assert page["total"] == 3
    assert [i["action"] for i in page["items"]] == ["expired_kicked", "joined"]  # newest first

    only_kicks = admin_client.get("/v1/history", params={"action": "expired_kicked"}).json()
    assert [i["member_email"] for i in only_kicks["items"]] == ["khach@example.com"]

    other_pool = admin_client.get("/v1/history", params={"pool": ["HA_PRO"]}).json()
    assert other_pool["total"] == 0

    # since/until accept browser-style "Z" timestamps.
    after_join = admin_client.get(
        "/v1/history", params={"since": (t_join + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
    ).json()
    assert [i["action"] for i in after_join["items"]] == ["expired_kicked"]

    assert admin_client.get("/v1/history", params={"action": "bogus"}).status_code == 400


def test_membership_history_delete_by_ids_and_all(conn, admin_client):
    from app.service import history

    for email in ("a@example.com", "b@example.com", "c@example.com"):
        history.record(conn, action=history.INVITED, member_email=email, team_id=None, actor="t")
    ids = [r["id"] for r in conn.execute("SELECT id FROM membership_history ORDER BY id")]

    resp = admin_client.post("/v1/history/delete", json={"ids": ids[:1]})
    assert resp.json() == {"status": "ok", "deleted": 1}
    assert admin_client.post("/v1/history/delete", json={}).status_code == 400

    resp = admin_client.post("/v1/history/delete", json={"all": True})
    assert resp.json()["deleted"] == 2
    assert conn.execute("SELECT COUNT(*) FROM membership_history").fetchone()[0] == 0


def test_team_pool_move_carries_orders_and_history_but_not_open_invites(conn, admin_client):
    from app.service import history

    acc_id = import_account_session(
        conn,
        label="acc-move",
        owner_email="owner@example.com",
        raw_cookie="CAZ=caz_move; __cuid=0123456789abcdef0123456789abcdef",
    )["account_id"]
    with write_txn(conn) as txn:
        team_id = txn.execute(
            """
            INSERT INTO teams
                (account_id, external_team_id, team_name, pool, capacity_detected,
                 members_count, pending_count, sheet_enabled, ops_paused, health, profile_synced_at)
            VALUES (?, 'B_MOVE', 'Move Team', 'PRO', 10, 1, 0, 1, 0, 'ok', ?)
            """,
            (acc_id, NOW_ISO),
        ).lastrowid
        txn.execute(
            "INSERT INTO invites (order_code, attempt, email, pool, team_id, status) "
            "VALUES ('ORD-MV', 1, 'm@example.com', 'PRO', ?, 'joined')",
            (team_id,),
        )
    history.record(conn, action=history.JOINED, member_email="m@example.com", team_id=team_id, actor="t")

    resp = admin_client.post(f"/v1/teams/{team_id}/pool", json={"pool": "TU_PRO"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["previous_pool"] == "PRO"
    assert conn.execute("SELECT pool FROM teams WHERE id = ?", (team_id,)).fetchone()[0] == "TU_PRO"
    assert conn.execute("SELECT pool FROM invites WHERE order_code = 'ORD-MV'").fetchone()[0] == "TU_PRO"
    assert conn.execute("SELECT pool FROM membership_history").fetchone()[0] == "TU_PRO"

    with write_txn(conn) as txn:
        txn.execute(
            "INSERT INTO invites (order_code, attempt, email, pool, team_id, status) "
            "VALUES ('ORD-OPEN', 1, 'o@example.com', 'TU_PRO', ?, 'invited')",
            (team_id,),
        )
    resp = admin_client.post(f"/v1/teams/{team_id}/pool", json={"pool": "HA_PRO"})
    assert resp.status_code == 409
    assert admin_client.post("/v1/teams/999999/pool", json={"pool": "HA_PRO"}).status_code == 404


def test_create_invite_stores_role_and_reinvite_keeps_it(conn, admin_client):
    resp = admin_client.post(
        "/v1/invites",
        json={"order_code": "ORD-ROLE", "email": "r@example.com", "attempt": 1, "pool": "canva_default", "role": "C"},
    )
    assert resp.status_code == 200, resp.text
    assert conn.execute("SELECT role FROM invites WHERE order_code = 'ORD-ROLE'").fetchone()[0] == "C"

    bad = admin_client.post(
        "/v1/invites",
        json={"order_code": "ORD-BAD", "email": "x@example.com", "attempt": 1, "pool": "canva_default", "role": "A"},
    )
    assert bad.status_code == 422


def test_last_active_report_never_moves_join_date_or_expiry(conn):
    """Canva's activity report date changes whenever a member edits a design; a
    re-scan must keep the join date (and the expiry computed from it) as is."""
    from worker.reconcile import sync_team_members_in_txn

    res = import_account_session(
        conn, label="la_acc", raw_cookie="CAZ=caz_la; __cuid=cuid_la",
        owner_email="la-owner@example.com", from_sheet=False,
    )
    with write_txn(conn) as txn:
        team_id = txn.execute(
            "INSERT INTO teams (account_id, external_team_id, team_name, pool, capacity_detected,"
            " sheet_enabled, ops_paused, health) VALUES (?, 'B_LA', 'LA', 'canva_default', 50, 1, 0, 'ok')",
            (res["account_id"],),
        ).lastrowid
        sync_team_members_in_txn(
            txn, team_id,
            [{"email": "m@example.com", "user_id": "U1", "role": "MEMBER",
              "last_active_at": "2026-10-20T00:00:00+00:00"}],
            "2026-10-10T00:00:00+00:00",
        )
        txn.execute(
            "UPDATE team_members SET subscription_days = 30, membership_expires_at = ? "
            "WHERE team_id = ? AND email = 'm@example.com'",
            ("2026-11-09T00:00:00+00:00", team_id),
        )
        sync_team_members_in_txn(
            txn, team_id,
            [{"email": "m@example.com", "user_id": "U1", "role": "MEMBER",
              "last_active_at": "2026-11-07T00:00:00+00:00"}],
            "2026-11-07T01:00:00+00:00",
        )
    row = conn.execute(
        "SELECT joined_at, last_active_at, membership_expires_at FROM team_members WHERE team_id = ?",
        (team_id,),
    ).fetchone()
    assert row["joined_at"] == "2026-10-10T00:00:00+00:00"
    assert row["last_active_at"] == "2026-11-07T00:00:00+00:00"
    assert row["membership_expires_at"] == "2026-11-09T00:00:00+00:00"


def test_migration_repairs_join_dates_taken_from_activity(tmp_path):
    from app.db.connection import connect
    from app.db.migrate import _repair_join_dates_from_activity, apply_schema

    c = connect(tmp_path / "repair.db")
    try:
        apply_schema(c)
        c.execute(
            "INSERT INTO team_members (team_id, email, joined_at, first_seen_at, subscription_days,"
            " membership_expires_at) VALUES (1, 'a@x.com', ?, ?, 30, ?)",
            ("2026-11-07T00:00:00+00:00", "2026-10-05T00:00:00+00:00", "2026-12-07T00:00:00+00:00"),
        )
        c.execute(
            "INSERT INTO team_members (team_id, email, joined_at, first_seen_at, subscription_days,"
            " membership_expires_at) VALUES (1, 'b@x.com', ?, ?, 30, ?)",
            ("2026-11-07T00:00:00+00:00", "2026-10-05T00:00:00+00:00", "2027-01-01T00:00:00+00:00"),
        )
        _repair_join_dates_from_activity(c)
        a = c.execute("SELECT joined_at, membership_expires_at FROM team_members WHERE email='a@x.com'").fetchone()
        b = c.execute("SELECT joined_at, membership_expires_at FROM team_members WHERE email='b@x.com'").fetchone()
        assert a[0] == "2026-10-05T00:00:00+00:00"
        assert a[1] == "2026-11-04T00:00:00+00:00"  # derived expiry follows the repaired join
        assert b[0] == "2026-10-05T00:00:00+00:00"
        assert b[1] == "2027-01-01T00:00:00+00:00"  # manually set expiry is kept
    finally:
        c.close()


def test_teams_list_carries_account_owner(conn, admin_client):
    res = import_account_session(
        conn, label="own_acc", raw_cookie="CAZ=caz_own; __cuid=cuid_own",
        owner_email="boss@example.com", from_sheet=False,
    )
    with write_txn(conn) as txn:
        for name in ("Fam A", "Fam B"):
            txn.execute(
                "INSERT INTO teams (account_id, external_team_id, team_name, pool, capacity_detected,"
                " sheet_enabled, ops_paused, health) VALUES (?, ?, ?, 'canva_default', 50, 1, 0, 'ok')",
                (res["account_id"], f"B_{name[-1]}", name),
            )
    teams = admin_client.get("/v1/teams", params={"include_inactive": True}).json()["teams"]
    mine = [t for t in teams if t["account_id"] == res["account_id"]]
    assert len(mine) == 2
    assert all(t["owner_email"] == "boss@example.com" for t in mine)


def test_migration_merges_pro_and_edu_pools_per_shop(tmp_path):
    from app.db.connection import connect
    from app.db.migrate import _merge_plan_pools, apply_schema

    c = connect(tmp_path / "pools.db")
    try:
        apply_schema(c)
        acc = import_account_session(
            c, label="pool_acc", raw_cookie="CAZ=caz_p; __cuid=cuid_p", from_sheet=False
        )["account_id"]
        for i, pool in enumerate(["TU_PRO", "TU_EDU", "HA_EDU", "PRO", "TU"], start=1):
            c.execute(
                "INSERT INTO teams (id, account_id, external_team_id, team_name, pool) VALUES (?, ?, ?, ?, ?)",
                (i, acc, f"B{i}", f"T{i}", pool),
            )
        _merge_plan_pools(c)
        pools = [r[0] for r in c.execute("SELECT pool FROM teams ORDER BY id")]
        assert pools == ["TU", "TU", "HA", "UNASSIGNED", "TU"]
    finally:
        c.close()


def test_admin_sets_real_join_date_and_scans_keep_it(conn, admin_client):
    from worker.reconcile import sync_team_members_in_txn

    res = import_account_session(
        conn, label="jd_acc", raw_cookie="CAZ=caz_jd; __cuid=cuid_jd", from_sheet=False
    )
    with write_txn(conn) as txn:
        team_id = txn.execute(
            "INSERT INTO teams (account_id, external_team_id, team_name, pool, capacity_detected,"
            " sheet_enabled, ops_paused, health) VALUES (?, 'B_JD', 'JD', 'TU', 50, 1, 0, 'ok')",
            (res["account_id"],),
        ).lastrowid
        sync_team_members_in_txn(
            txn, team_id, [{"email": "k@example.com", "user_id": "U9", "role": "MEMBER"}],
            "2026-11-07T00:00:00+00:00",
        )
        txn.execute(
            "UPDATE team_members SET subscription_days = 30, membership_expires_at = ? WHERE team_id = ?",
            ("2026-12-07T00:00:00+00:00", team_id),
        )

    resp = admin_client.post(
        f"/v1/teams/{team_id}/members/joined-at",
        json={"email": "K@example.com", "joined_at": "2026-10-01T00:00:00+07:00"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["joined_at"] == "2026-09-30T17:00:00+00:00"
    # The expiry was join + 30 days, so it follows the corrected join date.
    assert resp.json()["membership_expires_at"] == "2026-10-30T17:00:00+00:00"

    # A later scan carrying a Canva date does not overwrite the admin's date.
    with write_txn(conn) as txn:
        sync_team_members_in_txn(
            txn, team_id,
            [{"email": "k@example.com", "user_id": "U9", "role": "MEMBER", "joined_at": "2026-11-05T00:00:00+00:00"}],
            "2026-11-08T00:00:00+00:00",
        )
    row = conn.execute("SELECT joined_at, joined_at_manual FROM team_members WHERE team_id = ?", (team_id,)).fetchone()
    assert row["joined_at"] == "2026-09-30T17:00:00+00:00"
    assert row["joined_at_manual"] == 1

    future = admin_client.post(
        f"/v1/teams/{team_id}/members/joined-at",
        json={"email": "k@example.com", "joined_at": "2099-01-01T00:00:00+00:00"},
    )
    assert future.status_code == 400
