"""Admin UI & Operational API (:8081) for Canva Service (plan v7 §10, §13.4).

Enforces v7 operational rules:
  - Cookie/session import is strictly write-only; `storage_state` is never
    returned in any response or log.
  - Sheet-owned metadata (`pool`, `sheet_enabled`, `capacity_override`) is
    read-only in Admin UI v1.
  - `ops_paused` is the Admin UI emergency runtime flag: toggling it atomically
    updates `teams.ops_paused`, writes an `audit` record, bumps
    `inventory_revision`, and emits `inventory.changed`.
  - Customer emails are masked by default in `/admin/invites` list views.
  - Manual resolution of `vanished` / `review_pending` orders transitions
    through the state machine and records an `audit` trail.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, Form, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.api.routes import get_db
from app.config import load_dotenv_if_present
from app.db.connection import bump_inventory_revision, write_txn
from app.schemas.events import EventType
from app.service import outbox
from app.service.stock import fulfill_hold, team_free_seats
from sheets.cookie_parser import CookieValidationError, parse_canva_cookies
from sheets.sync import import_account_session

load_dotenv_if_present()

# In-memory cache of live team rosters (team_id -> {"members": [...], "pending": [...], "synced_at": ...})
_TEAM_ROSTER_CACHE: dict[int, dict[str, Any]] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def mask_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return email
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "***"
    else:
        masked_local = local[0] + "***" + local[-1]
    return f"{masked_local}@{domain}"


def _scan_and_cache_team(conn: sqlite3.Connection, team_row: sqlite3.Row) -> dict[str, Any]:
    """Fetch live brand info, full member roster, and pending invitations from Canva and update DB + cache."""
    from app.service.stock import fulfill_hold
    from worker.canva_client import TeamSnapshot
    from worker.reconcile import _load_account_cookies, _update_team_snapshot_in_txn
    import invite_lib

    team_id = int(team_row["id"])
    brand = team_row["external_team_id"]
    if not brand:
        return {"members": [], "pending": [], "synced_at": None}

    cookies = _load_account_cookies(conn, int(team_row["account_id"]))
    info = invite_lib.brand_info(brand, cookies)
    members_raw = invite_lib.members(brand, cookies)
    pending_raw = invite_lib.pending(brand, cookies)

    member_emails = [
        (m.get("email") or "").strip().lower() for m in members_raw if m.get("email")
    ]
    pending_emails = [
        (p.get("email") or "").strip().lower() for p in pending_raw if p.get("email")
    ]
    cap = info.get("max_capacity")
    snap = TeamSnapshot(
        members=member_emails,
        pending=pending_emails,
        capacity_detected=int(cap) if isinstance(cap, int) and cap > 0 else None,
        team_name=info.get("display_name"),
        health="ok",
    )
    now_iso = _now()
    with write_txn(conn) as txn:
        _update_team_snapshot_in_txn(txn, team_id, snap, now_iso)
        bump_inventory_revision(txn)

    # 1. Ensure table team_members exists to track persistent joined_at timestamps
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS team_members (
            team_id INTEGER NOT NULL,
            email TEXT NOT NULL,
            user_id TEXT,
            display_name TEXT,
            role TEXT,
            joined_at TEXT,
            first_seen_at TEXT,
            is_initial INTEGER DEFAULT 0,
            order_code TEXT,
            updated_at TEXT,
            PRIMARY KEY (team_id, email)
        )
        """
    )

    # 2. Auto-reconcile open invites that are now in member_emails
    open_invites = conn.execute(
        "SELECT * FROM invites WHERE status != 'joined' AND status != 'cancelled'",
    ).fetchall()
    for o_inv in open_invites:
        o_email = o_inv["email"].strip().lower()
        if o_email in member_emails:
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'joined',
                           joined_at = COALESCE(joined_at, ?),
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now_iso, now_iso, o_inv["id"]),
                )
            fulfill_hold(conn, o_inv["order_code"])

    # 3. Synchronize team_members persistent history
    existing_rows = conn.execute(
        "SELECT * FROM team_members WHERE team_id = ?", (team_id,)
    ).fetchall()
    existing_map = {r["email"]: dict(r) for r in existing_rows}
    is_first_scan = len(existing_map) == 0

    for m in members_raw:
        m_email = (m.get("email") or "").strip().lower()
        if not m_email:
            continue
        inv_row = conn.execute(
            "SELECT order_code, joined_at, status FROM invites WHERE LOWER(TRIM(email)) = ? ORDER BY id DESC LIMIT 1",
            (m_email,),
        ).fetchone()

        if m_email in existing_map:
            rec = existing_map[m_email]
            if not rec.get("joined_at") and inv_row and (inv_row["joined_at"] or inv_row["status"] == "joined"):
                j_at = inv_row["joined_at"] or now_iso
                oc = inv_row["order_code"]
                with write_txn(conn) as txn:
                    txn.execute(
                        "UPDATE team_members SET joined_at = ?, order_code = ?, updated_at = ? WHERE team_id = ? AND email = ?",
                        (j_at, oc, now_iso, team_id, m_email),
                    )
                rec["joined_at"] = j_at
                rec["order_code"] = oc
            m["joined_at"] = rec.get("joined_at")
            m["first_seen_at"] = rec.get("first_seen_at")
            m["is_initial"] = rec.get("is_initial", 0)
            m["order_code"] = rec.get("order_code")
        else:
            if inv_row and (inv_row["joined_at"] or inv_row["status"] == "joined"):
                j_at = inv_row["joined_at"] or now_iso
                oc = inv_row["order_code"]
                init_flag = 0
            elif is_first_scan:
                j_at = None
                oc = None
                init_flag = 1
            else:
                j_at = now_iso
                oc = None
                init_flag = 0

            with write_txn(conn) as txn:
                txn.execute(
                    """
                    INSERT INTO team_members
                        (team_id, email, user_id, display_name, role, joined_at, first_seen_at, is_initial, order_code, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(team_id, email) DO UPDATE SET
                        user_id = excluded.user_id,
                        display_name = excluded.display_name,
                        role = excluded.role,
                        joined_at = COALESCE(team_members.joined_at, excluded.joined_at),
                        order_code = COALESCE(team_members.order_code, excluded.order_code),
                        updated_at = excluded.updated_at
                    """,
                    (
                        team_id,
                        m_email,
                        m.get("user_id"),
                        m.get("display_name"),
                        m.get("role"),
                        j_at,
                        now_iso,
                        init_flag,
                        oc,
                        now_iso,
                    ),
                )
            m["joined_at"] = j_at
            m["first_seen_at"] = now_iso
            m["is_initial"] = init_flag
            m["order_code"] = oc

    # 4. Auto-detect and populate account owner_email, owner_name, and label
    acc_id = team_row["account_id"] if "account_id" in team_row.keys() else None
    if acc_id:
        acc_row = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()
        if acc_row:
            cur_user_id = invite_lib._extract_canva_user_id(cookies)
            detected_owner_email = None
            detected_owner_name = None
            for m in members_raw:
                if cur_user_id and m.get("user_id") == cur_user_id and m.get("email"):
                    detected_owner_email = m.get("email")
                    detected_owner_name = m.get("display_name")
                    break
            if not detected_owner_email:
                for m in members_raw:
                    if m.get("role") in ("OWNER", "A") and m.get("email"):
                        detected_owner_email = m.get("email")
                        detected_owner_name = m.get("display_name")
                        break
            if not detected_owner_email:
                for m in members_raw:
                    if m.get("role") == "ADMIN" and m.get("email"):
                        detected_owner_email = m.get("email")
                        detected_owner_name = m.get("display_name")
                        break

            t_name = info.get("display_name")
            new_label = t_name or (f"team_{brand}" if brand else None)
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE accounts
                       SET owner_email = COALESCE(owner_email, ?),
                           owner_name = COALESCE(owner_name, ?),
                           label = CASE WHEN label LIKE 'team_%' OR label LIKE 'account_%' THEN COALESCE(?, label) ELSE label END,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (detected_owner_email, detected_owner_name or t_name, new_label, now_iso, acc_id),
                )

    roster = {
        "members": members_raw,
        "pending": pending_raw,
        "synced_at": now_iso,
    }
    _TEAM_ROSTER_CACHE[team_id] = roster
    return roster


class SessionImportRequest(BaseModel):
    label: str
    raw_cookie: str
    owner_email: str | None = None
    owner_name: str | None = None


class OpsPauseRequest(BaseModel):
    ops_paused: bool
    reason: str | None = None


class TeamCreateRequest(BaseModel):
    account_id: int
    external_team_id: str
    team_name: str
    pool: str = "canva_default"
    capacity_detected: int = 50
    sheet_enabled: bool = True


class ManualResolveRequest(BaseModel):
    resolution: str  # "joined" | "not_joined_expired"
    note: str | None = None


class DeletePendingRequest(BaseModel):
    email: str


_ADMIN_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>VHPS Canva Service — Quản trị Hệ thống</title>
  <style>
    :root {
      --bg: #0b1120;
      --surface: #111827;
      --surface-2: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --muted: #94a3b8;
      --primary: #3b82f6;
      --primary-hover: #2563eb;
      --success: #10b981;
      --warning: #f59e0b;
      --danger: #ef4444;
      --purple: #8b5cf6;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: 'Inter', system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    /* Navbar */
    .navbar {
      background: rgba(17, 24, 39, 0.92);
      backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
      padding: 14px 28px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      position: sticky;
      top: 0;
      z-index: 50;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
      font-size: 18px;
      font-weight: 700;
      color: #fff;
    }
    .brand-logo {
      width: 34px;
      height: 34px;
      border-radius: 8px;
      background: linear-gradient(135deg, #06b6d4, #6366f1);
      display: flex;
      align-items: center;
      justify-content: center;
      font-weight: 800;
      font-size: 16px;
    }
    .nav-actions {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .container {
      max-width: 1320px;
      margin: 0 auto;
      padding: 24px 28px 60px;
    }
    /* Buttons */
    .btn {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 8px 14px;
      border-radius: 7px;
      font-size: 13px;
      font-weight: 600;
      border: 1px solid transparent;
      cursor: pointer;
      transition: all 0.15s ease;
      color: #fff;
      background: var(--primary);
    }
    .btn:hover { background: var(--primary-hover); }
    .btn:disabled { opacity: 0.6; cursor: not-allowed; }
    .btn-purple { background: var(--purple); }
    .btn-purple:hover { background: #7c3aed; }
    .btn-success { background: var(--success); }
    .btn-success:hover { background: #059669; }
    .btn-danger { background: rgba(239, 68, 68, 0.16); color: #fca5a5; border-color: rgba(239, 68, 68, 0.35); }
    .btn-danger:hover { background: var(--danger); color: #fff; }
    .btn-outline { background: var(--surface-2); color: #e2e8f0; border-color: var(--border); }
    .btn-outline:hover { background: #334155; }
    .btn-sm { padding: 5px 10px; font-size: 12px; border-radius: 6px; }

    /* KPI Grid */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 16px;
      margin-bottom: 24px;
    }
    .kpi-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px 20px;
    }
    .kpi-label {
      font-size: 12px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
    }
    .kpi-value {
      font-size: 28px;
      font-weight: 800;
      margin-top: 6px;
      color: #fff;
    }
    .kpi-sub {
      font-size: 12px;
      color: var(--muted);
      margin-top: 4px;
    }

    /* Section & Cards */
    .section-title {
      font-size: 17px;
      font-weight: 700;
      margin: 28px 0 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 20px;
    }

    /* Team Card */
    .team-header {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 16px;
      flex-wrap: wrap;
      padding-bottom: 16px;
      border-bottom: 1px solid var(--border);
    }
    .team-title {
      font-size: 20px;
      font-weight: 800;
      color: #fff;
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .team-meta {
      display: flex;
      flex-wrap: wrap;
      gap: 16px;
      margin-top: 6px;
      font-size: 13px;
      color: var(--muted);
    }
    .team-meta code {
      background: var(--surface-2);
      padding: 2px 7px;
      border-radius: 5px;
      color: #38bdf8;
      font-family: monospace;
    }

    /* Seat Progress Bar */
    .seat-bar-wrap {
      margin: 18px 0;
      background: var(--surface-2);
      border-radius: 10px;
      padding: 14px 16px;
      border: 1px solid var(--border);
    }
    .seat-stats {
      display: flex;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 10px;
      font-size: 13px;
      font-weight: 600;
      margin-bottom: 10px;
    }
    .progress-track {
      width: 100%;
      height: 12px;
      background: #0f172a;
      border-radius: 999px;
      overflow: hidden;
      display: flex;
    }
    .progress-members { background: #3b82f6; height: 100%; transition: width 0.3s; }
    .progress-pending { background: #f59e0b; height: 100%; transition: width 0.3s; }

    /* Tabs */
    .tabs {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      margin: 16px 0 12px;
    }
    .tab-group {
      display: flex;
      gap: 8px;
    }
    .tab-btn {
      padding: 7px 14px;
      border-radius: 7px;
      font-size: 13px;
      font-weight: 600;
      background: var(--surface-2);
      color: var(--muted);
      border: 1px solid var(--border);
      cursor: pointer;
    }
    .tab-btn.active {
      background: rgba(59, 130, 246, 0.18);
      color: #60a5fa;
      border-color: #3b82f6;
    }
    .search-input {
      padding: 7px 12px;
      border-radius: 7px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: #fff;
      font-size: 13px;
      min-width: 260px;
    }

    /* Tables */
    .table-wrap {
      overflow-x: auto;
      max-height: 460px;
      overflow-y: auto;
      border: 1px solid var(--border);
      border-radius: 8px;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
    }
    th {
      background: #0f172a;
      color: var(--muted);
      font-weight: 600;
      text-align: left;
      padding: 10px 14px;
      position: sticky;
      top: 0;
      border-bottom: 1px solid var(--border);
    }
    td {
      padding: 10px 14px;
      border-bottom: 1px solid rgba(51, 65, 85, 0.5);
      color: #e2e8f0;
    }
    tr:hover td {
      background: rgba(30, 41, 59, 0.55);
    }

    /* Badges */
    .badge {
      display: inline-flex;
      align-items: center;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.02em;
    }
    .badge-green { background: rgba(16, 185, 129, 0.16); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3); }
    .badge-blue { background: rgba(59, 130, 246, 0.16); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.3); }
    .badge-purple { background: rgba(139, 92, 246, 0.18); color: #c4b5fd; border: 1px solid rgba(139, 92, 246, 0.35); }
    .badge-amber { background: rgba(245, 158, 11, 0.16); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.3); }
    .badge-red { background: rgba(239, 68, 68, 0.16); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.3); }
    .badge-gray { background: rgba(148, 163, 184, 0.15); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.3); }

    /* Forms Grid */
    .forms-grid {
      display: grid;
      grid-template-columns: 1.2fr 0.8fr;
      gap: 20px;
      margin-bottom: 24px;
    }
    .form-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }
    label {
      display: block;
      font-size: 12px;
      font-weight: 600;
      color: #cbd5e1;
      margin-top: 10px;
      margin-bottom: 4px;
    }
    input, textarea {
      width: 100%;
      padding: 8px 11px;
      border-radius: 7px;
      border: 1px solid var(--border);
      background: #0f172a;
      color: #fff;
      font-size: 13px;
    }
    textarea { font-family: monospace; font-size: 12px; }
    .alert {
      margin-top: 12px;
      padding: 10px 14px;
      border-radius: 8px;
      font-size: 13px;
      display: none;
    }
    .alert.show { display: block; }
    .alert-ok { background: rgba(16, 185, 129, 0.14); border: 1px solid rgba(16, 185, 129, 0.35); color: #6ee7b7; }
    .alert-err { background: rgba(239, 68, 68, 0.14); border: 1px solid rgba(239, 68, 68, 0.35); color: #fca5a5; }

    .avatar {
      width: 28px;
      height: 28px;
      border-radius: 999px;
      background: #334155;
      color: #38bdf8;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-weight: 700;
      font-size: 12px;
      margin-right: 8px;
    }
    @media (max-width: 960px) {
      .kpi-grid { grid-template-columns: repeat(2, 1fr); }
      .forms-grid { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>

  <!-- Top Navbar -->
  <header class="navbar">
    <div class="brand">
      <div class="brand-logo">C</div>
      <div>
        <div>VHPS Canva Service</div>
        <div style="font-size:11px; color:var(--muted); font-weight:500;">Hệ thống Quản trị Team, Thành viên & Đơn hàng tự động</div>
      </div>
    </div>
    <div class="nav-actions">
      <button class="btn btn-outline" onclick="loadDashboard(false)">🔄 Làm mới nhanh</button>
      <button class="btn btn-purple" id="btnScanAll" onclick="scanAllFromCanva()">⚡ Quét đồng bộ trực tiếp từ Canva</button>
    </div>
  </header>

  <main class="container">
    <!-- KPI Summary Row -->
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">Số Team Đang Mở Bán</div>
        <div class="kpi-value" id="kpiTeams">-</div>
        <div class="kpi-sub" id="kpiSessions">Tài khoản: -</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Tổng Số Ghế (Tự động quét)</div>
        <div class="kpi-value" id="kpiCapacity">-</div>
        <div class="kpi-sub">Lấy trực tiếp từ gói Canva</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Thành Viên Trong Team (Members)</div>
        <div class="kpi-value" style="color:#60a5fa;" id="kpiMembers">-</div>
        <div class="kpi-sub" id="kpiMembersPct">Đã tham gia vào đội</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Ghế Trống Khả Dụng (Free Seats)</div>
        <div class="kpi-value" style="color:#34d399;" id="kpiFree">-</div>
        <div class="kpi-sub" id="kpiPending">Đang chờ (Pending): -</div>
      </div>
    </div>

    <!-- Teams & Full Member Roster Section -->
    <div class="section-title">
      <span>👥 Danh sách Đội (Teams) & Thành viên chi tiết trên Canva</span>
    </div>
    <div id="teamsContainer">
      <div class="card" style="color:var(--muted);">Đang tải dữ liệu đội nhóm và danh sách thành viên...</div>
    </div>

    <!-- Operations Forms: Cookie Import & Test Invite -->
    <div class="section-title">
      <span>⚙️ Thao tác Nạp Cookie & Gửi Lời Mời</span>
    </div>
    <div class="forms-grid">
      <!-- Form 1: Cookie Import -->
      <div class="card" style="margin-bottom:0;">
        <h3 style="margin:0 0 6px; font-size:16px;">1. Nạp Cookie Canva & Tự động nhận diện Team</h3>
        <div style="font-size:12px; color:var(--muted); margin-bottom:12px; line-height:1.5;">
          Chỉ cần nhập <strong>Mã Brand ID</strong> và dán <strong>Raw Cookie</strong>. Toàn bộ thông tin: Tên đội, Email chủ tài khoản, Tổng số ghế (Capacity), Danh sách thành viên sẽ được hệ thống tự động bóc tách từ Canva.
        </div>
        <form id="quickForm">
          <div>
            <label>Mã Brand ID (x-canva-brand)</label>
            <input type="text" name="external_team_id" value="BAHYANr--xI" placeholder="vd: BAHYANr--xI (hoặc để trống để tự động quét từ Cookie)" />
          </div>
          <div style="margin-top:10px;">
            <label>Raw Cookie (Dán nguyên chuỗi Cookie từ F12 Network vào đây)</label>
            <textarea name="raw_cookie" rows="5" placeholder="CDI=...; __cuid=...; CAZ=...; CB=..." required></textarea>
          </div>
          <div style="margin-top:14px;">
            <button type="submit" class="btn" style="width:100%; justify-content:center;">💾 Nạp Cookie & Quét Team Tự Động</button>
          </div>
        </form>
        <div id="quickAlert" class="alert"></div>
      </div>

      <!-- Form 2: Send Invite -->
      <div class="card" style="margin-bottom:0;">
        <h3 style="margin:0 0 6px; font-size:16px;">2. Gửi Lời Mời Canva (Tạo đơn hàng)</h3>
        <div style="font-size:12px; color:var(--muted); margin-bottom:10px;">
          Tiếp nhận đơn vào hệ thống, giữ ghế tự động và kích hoạt Worker gửi lời mời.
        </div>
        <form id="testInviteForm">
          <label>Mã đơn hàng (Order Code)</label>
          <input type="text" name="order_code" value="DH_TEST_02" required />
          <label>Email khách hàng cần mời vào Canva</label>
          <input type="email" name="email" placeholder="khachhang@gmail.com" required />
          <div class="form-row">
            <div>
              <label>Pool</label>
              <input type="text" name="pool" value="canva_default" required />
            </div>
            <div>
              <label>Lần thử (Attempt)</label>
              <input type="number" name="attempt" value="1" required />
            </div>
          </div>
          <div style="margin-top:14px;">
            <button type="submit" class="btn btn-success" style="width:100%; justify-content:center;">🚀 Gửi Lời Mời Canva Ngay</button>
          </div>
        </form>
        <div id="inviteAlert" class="alert"></div>
      </div>
    </div>

    <!-- Orders / Invites Table -->
    <div class="section-title">
      <span>📦 Quản lý Đơn hàng & Trạng thái Lời mời (Invites)</span>
    </div>
    <div class="card">
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>ID</th>
              <th>Mã Đơn Hàng</th>
              <th>Email Khách</th>
              <th>Pool / Team</th>
              <th>Trạng Thái Đơn</th>
              <th>Trạng Thái Ghế</th>
              <th>Thời Gian Tham Gia</th>
              <th>Số Lần Thử</th>
              <th>Chi Tiết / Lỗi</th>
              <th>Thao Tác</th>
            </tr>
          </thead>
          <tbody id="invitesTableBody">
            <tr><td colspan="10" style="text-align:center; color:var(--muted);">Đang tải...</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </main>

  <script>
    let currentRosters = {}; // team_id -> { members: [], pending: [] }
    let activeTabByTeam = {}; // team_id -> 'members' | 'pending'
    let searchByTeam = {}; // team_id -> string

    function esc(s) {
      if (s === null || s === undefined) return '';
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function roleBadge(role) {
      const r = String(role || '').toUpperCase();
      if (r === 'ADMIN' || r === 'OWNER' || r === 'A') return '<span class="badge badge-purple">Quản trị viên (ADMIN)</span>';
      return '<span class="badge badge-blue">Thành viên đội (MEMBER)</span>';
    }

    function statusBadge(st) {
      const s = String(st || '').toLowerCase();
      if (s === 'joined') return '<span class="badge badge-green">ĐÃ VÀO TEAM (JOINED)</span>';
      if (s === 'invited') return '<span class="badge badge-blue">ĐÃ GỬI THƯ MỜI (INVITED)</span>';
      if (s === 'queued') return '<span class="badge badge-amber">ĐANG TRONG HÀNG ĐỢI (QUEUED)</span>';
      if (s === 'failed') return '<span class="badge badge-red">LỖI (FAILED)</span>';
      if (s === 'expired') return '<span class="badge badge-amber">HẾT HẠN 30P (EXPIRED)</span>';
      if (s === 'cancelled') return '<span class="badge badge-gray">ĐÃ HỦY (CANCELLED)</span>';
      return '<span class="badge badge-gray">' + esc(st) + '</span>';
    }

    async function loadDashboard(forceScan = false) {
      if (forceScan) {
        await fetch('/admin/teams/scan-all', { method: 'POST' });
      }
      const [sRes, tRes, iRes] = await Promise.all([
        fetch('/admin/sessions').then(r => r.json()),
        fetch('/admin/teams?include_roster=1').then(r => r.json()),
        fetch('/admin/invites?reveal=1').then(r => r.json()),
      ]);

      const sessions = sRes.sessions || [];
      const teams = tRes.teams || [];
      const invites = iRes.invites || [];

      // Update KPIs
      const activeTeams = teams.filter(t => t.sheet_enabled && !t.ops_paused && t.health === 'ok');
      const totalCap = teams.reduce((acc, t) => acc + (t.capacity_detected || 0), 0);
      const totalMem = teams.reduce((acc, t) => acc + (t.members_count || 0), 0);
      const totalPen = teams.reduce((acc, t) => acc + (t.pending_count || 0), 0);
      const totalFree = teams.reduce((acc, t) => acc + (t.free_seats || 0), 0);

      document.getElementById('kpiTeams').textContent = activeTeams.length + ' / ' + teams.length;
      document.getElementById('kpiSessions').textContent = 'Tài khoản đã nạp: ' + sessions.length;
      document.getElementById('kpiCapacity').textContent = totalCap + ' ghế';
      document.getElementById('kpiMembers').textContent = totalMem + ' người';
      document.getElementById('kpiMembersPct').textContent = totalCap > 0
        ? ('Chiếm ' + Math.round((totalMem / totalCap) * 100) + '% tổng số ghế')
        : 'Chưa có dữ liệu ghế';
      document.getElementById('kpiFree').textContent = totalFree + ' ghế trống';
      document.getElementById('kpiPending').textContent = 'Đang chờ chấp nhận (Pending): ' + totalPen + ' lời mời';

      // Cache rosters
      for (const t of teams) {
        if (t.roster) {
          currentRosters[t.id] = t.roster;
        }
        if (!activeTabByTeam[t.id]) activeTabByTeam[t.id] = 'members';
        if (searchByTeam[t.id] === undefined) searchByTeam[t.id] = '';
      }

      renderTeams(teams, sessions);
      renderInvites(invites);
    }

    function renderTeams(teams, sessions) {
      const container = document.getElementById('teamsContainer');
      if (!teams.length) {
        container.innerHTML = '<div class="card" style="color:var(--muted);">Chưa có Team nào. Hãy nạp Cookie ở bên dưới để hệ thống tự động tạo Team và quét danh sách thành viên.</div>';
        return;
      }

      const sessMap = {};
      for (const s of sessions) sessMap[s.id] = s;

      container.innerHTML = teams.map(t => {
        const sess = sessMap[t.account_id] || {};
        const cap = t.capacity_detected || 0;
        const memCount = t.members_count || 0;
        const penCount = t.pending_count || 0;
        const freeCount = t.free_seats || 0;
        const memPct = cap > 0 ? Math.min(100, (memCount / cap) * 100) : 0;
        const penPct = cap > 0 ? Math.min(100 - memPct, (penCount / cap) * 100) : 0;

        const tab = activeTabByTeam[t.id] || 'members';
        const q = (searchByTeam[t.id] || '').trim().toLowerCase();
        const roster = currentRosters[t.id] || { members: [], pending: [] };
        const membersList = (roster.members || []).filter(m =>
          !q ||
          (m.email && m.email.toLowerCase().includes(q)) ||
          (m.display_name && m.display_name.toLowerCase().includes(q)) ||
          (m.role && m.role.toLowerCase().includes(q))
        );
        const pendingList = (roster.pending || []).filter(p =>
          !q || (p.email && p.email.toLowerCase().includes(q))
        );

        let tableHtml = '';
        if (tab === 'members') {
          if (!membersList.length) {
            tableHtml = '<div style="padding:20px; text-align:center; color:var(--muted);">Không tìm thấy thành viên nào khớp bộ lọc.</div>';
          } else {
            tableHtml = `
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th style="width:60px;">STT</th>
                      <th>Tên Thành Viên</th>
                      <th>Email Thành Viên</th>
                      <th>Vai Trò Trong Team</th>
                      <th>Thời Gian Tham Gia</th>
                      <th>Canva User ID</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${membersList.map((m, idx) => {
                      const init = (m.display_name || m.email || '?').trim().charAt(0).toUpperCase();
                      const joinDisplay = m.joined_at
                        ? `<span class="badge badge-green" style="font-size:12px;">🕒 ${new Date(m.joined_at).toLocaleString('vi-VN')}</span>`
                        : (m.is_initial
                            ? '<span class="badge badge-gray" title="Đã có trong team trước khi hệ thống theo dõi">Thành viên ban đầu</span>'
                            : (m.first_seen_at
                                ? `<span class="badge badge-blue" style="font-size:12px;">🕒 ${new Date(m.first_seen_at).toLocaleString('vi-VN')}</span>`
                                : '<span style="color:var(--muted);">-</span>'));
                      const orderDisplay = m.order_code
                        ? `<div style="font-size:11px; color:#38bdf8; font-family:monospace; margin-top:2px;">Mã đơn: ${esc(m.order_code)}</div>`
                        : '';
                      return `
                        <tr>
                          <td style="color:var(--muted); font-weight:600;">#${idx + 1}</td>
                          <td style="font-weight:600;">
                            <span class="avatar">${esc(init)}</span>${esc(m.display_name || '(Chưa đặt tên)')}
                          </td>
                          <td style="font-family:monospace; color:#38bdf8;">${esc(m.email || '')}</td>
                          <td>${roleBadge(m.role)}</td>
                          <td>${joinDisplay}${orderDisplay}</td>
                          <td style="font-family:monospace; color:var(--muted); font-size:12px;">${esc(m.user_id || '-')}</td>
                        </tr>
                      `;
                    }).join('')}
                  </tbody>
                </table>
              </div>
            `;
          }
        } else {
          if (!pendingList.length) {
            tableHtml = '<div style="padding:20px; text-align:center; color:var(--muted);">Hiện không có lời mời nào đang chờ (Pending) trên Canva.</div>';
          } else {
            tableHtml = `
              <div class="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th style="width:60px;">STT</th>
                      <th>Email Đang Chờ Chấp Nhận</th>
                      <th>Vai Trò Đã Mời</th>
                      <th>Mã Lời Mời (Token)</th>
                      <th style="text-align:right;">Thao Tác</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${pendingList.map((p, idx) => `
                      <tr>
                        <td style="color:var(--muted); font-weight:600;">#${idx + 1}</td>
                        <td style="font-family:monospace; color:#fbbf24; font-weight:600;">${esc(p.email)}</td>
                        <td>${roleBadge(p.role)}</td>
                        <td style="font-family:monospace; color:var(--muted); font-size:12px;">${esc(p.token || '-')}</td>
                        <td style="text-align:right;">
                          <button class="btn btn-danger btn-sm" onclick="revokeCanvaPending(${t.id}, '${esc(p.email)}')">🗑 Thu hồi lời mời trên Canva</button>
                        </td>
                      </tr>
                    `).join('')}
                  </tbody>
                </table>
              </div>
            `;
          }
        }

        return `
          <div class="card">
            <div class="team-header">
              <div>
                <div class="team-title">
                  <span>${esc(t.team_name || 'Canva Team')}</span>
                  ${t.ops_paused
                    ? '<span class="badge badge-red">ĐANG TẠM DỪNG (OPS PAUSED)</span>'
                    : '<span class="badge badge-green">ĐANG MỞ BÁN</span>'}
                  <span class="badge badge-blue">Pool: ${esc(t.pool)}</span>
                </div>
                <div class="team-meta">
                  <span>Brand ID: <code>${esc(t.external_team_id)}</code></span>
                  <span>Chủ sở hữu: <strong>${esc(sess.owner_email || sess.label || '-')}</strong></span>
                  <span>Đồng bộ lúc: ${esc(t.profile_synced_at ? new Date(t.profile_synced_at).toLocaleString('vi-VN') : '-')}</span>
                </div>
              </div>
              <div style="display:flex; gap:8px;">
                <button class="btn btn-outline btn-sm" onclick="scanAllFromCanva()">🔄 Quét lại từ Canva</button>
                <button class="btn ${t.ops_paused ? 'btn-success' : 'btn-danger'} btn-sm" onclick="toggleOpsPause(${t.id}, ${!t.ops_paused})">
                  ${t.ops_paused ? '▶ Mở bán lại Team' : '⏸ Tạm dừng bán'}
                </button>
              </div>
            </div>

            <!-- Progress bar -->
            <div class="seat-bar-wrap">
              <div class="seat-stats">
                <div>
                  <span style="color:#60a5fa;">● Đã vào Team: <strong>${memCount} thành viên</strong></span>
                  <span style="margin-left:16px; color:#fbbf24;">● Đang chờ (Pending): <strong>${penCount} lời mời</strong></span>
                  <span style="margin-left:16px; color:#34d399;">● Ghế trống còn lại: <strong>${freeCount} ghế</strong></span>
                </div>
                <div>Tổng số ghế tối đa (Canva Capacity): <strong>${cap} ghế</strong></div>
              </div>
              <div class="progress-track">
                <div class="progress-members" style="width:${memPct}%" title="Members: ${memCount}"></div>
                <div class="progress-pending" style="width:${penPct}%" title="Pending: ${penCount}"></div>
              </div>
            </div>

            <!-- Tabs & Filter -->
            <div class="tabs">
              <div class="tab-group">
                <button class="tab-btn ${tab === 'members' ? 'active' : ''}" onclick="switchTeamTab(${t.id}, 'members')">
                  👤 Danh sách Thành viên (${memCount})
                </button>
                <button class="tab-btn ${tab === 'pending' ? 'active' : ''}" onclick="switchTeamTab(${t.id}, 'pending')">
                  ⏳ Lời mời đang chờ trên Canva (${penCount})
                </button>
              </div>
              <input
                type="text"
                class="search-input"
                placeholder="🔍 Tìm kiếm theo tên, email hoặc vai trò..."
                value="${esc(searchByTeam[t.id] || '')}"
                oninput="filterTeamRoster(${t.id}, this.value)"
              />
            </div>

            ${tableHtml}
          </div>
        `;
      }).join('');
    }

    function renderInvites(invites) {
      const tbody = document.getElementById('invitesTableBody');
      if (!invites.length) {
        tbody.innerHTML = '<tr><td colspan="10" style="text-align:center; color:var(--muted); padding:20px;">Chưa có đơn hàng / lời mời nào trong hệ thống.</td></tr>';
        return;
      }
      tbody.innerHTML = invites.map(inv => {
        const joinText = inv.joined_at
          ? `<span style="color:#34d399; font-weight:600; font-size:12px;">🕒 ${new Date(inv.joined_at).toLocaleString('vi-VN')}</span>`
          : (inv.status === 'joined'
              ? '<span style="color:#34d399; font-weight:600; font-size:12px;">🕒 Đã vào</span>'
              : '<span style="color:var(--muted);">-</span>');
        return `
          <tr>
            <td style="color:var(--muted);">#${inv.id}</td>
            <td style="font-weight:700; font-family:monospace;">${esc(inv.order_code)}</td>
            <td style="font-family:monospace; color:#38bdf8;">${esc(inv.email || inv.email_masked)}</td>
            <td><span class="badge badge-gray">${esc(inv.pool)}</span> ${inv.team_id ? ('· Team #' + inv.team_id) : ''}</td>
            <td>${statusBadge(inv.status)}</td>
            <td><span class="badge ${inv.hold_state === 'held' ? 'badge-amber' : 'badge-gray'}">${esc(inv.hold_state || '-')} (${esc(inv.hold_reason || '-')})</span></td>
            <td>${joinText}</td>
            <td>${inv.worker_attempts || 0} / 3</td>
            <td style="color:#fca5a5; font-size:12px; font-family:monospace;">${esc(inv.failure_reason || inv.last_error || '-')}</td>
            <td>
              ${inv.status !== 'joined' && inv.status !== 'cancelled' ? `
                <button class="btn btn-outline btn-sm" onclick="resolveInvite('${esc(inv.order_code)}', 'joined')">✔ Xác nhận Đã vào</button>
              ` : '-'}
            </td>
          </tr>
        `;
      }).join('');
    }

    function switchTeamTab(teamId, tab) {
      activeTabByTeam[teamId] = tab;
      loadDashboard(false);
    }

    function filterTeamRoster(teamId, val) {
      searchByTeam[teamId] = val;
      loadDashboard(false);
    }

    async function scanAllFromCanva() {
      const btn = document.getElementById('btnScanAll');
      btn.disabled = true;
      btn.textContent = '⏳ Đang quét trực tiếp từ Canva...';
      try {
        await fetch('/admin/teams/scan-all', { method: 'POST' });
        await loadDashboard(false);
      } finally {
        btn.disabled = false;
        btn.textContent = '⚡ Quét đồng bộ trực tiếp từ Canva';
      }
    }

    async function toggleOpsPause(teamId, pause) {
      await fetch(`/admin/teams/${teamId}/ops-pause`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ops_paused: pause, reason: 'Thao tác từ Admin Dashboard' }),
      });
      await loadDashboard(false);
    }

    async function revokeCanvaPending(teamId, email) {
      if (!confirm(`Bạn có chắc muốn thu hồi lời mời đang chờ của "${email}" trực tiếp trên Canva không?`)) return;
      await fetch(`/admin/teams/${teamId}/pending/delete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email }),
      });
      await scanAllFromCanva();
    }

    async function resolveInvite(orderCode, resolution) {
      await fetch(`/admin/invites/${encodeURIComponent(orderCode)}/resolve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resolution, note: 'Admin xác nhận trên Dashboard' }),
      });
      await loadDashboard(false);
    }

    document.getElementById('quickForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const alertBox = document.getElementById('quickAlert');
      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = '⏳ Đang nạp Cookie và quét thông tin Team từ Canva...';
      const fd = new FormData(e.target);
      const res = await fetch('/admin/sessions/import-form', { method: 'POST', body: fd });
      const data = await res.json();
      if (!res.ok) {
        alertBox.className = 'alert show alert-err';
        alertBox.textContent = '❌ Lỗi nạp Cookie: ' + (data.detail || JSON.stringify(data));
        return;
      }
      const sc = data.team_scan || {};
      alertBox.className = 'alert show alert-ok';
      alertBox.innerHTML = `✅ <strong>Nạp thành công!</strong> Đội: <strong>${esc(sc.team_name || data.external_team_id)}</strong> · Tổng ghế: <strong>${sc.capacity_detected ?? '-'}</strong> · Thành viên hiện tại: <strong>${sc.members_count ?? '-'}</strong> · Đang chờ: <strong>${sc.pending_count ?? '-'}</strong> · Còn trống: <strong>${sc.free_seats ?? '-'} ghế</strong>`;
      await loadDashboard(false);
    });

    document.getElementById('testInviteForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const alertBox = document.getElementById('inviteAlert');
      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = '⏳ Đang tiếp nhận đơn và gửi lời mời lên Canva...';
      const fd = new FormData(e.target);
      const res = await fetch('/admin/test-invite', { method: 'POST', body: fd });
      const data = await res.json();
      if (!res.ok) {
        alertBox.className = 'alert show alert-err';
        alertBox.textContent = '❌ Không thể tạo đơn: ' + (data.detail || JSON.stringify(data));
        return;
      }
      const tick = (data.worker_tick && data.worker_tick[0]) || {};
      if (tick.outcome === 'invited') {
        alertBox.className = 'alert show alert-ok';
        alertBox.textContent = `✅ Đã gửi lời mời thành công cho đơn ${tick.order_code}!`;
      } else {
        alertBox.className = 'alert show alert-err';
        alertBox.textContent = `⚠️ Đơn ${tick.order_code || ''} đã vào hàng đợi nhưng bước gọi Canva trả về: ${tick.outcome || 'queued'} (Kiểm tra cột Chi Tiết / Lỗi bên dưới).`;
      }
      await loadDashboard(false);
    });

    loadDashboard(false);
  </script>
</body>
</html>
"""


def create_admin_app() -> FastAPI:
    admin = FastAPI(title="vhps-canva-admin-ui")

    @admin.get("/", response_class=HTMLResponse)
    @admin.get("/admin", response_class=HTMLResponse)
    async def admin_home() -> HTMLResponse:
        return HTMLResponse(_ADMIN_HTML)

    @admin.get("/admin/sessions")
    async def list_sessions(conn: sqlite3.Connection = Depends(get_db)) -> dict:
        rows = conn.execute(
            """
            SELECT id, label, owner_email, owner_name, session_status,
                   health, health_note, last_keepalive_at, enabled, updated_at
              FROM accounts
             ORDER BY id ASC
            """
        ).fetchall()
        return {"sessions": [dict(r) for r in rows]}

    @admin.post("/admin/sessions/import")
    async def import_session_endpoint(
        req: SessionImportRequest,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        try:
            res = import_account_session(
                conn,
                label=req.label,
                raw_cookie=req.raw_cookie,
                owner_email=req.owner_email,
                owner_name=req.owner_name,
                from_sheet=False,
            )
        except CookieValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        with write_txn(conn) as txn:
            txn.execute(
                "INSERT INTO audit (account_id, kind, detail) VALUES (?, 'session_import', ?)",
                (res["account_id"], json.dumps({"label": req.label, "action": res["action"]})),
            )
        return {
            "status": "ok",
            "account_id": res["account_id"],
            "action": res["action"],
            "detected_brand_id": res.get("detected_brand_id"),
        }

    @admin.post("/admin/sessions/import-form")
    async def import_session_form_endpoint(
        raw_cookie: str = Form(...),
        external_team_id: str | None = Form(default=None),
        label: str | None = Form(default=None),
        owner_email: str | None = Form(default=None),
        owner_name: str | None = Form(default=None),
        pool: str = Form(default="canva_default"),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        """Form-based import so raw cookies containing `"` (like `g_state={...}`) never break JSON."""
        try:
            parsed_cookies = parse_canva_cookies(raw_cookie)
        except CookieValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        detected_brand = parsed_cookies.get("CB") or parsed_cookies.get("CBID")
        if not detected_brand and parsed_cookies.get("CAU"):
            try:
                import base64
                cau = parsed_cookies["CAU"]
                padded = cau + "=" * (-len(cau) % 4)
                obj = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
                if isinstance(obj, dict) and isinstance(obj.get("B"), str):
                    detected_brand = obj["B"]
            except Exception:
                pass

        typed_brand = (external_team_id or "").strip()
        brand_id = typed_brand or detected_brand

        # Auto-resolve label if not provided
        final_label = (label or "").strip()
        if not final_label:
            if brand_id:
                existing_team = conn.execute(
                    "SELECT account_id FROM teams WHERE external_team_id = ?", (brand_id,)
                ).fetchone()
                if existing_team and existing_team["account_id"]:
                    acc = conn.execute(
                        "SELECT label FROM accounts WHERE id = ?", (existing_team["account_id"],)
                    ).fetchone()
                    if acc and acc["label"]:
                        final_label = acc["label"]
            if not final_label:
                final_label = f"team_{brand_id}" if brand_id else f"account_{int(datetime.now(timezone.utc).timestamp())}"

        try:
            res = import_account_session(
                conn,
                label=final_label,
                raw_cookie=raw_cookie,
                owner_email=owner_email,
                owner_name=owner_name,
                from_sheet=False,
            )
        except CookieValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        team_id = None
        rev = None
        now = _now()

        with write_txn(conn) as txn:
            txn.execute(
                "INSERT INTO audit (account_id, kind, detail) VALUES (?, 'session_import', ?)",
                (res["account_id"], json.dumps({"label": final_label, "action": res["action"]})),
            )
            if brand_id:
                cur = txn.execute(
                    """
                    INSERT INTO teams
                        (account_id, external_team_id, team_name, pool,
                         sheet_enabled, ops_paused, health, profile_synced_at, updated_at)
                    VALUES (?, ?, ?, ?, 1, 0, 'ok', ?, ?)
                    ON CONFLICT(external_team_id) WHERE external_team_id IS NOT NULL DO UPDATE SET
                        account_id = excluded.account_id,
                        team_name = COALESCE(teams.team_name, excluded.team_name),
                        pool = excluded.pool,
                        sheet_enabled = 1,
                        health = 'ok',
                        profile_synced_at = excluded.profile_synced_at,
                        updated_at = excluded.updated_at
                    RETURNING id
                    """,
                    (
                        res["account_id"],
                        brand_id,
                        owner_name or final_label,
                        pool or "canva_default",
                        now,
                        now,
                    ),
                )
                team_id = cur.fetchone()[0]
                rev = bump_inventory_revision(txn)

        scan_summary = None
        if team_id and brand_id:
            try:
                t_row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
                _scan_and_cache_team(conn, t_row)
                t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
                scan_summary = {
                    "team_name": t_after["team_name"],
                    "capacity_detected": t_after["capacity_detected"],
                    "members_count": t_after["members_count"],
                    "pending_count": t_after["pending_count"],
                    "free_seats": team_free_seats(conn, t_after),
                }
            except Exception as exc:
                scan_summary = {"scan_error": str(exc)}

        return {
            "status": "ok",
            "account_id": res["account_id"],
            "action": res["action"],
            "detected_brand_id": res.get("detected_brand_id"),
            "team_id": team_id,
            "external_team_id": brand_id,
            "inventory_revision": rev,
            "team_scan": scan_summary,
        }

    @admin.post("/admin/teams/scan-all")
    async def admin_scan_all_teams(conn: sqlite3.Connection = Depends(get_db)) -> dict:
        """Scan all enabled teams directly on Canva to sync real `capacity_detected`, `members`, and `pending`."""
        rows = conn.execute("SELECT * FROM teams ORDER BY id ASC").fetchall()
        scanned = []
        for t in rows:
            if not t["external_team_id"]:
                continue
            roster = _scan_and_cache_team(conn, t)
            t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (t["id"],)).fetchone()
            scanned.append(
                {
                    "team_id": t["id"],
                    "external_team_id": t["external_team_id"],
                    "team_name": t_after["team_name"],
                    "capacity_detected": t_after["capacity_detected"],
                    "members_count": len(roster["members"]),
                    "pending_count": len(roster["pending"]),
                    "free_seats": team_free_seats(conn, t_after),
                }
            )
        return {"status": "ok", "scanned": scanned}

    @admin.post("/admin/teams/{team_id}/pending/delete")
    async def delete_team_pending_invite(
        team_id: int,
        req: DeletePendingRequest,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        """Revoke a pending invitation directly on Canva from the Admin Dashboard."""
        from worker.canva_client import TeamSnapshot  # ensures tools/ is on sys.path
        from worker.reconcile import _load_account_cookies
        import invite_lib

        t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if t is None or not t["external_team_id"]:
            raise HTTPException(status_code=404, detail="team_not_found")
        cookies = _load_account_cookies(conn, int(t["account_id"]))
        status_code = invite_lib.delete(t["external_team_id"], req.email.strip(), cookies)
        _scan_and_cache_team(conn, t)
        return {"status": "ok", "canva_status": status_code}

    @admin.post("/admin/test-invite")
    async def admin_test_invite(
        order_code: str = Form(...),
        email: str = Form(...),
        pool: str = Form(default="canva_default"),
        attempt: int = Form(default=1),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        """Admit an order and immediately execute one worker tick to send the Canva invite."""
        from app.service import invites as invites_svc
        from app.service.invites import AdmissionError
        from worker.runner import run_worker_tick

        with write_txn(conn) as txn:
            txn.execute(
                """
                UPDATE invites
                   SET status = 'queued',
                       worker_attempts = 0,
                       failure_reason = NULL,
                       last_error = NULL
                 WHERE order_code = ? AND attempt = ? AND status = 'failed'
                """,
                (order_code.strip(), attempt),
            )

        try:
            admit_res = invites_svc.admit(
                conn,
                order_code=order_code.strip(),
                email=email.strip().lower(),
                attempt=attempt,
                pool=pool.strip(),
            )
        except AdmissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        worker_summary = run_worker_tick(conn)
        detail = invites_svc.get_detail(conn, order_code.strip())
        for t in conn.execute("SELECT * FROM teams WHERE external_team_id IS NOT NULL").fetchall():
            try:
                _scan_and_cache_team(conn, t)
            except Exception:
                pass
        return {
            "admission": admit_res,
            "worker_tick": worker_summary["processed"],
            "invite_detail": detail,
        }

    @admin.get("/admin/teams")
    async def list_teams(
        include_roster: bool = Query(default=False),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        rows = conn.execute("SELECT * FROM teams ORDER BY id ASC").fetchall()
        teams_out = []
        for r in rows:
            tid = int(r["id"])
            roster = None
            if include_roster:
                roster = _TEAM_ROSTER_CACHE.get(tid)
                if roster is None and r["external_team_id"]:
                    try:
                        roster = _scan_and_cache_team(conn, r)
                        r = conn.execute("SELECT * FROM teams WHERE id = ?", (tid,)).fetchone()
                    except Exception:
                        roster = {"members": [], "pending": [], "synced_at": None}

            item = {
                "id": r["id"],
                "account_id": r["account_id"],
                "external_team_id": r["external_team_id"],
                "team_name": r["team_name"],
                "plan_name": r["plan_name"],
                "pool": r["pool"],
                "capacity_detected": r["capacity_detected"],
                "capacity_override": r["capacity_override"],
                "members_count": r["members_count"],
                "pending_count": r["pending_count"],
                "free_seats": team_free_seats(conn, r),
                "sheet_enabled": bool(r["sheet_enabled"]),
                "ops_paused": bool(r["ops_paused"]),
                "health": r["health"],
                "profile_synced_at": r["profile_synced_at"],
            }
            if include_roster:
                item["roster"] = roster
            teams_out.append(item)
        return {"teams": teams_out}

    @admin.post("/admin/teams")
    async def create_or_update_team(
        req: TeamCreateRequest,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        acc = conn.execute("SELECT id FROM accounts WHERE id = ?", (req.account_id,)).fetchone()
        if acc is None:
            raise HTTPException(status_code=404, detail="account_not_found")

        now = _now()
        enabled_int = 1 if req.sheet_enabled else 0
        with write_txn(conn) as txn:
            cur = txn.execute(
                """
                INSERT INTO teams
                    (account_id, external_team_id, team_name, pool, capacity_detected,
                     sheet_enabled, ops_paused, health, profile_synced_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, 'ok', ?, ?)
                ON CONFLICT(external_team_id) WHERE external_team_id IS NOT NULL DO UPDATE SET
                    account_id = excluded.account_id,
                    team_name = excluded.team_name,
                    pool = excluded.pool,
                    capacity_detected = excluded.capacity_detected,
                    sheet_enabled = excluded.sheet_enabled,
                    health = 'ok',
                    profile_synced_at = excluded.profile_synced_at,
                    updated_at = excluded.updated_at
                RETURNING id
                """,
                (
                    req.account_id,
                    req.external_team_id,
                    req.team_name,
                    req.pool,
                    req.capacity_detected,
                    enabled_int,
                    now,
                    now,
                ),
            )
            team_id = cur.fetchone()[0]
            rev = bump_inventory_revision(txn)

        return {"status": "ok", "team_id": team_id, "inventory_revision": rev}

    @admin.post("/admin/teams/{team_id}/ops-pause")
    async def toggle_team_ops_pause(
        team_id: int,
        req: OpsPauseRequest,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if team is None:
            raise HTTPException(status_code=404, detail="team_not_found")

        new_val = 1 if req.ops_paused else 0
        now = _now()
        with write_txn(conn) as txn:
            txn.execute(
                "UPDATE teams SET ops_paused = ?, updated_at = ? WHERE id = ?",
                (new_val, now, team_id),
            )
            revision = bump_inventory_revision(txn)
            txn.execute(
                "INSERT INTO audit (account_id, team_id, kind, detail) VALUES (?, ?, 'ops_paused_toggle', ?)",
                (
                    team["account_id"],
                    team_id,
                    json.dumps({"ops_paused": req.ops_paused, "reason": req.reason}),
                ),
            )

        outbox.emit(
            conn,
            EventType.INVENTORY_CHANGED,
            f"TEAM-{team_id}",
            pool=team["pool"],
            team_ref=str(team_id),
            detail={
                "pool": team["pool"],
                "inventory_revision": revision,
                "reason": "ops_paused" if req.ops_paused else "ops_unpaused",
            },
        )
        return {
            "team_id": team_id,
            "ops_paused": req.ops_paused,
            "inventory_revision": revision,
        }

    @admin.post("/admin/sessions/{account_id}/pause-all-teams")
    async def pause_all_account_teams(
        account_id: int,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        teams = conn.execute(
            "SELECT * FROM teams WHERE account_id = ?", (account_id,)
        ).fetchall()
        if not teams:
            raise HTTPException(status_code=404, detail="no_teams_for_account")

        now = _now()
        pools = sorted({t["pool"] for t in teams})
        with write_txn(conn) as txn:
            txn.execute(
                "UPDATE teams SET ops_paused = 1, updated_at = ? WHERE account_id = ?",
                (now, account_id),
            )
            revision = bump_inventory_revision(txn)
            txn.execute(
                "INSERT INTO audit (account_id, kind, detail) VALUES (?, 'pause_all_teams', ?)",
                (account_id, json.dumps({"team_ids": [t["id"] for t in teams]})),
            )

        for pool in pools:
            outbox.emit(
                conn,
                EventType.INVENTORY_CHANGED,
                f"ACC-{account_id}",
                pool=pool,
                detail={
                    "pool": pool,
                    "inventory_revision": revision,
                    "reason": "ops_paused",
                },
            )
        return {
            "account_id": account_id,
            "paused_teams": len(teams),
            "inventory_revision": revision,
        }

    @admin.get("/admin/invites")
    async def list_invites(
        reveal: bool = Query(default=False),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        rows = conn.execute(
            """
            SELECT i.*, r.hold_state, r.hold_reason, r.release_reason
              FROM invites i
              LEFT JOIN order_reservations r ON r.order_code = i.order_code
             ORDER BY i.id DESC
            """
        ).fetchall()
        items = []
        for r in rows:
            entry = {
                "id": r["id"],
                "order_code": r["order_code"],
                "attempt": r["attempt"],
                "invite_round": r["invite_round"],
                "email_masked": mask_email(r["email"]),
                "pool": r["pool"],
                "team_id": r["team_id"],
                "status": r["status"],
                "worker_attempts": r["worker_attempts"],
                "last_error": r["last_error"],
                "failure_reason": r["failure_reason"],
                "hold_state": r["hold_state"],
                "hold_reason": r["hold_reason"],
                "release_reason": r["release_reason"],
                "joined_at": r["joined_at"],
                "created_at": r["created_at"],
            }
            if reveal:
                entry["email"] = r["email"]
            items.append(entry)
        return {"invites": items}

    @admin.post("/admin/invites/{order_code}/resolve")
    async def manual_resolve_invite(
        order_code: str,
        req: ManualResolveRequest,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        inv = conn.execute(
            "SELECT * FROM invites WHERE order_code = ? ORDER BY attempt DESC LIMIT 1",
            (order_code,),
        ).fetchone()
        if inv is None:
            raise HTTPException(status_code=404, detail="order_not_found")

        now = _now()
        if req.resolution == "joined":
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'joined',
                           joined_at = ?,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now, now, inv["id"]),
                )
                txn.execute(
                    "INSERT INTO audit (invite_id, team_id, kind, detail) VALUES (?, ?, 'manual_resolve', ?)",
                    (
                        inv["id"],
                        inv["team_id"],
                        json.dumps({"resolution": "joined", "note": req.note}),
                    ),
                )
            fulfill_hold(conn, order_code)
            outbox.emit(
                conn,
                EventType.INVITE_JOINED,
                order_code,
                pool=inv["pool"],
                attempt=inv["attempt"],
                invite_round=inv["invite_round"],
                email=inv["email"],
                team_ref=str(inv["team_id"]) if inv["team_id"] else None,
                detail={"manual_resolve": True},
            )
            return {"order_code": order_code, "status": "joined"}

        if req.resolution == "not_joined_expired":
            with write_txn(conn) as txn:
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'expired',
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now, inv["id"]),
                )
                txn.execute(
                    """
                    UPDATE order_reservations
                       SET hold_state = 'held',
                           hold_reason = 'expired_choice',
                           team_id = NULL,
                           updated_at = ?
                     WHERE order_code = ?
                    """,
                    (now, order_code),
                )
                bump_inventory_revision(txn)
                txn.execute(
                    "INSERT INTO audit (invite_id, team_id, kind, detail) VALUES (?, ?, 'manual_resolve', ?)",
                    (
                        inv["id"],
                        inv["team_id"],
                        json.dumps({"resolution": "not_joined_expired", "note": req.note}),
                    ),
                )
            outbox.emit(
                conn,
                EventType.INVITE_EXPIRED,
                order_code,
                pool=inv["pool"],
                attempt=inv["attempt"],
                invite_round=inv["invite_round"],
                email=inv["email"],
                team_ref=str(inv["team_id"]) if inv["team_id"] else None,
                detail={"manual_resolve": True},
            )
            return {"order_code": order_code, "status": "expired"}

        raise HTTPException(status_code=400, detail="invalid_resolution")

    return admin


admin_app = create_admin_app()
app = admin_app
