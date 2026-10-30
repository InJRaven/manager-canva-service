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
import asyncio
import os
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
  <title>VHPS Canva Multi-Team — Hệ thống Quản trị Không Trọng Lực (Antigravity)</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg-space: #070a13;
      --bg-gradient: radial-gradient(circle at 10% 20%, rgba(56, 189, 248, 0.08) 0%, transparent 40%),
                         radial-gradient(circle at 90% 15%, rgba(139, 92, 246, 0.09) 0%, transparent 40%),
                         radial-gradient(circle at 50% 85%, rgba(16, 185, 129, 0.06) 0%, transparent 50%),
                         #070a13;
      --glass-surface: rgba(17, 24, 39, 0.65);
      --glass-surface-hover: rgba(26, 36, 61, 0.75);
      --glass-surface-subtle: rgba(15, 23, 42, 0.5);
      --glass-border: rgba(255, 255, 255, 0.08);
      --glass-border-bright: rgba(255, 255, 255, 0.16);
      --glass-border-glow: rgba(56, 189, 248, 0.35);
      
      --text-main: #f8fafc;
      --text-muted: #94a3b8;
      --text-dim: #64748b;
      
      --cyan: #38bdf8;
      --blue: #3b82f6;
      --indigo: #6366f1;
      --purple: #a855f7;
      --emerald: #10b981;
      --amber: #f59e0b;
      --rose: #f43f5e;
      
      --shadow-float: 0 16px 36px -10px rgba(0, 0, 0, 0.6), 0 0 24px -6px rgba(56, 189, 248, 0.08);
      --shadow-hover: 0 24px 48px -12px rgba(0, 0, 0, 0.8), 0 0 32px -4px rgba(56, 189, 248, 0.25);
      --shadow-modal: 0 30px 60px -15px rgba(0, 0, 0, 0.85), 0 0 40px rgba(99, 102, 241, 0.2);
    }

    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: 'Plus Jakarta Sans', system-ui, -apple-system, sans-serif;
      background: var(--bg-gradient);
      background-attachment: fixed;
      color: var(--text-main);
      line-height: 1.5;
      display: flex;
      min-height: 100vh;
      overflow-x: hidden;
      perspective: 1200px;
    }
    code, pre {
      font-family: 'JetBrains Mono', monospace;
    }

    /* Ambient Spatial Background Grid */
    body::before {
      content: '';
      position: fixed;
      inset: 0;
      background-image: 
        linear-gradient(to right, rgba(255, 255, 255, 0.015) 1px, transparent 1px),
        linear-gradient(to bottom, rgba(255, 255, 255, 0.015) 1px, transparent 1px);
      background-size: 48px 48px;
      pointer-events: none;
      z-index: 0;
    }

    /* Antigravity Glass Sidebar */
    .sidebar {
      width: 268px;
      background: rgba(10, 15, 29, 0.72);
      backdrop-filter: blur(24px);
      -webkit-backdrop-filter: blur(24px);
      border-right: 1px solid var(--glass-border);
      display: flex;
      flex-direction: column;
      flex-shrink: 0;
      position: fixed;
      top: 0;
      bottom: 0;
      left: 0;
      z-index: 100;
      box-shadow: 4px 0 24px rgba(0, 0, 0, 0.4);
    }
    .brand-section {
      padding: 24px 20px;
      border-bottom: 1px solid var(--glass-border);
      display: flex;
      align-items: center;
      gap: 14px;
    }
    .brand-icon {
      width: 42px;
      height: 42px;
      border-radius: 12px;
      background: linear-gradient(135deg, #06b6d4, #3b82f6, #8b5cf6);
      display: flex;
      align-items: center;
      justify-content: center;
      font-weight: 800;
      font-size: 21px;
      color: #fff;
      box-shadow: 0 8px 20px rgba(56, 189, 248, 0.35);
      animation: floatLogo 5s ease-in-out infinite;
    }
    @keyframes floatLogo {
      0%, 100% { transform: translateY(0) rotate(0deg); }
      50% { transform: translateY(-4px) rotate(1.5deg); }
    }
    .brand-text h1 {
      font-size: 15px;
      font-weight: 800;
      margin: 0;
      letter-spacing: -0.3px;
      color: #fff;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .brand-text span {
      font-size: 11px;
      color: #38bdf8;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.6px;
      display: block;
      margin-top: 1px;
    }

    .nav-menu {
      padding: 20px 14px;
      display: flex;
      flex-direction: column;
      gap: 7px;
      flex-grow: 1;
      overflow-y: auto;
    }
    .nav-label {
      font-size: 11px;
      text-transform: uppercase;
      color: var(--text-dim);
      font-weight: 700;
      letter-spacing: 0.8px;
      padding: 12px 12px 4px;
    }
    .nav-btn {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 11px 14px;
      border-radius: 10px;
      color: var(--text-muted);
      text-decoration: none;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.25s cubic-bezier(0.16, 1, 0.3, 1);
      border: 1px solid transparent;
      background: transparent;
      width: 100%;
      text-align: left;
    }
    .nav-btn:hover {
      background: rgba(255, 255, 255, 0.04);
      color: #fff;
      transform: translateX(3px);
    }
    .nav-btn.active {
      background: linear-gradient(90deg, rgba(56, 189, 248, 0.14), rgba(99, 102, 241, 0.14));
      color: #38bdf8;
      border-color: rgba(56, 189, 248, 0.35);
      font-weight: 700;
      box-shadow: 0 4px 16px rgba(56, 189, 248, 0.12);
    }
    .nav-btn svg {
      width: 18px;
      height: 18px;
      flex-shrink: 0;
    }
    .nav-badge {
      margin-left: auto;
      background: rgba(15, 23, 42, 0.8);
      border: 1px solid var(--glass-border);
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      color: var(--text-muted);
    }
    .nav-btn.active .nav-badge {
      background: #3b82f6;
      color: #fff;
      border-color: #3b82f6;
      box-shadow: 0 0 10px rgba(59, 130, 246, 0.5);
    }

    .sidebar-footer {
      padding: 16px;
      border-top: 1px solid var(--glass-border);
      background: rgba(10, 15, 29, 0.4);
    }
    .status-pill-card {
      background: rgba(17, 24, 39, 0.6);
      border: 1px solid var(--glass-border);
      border-radius: 10px;
      padding: 11px 13px;
      font-size: 12px;
      backdrop-filter: blur(10px);
    }
    .status-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 5px;
    }
    .status-row:last-child { margin-bottom: 0; }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--emerald);
      display: inline-block;
      box-shadow: 0 0 10px var(--emerald);
      animation: pulseDot 2s infinite ease-in-out;
    }
    @keyframes pulseDot {
      0%, 100% { opacity: 1; transform: scale(1); }
      50% { opacity: 0.6; transform: scale(0.85); }
    }

    /* Main Container with Spatial Layering */
    .main-wrapper {
      margin-left: 268px;
      flex-grow: 1;
      display: flex;
      flex-direction: column;
      min-width: 0;
      position: relative;
      z-index: 10;
    }
    .topbar {
      height: 72px;
      background: rgba(10, 15, 29, 0.72);
      backdrop-filter: blur(24px);
      -webkit-backdrop-filter: blur(24px);
      border-bottom: 1px solid var(--glass-border);
      padding: 0 36px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      position: sticky;
      top: 0;
      z-index: 90;
      box-shadow: 0 4px 20px rgba(0, 0, 0, 0.25);
    }
    .page-title h2 {
      font-size: 18px;
      font-weight: 800;
      margin: 0;
      color: #fff;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .page-title p {
      font-size: 12px;
      color: var(--text-muted);
      margin: 3px 0 0;
    }
    .top-actions {
      display: flex;
      align-items: center;
      gap: 11px;
    }

    /* Buttons with Glass & Neon Glow */
    .btn {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 9px 16px;
      border-radius: 9px;
      font-size: 13px;
      font-weight: 600;
      border: 1px solid transparent;
      cursor: pointer;
      transition: all 0.25s cubic-bezier(0.16, 1, 0.3, 1);
      color: #fff;
      background: linear-gradient(135deg, #2563eb, #3b82f6);
      box-shadow: 0 4px 14px rgba(37, 99, 235, 0.3);
    }
    .btn:hover {
      background: linear-gradient(135deg, #1d4ed8, #2563eb);
      transform: translateY(-2px);
      box-shadow: 0 8px 24px rgba(37, 99, 235, 0.45);
    }
    .btn-outline {
      background: rgba(17, 24, 39, 0.6);
      border-color: var(--glass-border-bright);
      color: var(--text-main);
      box-shadow: none;
      backdrop-filter: blur(10px);
    }
    .btn-outline:hover {
      background: rgba(30, 41, 59, 0.8);
      border-color: #38bdf8;
      color: #fff;
      transform: translateY(-2px);
      box-shadow: 0 6px 18px rgba(0, 0, 0, 0.3);
    }
    .btn-success {
      background: linear-gradient(135deg, #059669, #10b981);
      box-shadow: 0 4px 14px rgba(16, 185, 129, 0.3);
    }
    .btn-success:hover {
      background: linear-gradient(135deg, #047857, #059669);
      box-shadow: 0 8px 24px rgba(16, 185, 129, 0.45);
    }
    .btn-danger {
      background: linear-gradient(135deg, #dc2626, #ef4444);
      box-shadow: 0 4px 14px rgba(239, 68, 68, 0.3);
    }
    .btn-danger:hover {
      background: linear-gradient(135deg, #b91c1c, #dc2626);
      box-shadow: 0 8px 24px rgba(239, 68, 68, 0.45);
    }
    .btn-purple {
      background: linear-gradient(135deg, #7c3aed, #a855f7);
      box-shadow: 0 4px 14px rgba(168, 85, 247, 0.3);
    }
    .btn-purple:hover {
      background: linear-gradient(135deg, #6d28d9, #9333ea);
      box-shadow: 0 8px 24px rgba(168, 85, 247, 0.45);
    }
    .btn-sm {
      padding: 7px 12px;
      font-size: 12px;
      border-radius: 7px;
    }

    /* Content Area */
    .content-area {
      padding: 32px 36px;
      flex-grow: 1;
    }
    .tab-panel {
      display: none;
    }
    .tab-panel.active {
      display: block;
      animation: panelEntrance 0.35s cubic-bezier(0.16, 1, 0.3, 1) forwards;
    }
    @keyframes panelEntrance {
      from { opacity: 0; transform: translateY(12px) scale(0.99); }
      to { opacity: 1; transform: translateY(0) scale(1); }
    }

    /* Glassmorphism Floating Cards */
    .card {
      background: var(--glass-surface);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      border: 1px solid var(--glass-border);
      border-top: 1px solid var(--glass-border-bright);
      border-radius: 16px;
      padding: 24px;
      margin-bottom: 24px;
      box-shadow: var(--shadow-float);
      transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1);
    }
    .card:hover {
      box-shadow: var(--shadow-hover);
      border-color: rgba(255, 255, 255, 0.12);
    }
    .card-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 20px;
    }
    .card-title {
      font-size: 16px;
      font-weight: 700;
      color: #fff;
      display: flex;
      align-items: center;
      gap: 10px;
    }

    /* KPI Grid - Floating Stat Pods */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 18px;
      margin-bottom: 26px;
    }
    .kpi-card {
      background: var(--glass-surface);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      border: 1px solid var(--glass-border);
      border-top: 1px solid var(--glass-border-bright);
      border-radius: 14px;
      padding: 20px 22px;
      position: relative;
      overflow: hidden;
      box-shadow: var(--shadow-float);
      transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1);
    }
    .kpi-card:hover {
      transform: translateY(-4px);
      box-shadow: var(--shadow-hover);
      border-color: rgba(56, 189, 248, 0.35);
    }
    .kpi-card::after {
      content: '';
      position: absolute;
      top: 0;
      left: 0;
      right: 0;
      height: 3px;
      background: linear-gradient(90deg, #38bdf8, #818cf8);
    }
    .kpi-card.green::after { background: linear-gradient(90deg, #10b981, #34d399); }
    .kpi-card.amber::after { background: linear-gradient(90deg, #f59e0b, #fbbf24); }
    .kpi-card.purple::after { background: linear-gradient(90deg, #a855f7, #c084fc); }
    .kpi-card.cyan::after { background: linear-gradient(90deg, #06b6d4, #38bdf8); }
    .kpi-label {
      font-size: 12px;
      color: var(--text-muted);
      font-weight: 600;
      margin-bottom: 8px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .kpi-val {
      font-size: 28px;
      font-weight: 800;
      color: #fff;
      line-height: 1.1;
      letter-spacing: -0.5px;
    }
    .kpi-sub {
      font-size: 11px;
      color: var(--text-dim);
      margin-top: 8px;
    }

    /* Filter & Search Toolbar */
    .toolbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 14px;
      margin-bottom: 22px;
      background: var(--glass-surface);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      border: 1px solid var(--glass-border);
      border-radius: 12px;
      padding: 14px 18px;
      box-shadow: var(--shadow-float);
    }
    .toolbar-left, .toolbar-right {
      display: flex;
      align-items: center;
      gap: 11px;
      flex-wrap: wrap;
    }
    .search-box {
      position: relative;
      min-width: 290px;
    }
    .search-box input {
      width: 100%;
      background: rgba(10, 15, 29, 0.75);
      border: 1px solid var(--glass-border);
      color: #fff;
      padding: 9px 12px 9px 36px;
      border-radius: 8px;
      font-size: 13px;
      outline: none;
      transition: all 0.2s;
    }
    .search-box input:focus {
      border-color: #38bdf8;
      box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.2);
    }
    .search-box svg {
      position: absolute;
      left: 11px;
      top: 50%;
      transform: translateY(-50%);
      width: 16px;
      height: 16px;
      color: var(--text-dim);
    }
    select.filter-select {
      background: rgba(10, 15, 29, 0.75);
      border: 1px solid var(--glass-border);
      color: var(--text-main);
      padding: 9px 14px;
      border-radius: 8px;
      font-size: 13px;
      cursor: pointer;
      outline: none;
    }
    select.filter-select:focus { border-color: #38bdf8; }

    /* Teams Grid View - Floating Pods */
    .teams-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(360px, 1fr));
      gap: 20px;
    }
    .team-card {
      background: var(--glass-surface);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      border: 1px solid var(--glass-border);
      border-top: 1px solid var(--glass-border-bright);
      border-radius: 14px;
      padding: 22px;
      transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1);
      position: relative;
      box-shadow: var(--shadow-float);
    }
    .team-card:hover {
      border-color: rgba(56, 189, 248, 0.45);
      transform: translateY(-6px);
      box-shadow: var(--shadow-hover);
    }
    .team-card.paused {
      opacity: 0.72;
      border-color: rgba(245, 158, 11, 0.35);
    }
    .team-top {
      display: flex;
      align-items: flex-start;
      gap: 14px;
      margin-bottom: 16px;
    }
    .team-avatar {
      width: 46px;
      height: 46px;
      border-radius: 12px;
      background: linear-gradient(135deg, rgba(30, 41, 59, 0.8), rgba(51, 65, 85, 0.8));
      border: 1px solid var(--glass-border-bright);
      color: #38bdf8;
      display: flex;
      align-items: center;
      justify-content: center;
      font-weight: 800;
      font-size: 19px;
      flex-shrink: 0;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
    }
    .team-meta {
      flex-grow: 1;
      min-width: 0;
    }
    .team-name {
      font-size: 16px;
      font-weight: 700;
      color: #fff;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .team-brand {
      font-size: 12px;
      color: var(--text-muted);
      margin-top: 4px;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .team-brand code {
      background: rgba(15, 23, 42, 0.8);
      border: 1px solid var(--glass-border);
      padding: 1px 7px;
      border-radius: 4px;
      color: #38bdf8;
      font-size: 11px;
    }

    .status-badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }
    .badge-ok { background: rgba(16, 185, 129, 0.15); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3); box-shadow: 0 0 10px rgba(16, 185, 129, 0.15); }
    .badge-paused { background: rgba(245, 158, 11, 0.15); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.3); box-shadow: 0 0 10px rgba(245, 158, 11, 0.15); }
    .badge-full { background: rgba(239, 68, 68, 0.15); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.3); box-shadow: 0 0 10px rgba(239, 68, 68, 0.15); }

    /* Neon Glowing Progress Bars */
    .capacity-bar-wrap {
      margin: 16px 0 12px;
    }
    .capacity-stats {
      display: flex;
      justify-content: space-between;
      font-size: 12px;
      font-weight: 600;
      margin-bottom: 7px;
    }
    .bar-track {
      height: 9px;
      background: rgba(10, 15, 29, 0.9);
      border-radius: 999px;
      overflow: hidden;
      display: flex;
      border: 1px solid rgba(255, 255, 255, 0.05);
    }
    .bar-members {
      background: linear-gradient(90deg, #38bdf8, #3b82f6);
      height: 100%;
      transition: width 0.4s cubic-bezier(0.16, 1, 0.3, 1);
      box-shadow: 0 0 10px rgba(56, 189, 248, 0.4);
    }
    .bar-pending {
      background: linear-gradient(90deg, #f59e0b, #f97316);
      height: 100%;
      transition: width 0.4s cubic-bezier(0.16, 1, 0.3, 1);
      box-shadow: 0 0 10px rgba(245, 158, 11, 0.4);
    }

    .team-details-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding-top: 14px;
      border-top: 1px solid var(--glass-border);
      font-size: 12px;
      color: var(--text-dim);
    }
    .team-actions {
      display: flex;
      gap: 8px;
      margin-top: 16px;
    }
    .team-actions .btn { flex: 1; justify-content: center; }

    /* Tables in Glass */
    .table-container {
      overflow-x: auto;
      border-radius: 12px;
      border: 1px solid var(--glass-border);
      background: var(--glass-surface);
      backdrop-filter: blur(20px);
      box-shadow: var(--shadow-float);
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      text-align: left;
    }
    th {
      background: rgba(10, 15, 29, 0.85);
      color: var(--text-muted);
      font-weight: 700;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.6px;
      padding: 13px 18px;
      border-bottom: 1px solid var(--glass-border);
    }
    td {
      padding: 14px 18px;
      border-bottom: 1px solid var(--glass-border);
      color: #cbd5e1;
    }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: rgba(255, 255, 255, 0.03); }

    /* Form Inputs */
    .form-group {
      margin-bottom: 18px;
    }
    label {
      display: block;
      font-size: 12px;
      font-weight: 600;
      color: #cbd5e1;
      margin-bottom: 7px;
    }
    input[type="text"], input[type="email"], input[type="password"], input[type="number"], textarea {
      width: 100%;
      padding: 11px 15px;
      border-radius: 9px;
      border: 1px solid var(--glass-border);
      background: rgba(10, 15, 29, 0.8);
      color: #fff;
      font-size: 13px;
      outline: none;
      transition: all 0.2s;
    }
    input:focus, textarea:focus {
      border-color: #38bdf8;
      box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.25);
    }
    .alert {
      padding: 13px 18px;
      border-radius: 10px;
      font-size: 13px;
      margin-top: 16px;
      display: none;
      backdrop-filter: blur(12px);
    }
    .alert.show { display: block; animation: panelEntrance 0.3s ease; }
    .alert-ok { background: rgba(16, 185, 129, 0.16); border: 1px solid rgba(16, 185, 129, 0.4); color: #6ee7b7; box-shadow: 0 0 20px rgba(16, 185, 129, 0.15); }
    .alert-err { background: rgba(239, 68, 68, 0.16); border: 1px solid rgba(239, 68, 68, 0.4); color: #fca5a5; box-shadow: 0 0 20px rgba(239, 68, 68, 0.15); }

    /* API Documentation Snippet Cards */
    .api-card {
      background: rgba(12, 18, 34, 0.7);
      border: 1px solid var(--glass-border);
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 20px;
      backdrop-filter: blur(12px);
    }
    .endpoint-badge {
      display: inline-block;
      font-size: 11px;
      font-weight: 800;
      padding: 3px 9px;
      border-radius: 5px;
      font-family: monospace;
      margin-right: 8px;
    }
    .badge-get { background: #0284c7; color: #fff; box-shadow: 0 0 10px rgba(2, 132, 199, 0.4); }
    .badge-post { background: #059669; color: #fff; box-shadow: 0 0 10px rgba(5, 150, 105, 0.4); }
    .code-block {
      background: rgba(5, 8, 17, 0.9);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 9px;
      padding: 15px;
      color: #38bdf8;
      font-size: 12px;
      overflow-x: auto;
      margin: 11px 0;
      position: relative;
    }
    .copy-btn {
      position: absolute;
      top: 9px;
      right: 9px;
      background: rgba(30, 41, 59, 0.8);
      border: 1px solid var(--glass-border-bright);
      color: var(--text-muted);
      border-radius: 6px;
      padding: 4px 9px;
      font-size: 11px;
      cursor: pointer;
      transition: all 0.2s;
    }
    .copy-btn:hover { color: #fff; background: var(--blue); }

    /* Antigravity Spatial Modal */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(5, 8, 17, 0.8);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      z-index: 1000;
      display: none;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }
    .modal-backdrop.show { display: flex; }
    .modal {
      background: rgba(17, 24, 39, 0.92);
      backdrop-filter: blur(28px);
      -webkit-backdrop-filter: blur(28px);
      border: 1px solid var(--glass-border-bright);
      border-top: 1px solid rgba(255, 255, 255, 0.25);
      border-radius: 18px;
      width: 100%;
      max-width: 920px;
      max-height: 88vh;
      display: flex;
      flex-direction: column;
      box-shadow: var(--shadow-modal);
      animation: modalFloatIn 0.35s cubic-bezier(0.16, 1, 0.3, 1) forwards;
    }
    @keyframes modalFloatIn {
      from { transform: scale(0.93) translateY(20px); opacity: 0; }
      to { transform: scale(1) translateY(0); opacity: 1; }
    }
    .modal-header {
      padding: 20px 26px;
      border-bottom: 1px solid var(--glass-border);
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .modal-header h3 {
      margin: 0;
      font-size: 18px;
      font-weight: 800;
      color: #fff;
    }
    .modal-close {
      background: transparent;
      border: none;
      color: var(--text-dim);
      font-size: 22px;
      cursor: pointer;
      padding: 4px;
      line-height: 1;
      transition: color 0.2s;
    }
    .modal-close:hover { color: #fff; transform: scale(1.1); }
    .modal-body {
      padding: 26px;
      overflow-y: auto;
      flex-grow: 1;
    }

    @media (max-width: 1200px) {
      .kpi-grid { grid-template-columns: repeat(3, 1fr); }
    }
    @media (max-width: 900px) {
      .sidebar { width: 72px; }
      .brand-text, .nav-btn span, .nav-badge, .nav-label, .sidebar-footer { display: none; }
      .main-wrapper { margin-left: 72px; }
      .kpi-grid { grid-template-columns: repeat(2, 1fr); }
    }
  </style>
</head>
<body>

  <!-- Left Sidebar Navigation -->
  <aside class="sidebar">
    <div class="brand-section">
      <div class="brand-icon">C</div>
      <div class="brand-text">
        <h1>VHPS Canva <span>PRO</span></h1>
        <span>Multi-Team Hub</span>
      </div>
    </div>

    <div class="nav-menu">
      <div class="nav-label">Quản Trị</div>
      <button class="nav-btn active" data-tab="dashboard" onclick="switchTab('dashboard')">
        <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2V6zM14 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2V6zM4 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2v-2zM14 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2v-2z"/></svg>
        <span>Tổng Quan</span>
      </button>

      <button class="nav-btn" data-tab="teams" onclick="switchTab('teams')">
        <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M17 20h5v-2a3 3 0 00-5.356-1.857M17 20H7m10 0v-2c0-.656-.126-1.283-.356-1.857M7 20H2v-2a3 3 0 015.356-1.857M7 20v-2c0-.656.126-1.283.356-1.857m0 0a5.002 5.002 0 019.288 0M15 7a3 3 0 11-6 0 3 3 0 016 0zm6 3a2 2 0 11-4 0 2 2 0 014 0zM7 10a2 2 0 11-4 0 2 2 0 014 0z"/></svg>
        <span>Quản Lý Đội</span>
        <span class="nav-badge" id="navTeamCount">0</span>
      </button>

      <button class="nav-btn" data-tab="import" onclick="switchTab('import')">
        <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 4v16m8-8H4"/></svg>
        <span>Nạp Cookie Team</span>
      </button>

      <div class="nav-label">Vận Hành</div>
      <button class="nav-btn" data-tab="invites" onclick="switchTab('invites')">
        <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M20 13V6a2 2 0 00-2-2H6a2 2 0 00-2 2v7m16 0v5a2 2 0 01-2 2H6a2 2 0 01-2-2v-5m16 0h-2.586a1 1 0 00-.707.293l-2.414 2.414a1 1 0 01-.707.293h-3.172a1 1 0 01-.707-.293l-2.414-2.414A1 1 0 006.586 13H4"/></svg>
        <span>Đơn Hàng & Lời Mời</span>
        <span class="nav-badge" id="navOrderCount">0</span>
      </button>

      <button class="nav-btn" data-tab="telegram" onclick="switchTab('telegram')">
        <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 12h.01M12 12h.01M16 12h.01M21 12c0 4.418-4.03 8-9 8a9.863 9.863 0 01-4.255-.949L3 20l1.395-3.72C3.512 15.042 3 13.574 3 12c0-4.418 4.03-8 9-8s9 3.582 9 8z"/></svg>
        <span>Bot Telegram</span>
        <span class="nav-badge" id="navBotBadge" style="background:#475569; color:#fff;">Tắt</span>
      </button>

      <button class="nav-btn" data-tab="api" onclick="switchTab('api')">
        <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10 20l4-16m4 4l4 4-4 4M6 16l-4-4 4-4"/></svg>
        <span>Tích Hợp API</span>
        <span class="nav-badge" style="background:#10b981; color:#fff;">Ready</span>
      </button>
    </div>

    <div class="sidebar-footer">
      <div class="status-pill-card">
        <div class="status-row">
          <span style="color:var(--text-muted);">API Service :8080</span>
          <span><span class="dot"></span> Online</span>
        </div>
        <div class="status-row">
          <span style="color:var(--text-muted);">iToken :8787</span>
          <span><span class="dot"></span> Ready</span>
        </div>
        <div class="status-row">
          <span style="color:var(--text-muted);">Worker Bot</span>
          <span><span class="dot"></span> Active</span>
        </div>
      </div>
    </div>
  </aside>

  <!-- Main Content Wrapper -->
  <div class="main-wrapper">
    <!-- Topbar -->
    <header class="topbar">
      <div class="page-title">
        <h2 id="topbarTitle">📊 Tổng Quan Hệ Thống</h2>
        <p id="topbarSub">Theo dõi số lượng đội, dung lượng ghế và phân bổ đơn hàng tự động</p>
      </div>
      <div class="top-actions">
        <button class="btn btn-outline btn-sm" onclick="loadDashboard(false)">🔄 Làm Mới Nhanh</button>
        <button class="btn btn-purple btn-sm" id="btnScanAll" onclick="scanAllFromCanva()">⚡ Quét Tất Cả Từ Canva</button>
        <button class="btn btn-success btn-sm" onclick="openTestInviteModal()">🚀 Gửi Lời Mời Mới</button>
      </div>
    </header>

    <!-- Main Content Area with Tabs -->
    <main class="content-area">

      <!-- TAB 1: DASHBOARD -->
      <section id="tab-dashboard" class="tab-panel active">
        <!-- KPI Cards -->
        <div class="kpi-grid">
          <div class="kpi-card green">
            <div class="kpi-label">Ghế Trống Khả Dụng <span>🟢</span></div>
            <div class="kpi-val" id="kpiFree" style="color:#34d399;">-</div>
            <div class="kpi-sub" id="kpiFreeSub">Sẵn sàng nhận đơn mới</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Tổng Ghế Cấp Phép <span>💺</span></div>
            <div class="kpi-val" id="kpiTotalCapacity">-</div>
            <div class="kpi-sub" id="kpiTotalCapSub">Toàn bộ các đội cộng dồn</div>
          </div>
          <div class="kpi-card cyan">
            <div class="kpi-label">Thành Viên Đang Dùng <span>👤</span></div>
            <div class="kpi-val" id="kpiTotalMembers" style="color:#38bdf8;">-</div>
            <div class="kpi-sub" id="kpiMembersSub">Đang hoạt động trong team</div>
          </div>
          <div class="kpi-card amber">
            <div class="kpi-label">Lời Mời Đang Chờ <span>⏳</span></div>
            <div class="kpi-val" id="kpiPending" style="color:#fbbf24;">-</div>
            <div class="kpi-sub">Khách chưa bấm chấp nhận</div>
          </div>
          <div class="kpi-card purple">
            <div class="kpi-label">Tổng Số Đội (Teams) <span>👥</span></div>
            <div class="kpi-val" id="kpiTotalTeams" style="color:#c084fc;">-</div>
            <div class="kpi-sub" id="kpiTeamsSub">Đang kết nối</div>
          </div>
        </div>

        <!-- Overall Capacity Progress -->
        <div class="card">
          <div class="card-header">
            <div class="card-title">Tỷ Lệ Lấp Đầy Toàn Hệ Thống</div>
            <div id="overallPercent" style="font-size:14px; font-weight:700; color:#38bdf8;">- %</div>
          </div>
          <div class="bar-track" style="height:12px;">
            <div class="bar-members" id="overallBarMembers" style="width:0%;"></div>
            <div class="bar-pending" id="overallBarPending" style="width:0%;"></div>
          </div>
          <div style="display:flex; gap:20px; font-size:12px; margin-top:12px; color:var(--text-muted);">
            <div style="display:flex; align-items:center; gap:6px;"><span style="width:10px; height:10px; background:#38bdf8; border-radius:2px; box-shadow:0 0 8px rgba(56,189,248,0.5);"></span> Thành viên đang dùng</div>
            <div style="display:flex; align-items:center; gap:6px;"><span style="width:10px; height:10px; background:#f59e0b; border-radius:2px; box-shadow:0 0 8px rgba(245,158,11,0.5);"></span> Đang chờ (Pending)</div>
            <div style="display:flex; align-items:center; gap:6px;"><span style="width:10px; height:10px; background:#0a0f1d; border:1px solid #334155; border-radius:2px;"></span> Ghế trống sẵn sàng</div>
          </div>
        </div>

        <!-- Top Teams Overview & Recent Invites Row -->
        <div style="display:grid; grid-template-columns: 1fr 1fr; gap:22px;">
          <!-- Top Teams with Most Free Seats -->
          <div class="card" style="margin-bottom:0;">
            <div class="card-header">
              <div class="card-title">Top Đội Còn Nhiều Ghế Nhất</div>
              <button class="btn btn-outline btn-sm" onclick="switchTab('teams')">Xem Tất Cả Đội →</button>
            </div>
            <div id="topTeamsContainer" style="display:flex; flex-direction:column; gap:11px;">
              <div style="color:var(--text-muted); font-size:13px;">Đang tải danh sách đội...</div>
            </div>
          </div>

          <!-- Recent Invites Activity -->
          <div class="card" style="margin-bottom:0;">
            <div class="card-header">
              <div class="card-title">Đơn Hàng Gần Đây</div>
              <button class="btn btn-outline btn-sm" onclick="switchTab('invites')">Xem Tất Cả Đơn →</button>
            </div>
            <div id="recentOrdersContainer" style="display:flex; flex-direction:column; gap:9px;">
              <div style="color:var(--text-muted); font-size:13px;">Đang tải đơn hàng...</div>
            </div>
          </div>
        </div>
      </section>

      <!-- TAB 2: TEAMS MANAGEMENT (MULTI-TEAM HUB) -->
      <section id="tab-teams" class="tab-panel">
        <div class="toolbar">
          <div class="toolbar-left">
            <div class="search-box">
              <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"/></svg>
              <input type="text" id="teamSearchInput" placeholder="Tìm tên đội, Brand ID, email..." oninput="filterTeams()" />
            </div>
            <select class="filter-select" id="teamStatusFilter" onchange="filterTeams()">
              <option value="all">Tất cả trạng thái</option>
              <option value="active">Đang hoạt động</option>
              <option value="paused">Tạm dừng nhận đơn</option>
              <option value="available">Còn ghế trống</option>
              <option value="full">Đã đầy ghế</option>
            </select>
          </div>
          <div class="toolbar-right">
            <button class="btn btn-outline btn-sm" id="btnToggleView" onclick="toggleTeamsView()">📋 Chuyển sang dạng Bảng</button>
            <button class="btn btn-sm" onclick="switchTab('import')">➕ Nạp Thêm Team Mới</button>
          </div>
        </div>

        <div id="teamsGridContainer" class="teams-grid">
          <div style="color:var(--text-muted); font-size:14px;">Đang tải dữ liệu đội nhóm...</div>
        </div>

        <div id="teamsTableContainer" class="table-container" style="display:none;">
          <table>
            <thead>
              <tr>
                <th># ID</th>
                <th>Tên Đội Canva</th>
                <th>Mã Brand ID</th>
                <th>Tổng Ghế</th>
                <th>Đang Dùng</th>
                <th>Đang Chờ</th>
                <th>Ghế Trống</th>
                <th>Trạng Thái</th>
                <th>Lần Quét Cuối</th>
                <th>Thao Tác</th>
              </tr>
            </thead>
            <tbody id="teamsTableBody">
              <tr><td colspan="10" style="text-align:center; color:var(--text-muted);">Đang tải...</td></tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- TAB 3: COOKIE IMPORT -->
      <section id="tab-import" class="tab-panel">
        <div style="display:grid; grid-template-columns: 1.2fr 1fr; gap:24px;">
          <div class="card" style="margin-bottom:0;">
            <div class="card-header">
              <div class="card-title">Nạp Cookie Canva & Tự Động Quét Team</div>
            </div>
            <p style="font-size:13px; color:var(--text-muted); margin-top:-10px; margin-bottom:20px;">
              Chỉ cần dán <strong>Raw Cookie</strong> từ Canva. Hệ thống sẽ tự động bóc tách <strong>Brand ID, Tên Đội, Tổng ghế tối đa (Capacity)</strong> và danh sách Member/Pending.
            </p>
            <form id="quickForm">
              <div class="form-group">
                <label>Mã Brand ID (x-canva-brand)</label>
                <input type="text" name="external_team_id" placeholder="Để trống hệ thống sẽ tự động quét từ Cookie (vd: BAHYANr--xI)" />
                <span style="font-size:11px; color:var(--text-dim); margin-top:4px; display:block;">Không bắt buộc — nếu để trống hệ thống sẽ tự động giải mã từ cookie `CB` hoặc `CAU`.</span>
              </div>
              <div class="form-group">
                <label>Raw Cookie (Dán toàn bộ Cookie từ Network F12 vào đây) *</label>
                <textarea name="raw_cookie" rows="8" placeholder="CDI=...; __cuid=...; CAZ=...; CB=..." required></textarea>
              </div>
              <button type="submit" class="btn" style="width:100%; justify-content:center; padding:12px; font-size:14px;">
                💾 Nạp Cookie & Quét Team Tự Động
              </button>
            </form>
            <div id="quickAlert" class="alert"></div>
          </div>

          <div class="card" style="margin-bottom:0;">
            <div class="card-header">
              <div class="card-title">💡 Hướng Dẫn Lấy Cookie Canva (3 Bước)</div>
            </div>
            <div style="display:flex; flex-direction:column; gap:16px; font-size:13px; color:#cbd5e1;">
              <div style="display:flex; gap:12px;">
                <div style="background:#3b82f6; color:#fff; width:26px; height:26px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:700; flex-shrink:0; box-shadow:0 0 10px rgba(59,130,246,0.4);">1</div>
                <div>
                  <strong>Đăng nhập Canva</strong> bằng tài khoản quản lý đội (Owner/Admin) trên trình duyệt máy tính (Chrome/Edge).
                </div>
              </div>
              <div style="display:flex; gap:12px;">
                <div style="background:#3b82f6; color:#fff; width:26px; height:26px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:700; flex-shrink:0; box-shadow:0 0 10px rgba(59,130,246,0.4);">2</div>
                <div>
                  Nhấn <code>F12</code> mở Developer Tools, chuyển sang tab <strong>Network</strong>, lọc ô tìm kiếm chữ <code>ajax</code> hoặc <code>brands</code> rồi bấm F5 tải lại trang.
                </div>
              </div>
              <div style="display:flex; gap:12px;">
                <div style="background:#3b82f6; color:#fff; width:26px; height:26px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:700; flex-shrink:0; box-shadow:0 0 10px rgba(59,130,246,0.4);">3</div>
                <div>
                  Bấm vào 1 request bất kỳ, cuộn tới phần <strong>Request Headers</strong>, copy toàn bộ giá trị sau <code>cookie: ...</code> và dán vào ô bên trái!
                </div>
              </div>

              <div style="background:rgba(15, 23, 42, 0.6); border-radius:10px; padding:15px; margin-top:10px; border:1px solid var(--glass-border);">
                <div style="font-weight:700; color:#38bdf8; margin-bottom:6px;">Lợi ích tự động hóa:</div>
                <ul style="margin:0; padding-left:18px; line-height:1.6; color:var(--text-muted);">
                  <li>Không cần gõ email chủ hay tên đội thủ công.</li>
                  <li>Tự động quét số thành viên hiện tại và tính toán ghế trống.</li>
                  <li>Tự động mã hóa lưu trữ an toàn bằng khóa AES Fernet.</li>
                </ul>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- TAB 4: ORDERS & INVITES -->
      <section id="tab-invites" class="tab-panel">
        <div class="toolbar">
          <div class="toolbar-left">
            <div class="search-box">
              <svg fill="none" viewBox="0 0 24 24" stroke="currentColor"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"/></svg>
              <input type="text" id="orderSearchInput" placeholder="Tìm mã đơn hàng, email khách..." oninput="filterOrders()" />
            </div>
            <select class="filter-select" id="orderStatusFilter" onchange="filterOrders()">
              <option value="all">Tất cả trạng thái đơn</option>
              <option value="invited">ĐÃ GỬI THƯ MỜI (INVITED)</option>
              <option value="joined">ĐÃ VÀO ĐỘI (JOINED)</option>
              <option value="queued">ĐANG CHỜ (QUEUED)</option>
              <option value="failed">THẤT BẠI (FAILED)</option>
              <option value="expired">HẾT HẠN (EXPIRED)</option>
            </select>
          </div>
          <div class="toolbar-right">
            <button class="btn btn-success btn-sm" onclick="openTestInviteModal()">🚀 Gửi Lời Mời Mới</button>
          </div>
        </div>

        <div class="table-container">
          <table>
            <thead>
              <tr>
                <th>ID</th>
                <th>Mã Đơn Hàng</th>
                <th>Email Khách</th>
                <th>Đội Chỉ Định</th>
                <th>Trạng Thái Đơn</th>
                <th>Trạng Thái Ghế</th>
                <th>Thời Gian Tham Gia</th>
                <th>Lần Thử</th>
                <th>Chi Tiết / Lỗi</th>
                <th>Thao Tác</th>
              </tr>
            </thead>
            <tbody id="invitesTableBody">
              <tr><td colspan="10" style="text-align:center; color:var(--text-muted);">Đang tải danh sách đơn hàng...</td></tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- TAB 5: TELEGRAM BOT MANAGEMENT -->
      <section id="tab-telegram" class="tab-panel">
        <div style="display:grid; grid-template-columns: 1.2fr 1fr; gap:24px;">
          <!-- Left: Config & Control -->
          <div>
            <div class="card" style="margin-bottom:22px;">
              <div class="card-header">
                <div class="card-title">🤖 Trạng Thái & Điều Khiển Bot Telegram</div>
                <div id="botStatusBadge"><span class="status-badge badge-paused">🔴 ĐÃ DỪNG</span></div>
              </div>
              <div style="background:rgba(15, 23, 42, 0.65); padding:16px; border-radius:12px; border:1px solid var(--glass-border); margin-bottom:18px;">
                <div style="display:flex; align-items:center; justify-content:space-between;">
                  <div>
                    <div style="font-size:11px; color:var(--text-dim); text-transform:uppercase; font-weight:700;">Tên Bot / Username</div>
                    <div style="font-size:16px; font-weight:700; color:#fff; margin-top:3px;" id="botNameDisplay">Chưa kết nối</div>
                  </div>
                  <div style="text-align:right;">
                    <div style="font-size:11px; color:var(--text-dim); text-transform:uppercase; font-weight:700;">Loại Vận Hành</div>
                    <div style="font-size:13px; font-weight:600; color:#38bdf8;">Long Polling (Pure Async)</div>
                  </div>
                </div>
              </div>

              <div style="display:flex; gap:11px;">
                <button class="btn btn-success" id="btnStartBot" onclick="startTelegramBot()" style="flex:1; justify-content:center;">
                  🚀 Bật Bot Telegram
                </button>
                <button class="btn btn-danger" id="btnStopBot" onclick="stopTelegramBot()" style="flex:1; justify-content:center; display:none;">
                  ⏹ Dừng Bot
                </button>
                <button class="btn btn-outline" onclick="testTelegramToken()" style="justify-content:center;">
                  ⚡ Kiểm Tra Token
                </button>
              </div>
              <div id="botControlAlert" class="alert"></div>
            </div>

            <div class="card" style="margin-bottom:0;">
              <div class="card-header">
                <div class="card-title">⚙️ Cấu Hình Token & Quyền Admin</div>
              </div>
              <form id="telegramConfigForm" onsubmit="event.preventDefault(); saveTelegramConfig();">
                <div class="form-group">
                  <label>Telegram Bot Token (Lấy từ @BotFather) *</label>
                  <div style="position:relative;">
                    <input type="password" id="inputBotToken" placeholder="vd: 7123456789:AAFlkd8391jksd9213_kdls021" style="padding-right:72px;" />
                    <button type="button" class="btn btn-outline btn-sm" style="position:absolute; right:7px; top:50%; transform:translateY(-50%); padding:4px 9px; font-size:11px;" onclick="toggleTokenVisibility()">Hiện</button>
                  </div>
                  <span style="font-size:11px; color:var(--text-dim); margin-top:4px; display:block;">Token bí mật cấp bởi @BotFather dùng để điều khiển Bot.</span>
                </div>

                <div class="form-group">
                  <label>ID Telegram của Admin (Nhận quyền /admin và thông báo đơn mới)</label>
                  <input type="text" id="inputAdminIds" placeholder="vd: 123456789, 987654321 (lấy từ @userinfobot)" />
                  <span style="font-size:11px; color:var(--text-dim); margin-top:4px; display:block;">Có thể nhập nhiều ID, cách nhau bằng dấu phẩy.</span>
                </div>

                <div style="margin-top:22px;">
                  <button type="submit" class="btn btn-purple" style="width:100%; justify-content:center;">
                    💾 Lưu Cấu Hình Bot
                  </button>
                </div>
              </form>
              <div id="botConfigAlert" class="alert"></div>
            </div>
          </div>

          <!-- Right: Instructions & Live Logs -->
          <div>
            <div class="card" style="margin-bottom:22px;">
              <div class="card-header">
                <div class="card-title">💡 Hướng Dẫn Tạo Bot Telegram (3 Bước)</div>
              </div>
              <div style="display:flex; flex-direction:column; gap:14px; font-size:13px; color:#cbd5e1;">
                <div style="display:flex; gap:12px;">
                  <div style="background:#3b82f6; color:#fff; width:24px; height:24px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:700; flex-shrink:0;">1</div>
                  <div>
                    Mở ứng dụng Telegram, tìm kiếm <strong>@BotFather</strong> (có tích xanh).
                  </div>
                </div>
                <div style="display:flex; gap:12px;">
                  <div style="background:#3b82f6; color:#fff; width:24px; height:24px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:700; flex-shrink:0;">2</div>
                  <div>
                    Gõ lệnh <code>/newbot</code>, sau đó đặt <strong>Tên hiển thị</strong> và <strong>Username</strong> kết thúc bằng chữ <code>bot</code>.
                  </div>
                </div>
                <div style="display:flex; gap:12px;">
                  <div style="background:#3b82f6; color:#fff; width:24px; height:24px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:700; flex-shrink:0;">3</div>
                  <div>
                    Copy chuỗi <strong>HTTP API Token</strong> mà @BotFather gửi, dán vào ô bên trái rồi bấm <strong>Lưu & Bật Bot</strong>!
                  </div>
                </div>
              </div>
            </div>

            <div class="card" style="margin-bottom:0;">
              <div class="card-header">
                <div class="card-title">📜 Nhật Ký Hoạt Động Của Bot (Live Logs)</div>
                <button class="btn btn-outline btn-sm" onclick="loadTelegramLogs()">🔄</button>
              </div>
              <div id="botLogsContainer" style="background:rgba(5, 8, 17, 0.95); border:1px solid var(--glass-border); border-radius:10px; padding:14px; height:240px; overflow-y:auto; font-family:monospace; font-size:11px; display:flex; flex-direction:column; gap:7px;">
                <div style="color:var(--text-dim);">Chưa có nhật ký hoạt động.</div>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- TAB 6: API DOCUMENTATION & INTEGRATION HUB -->
      <section id="tab-api" class="tab-panel">
        <div class="card">
          <div class="card-header">
            <div class="card-title">🔑 Thông Tin Tích Hợp API Ngoài</div>
            <a href="http://127.0.0.1:8080/docs" target="_blank" class="btn btn-outline btn-sm">
              📖 Mở Swagger UI Interactive Docs (Cổng :8080) ↗
            </a>
          </div>
          <p style="font-size:13px; color:var(--text-muted); margin-top:-8px;">
            Sử dụng các thông tin này để đấu nối dịch vụ bán hàng bên ngoài (Shop, Telegram Bot, CRM, n8n, Webhook) với hệ thống Canva:
          </p>

          <div style="display:grid; grid-template-columns: repeat(3, 1fr); gap:18px; margin-top:18px;">
            <div style="background:rgba(15, 23, 42, 0.6); padding:16px; border-radius:10px; border:1px solid var(--glass-border);">
              <div style="font-size:11px; color:var(--text-dim); text-transform:uppercase; font-weight:700;">Base URL API</div>
              <div style="font-size:14px; font-weight:700; color:#38bdf8; margin-top:4px;" id="apiBaseUrl">http://127.0.0.1:8080/v1</div>
            </div>
            <div style="background:rgba(15, 23, 42, 0.6); padding:16px; border-radius:10px; border:1px solid var(--glass-border); grid-column: span 2;">
              <div style="display:flex; justify-content:space-between; align-items:center;">
                <span style="font-size:11px; color:var(--text-dim); text-transform:uppercase; font-weight:700;">API Secret Key (X-API-Key / Bearer)</span>
                <button class="btn btn-outline btn-sm" style="padding:2px 8px; font-size:11px;" onclick="copyApiKey()">Sao chép Key</button>
              </div>
              <div style="font-size:13px; font-family:monospace; color:#34d399; margin-top:5px; word-break:break-all;" id="apiKeyDisplay">
                6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72
              </div>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-header">
            <div class="card-title">📡 Danh Sách API Endpoints Cho Hệ Thống Ngoài</div>
          </div>

          <div class="api-card">
            <div>
              <span class="endpoint-badge badge-get">GET</span>
              <strong style="color:#fff;">/v1/stock?pool=canva_default</strong> — Lấy Số Ghế Trống Khả Dụng
            </div>
            <div style="font-size:12px; color:var(--text-muted); margin-top:4px;">
              Dùng cho Web shop / Bot kiểm tra tồn kho ghế trước khi nhận tiền của khách.
            </div>
            <div class="code-block">
              <button class="copy-btn" onclick="copySnippet(this)">Copy</button>
curl -X GET "http://127.0.0.1:8080/v1/stock?pool=canva_default" \
  -H "X-API-Key: 6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72"
            </div>
            <div style="font-size:11px; color:#94a3b8;">Response JSON (200 OK):</div>
            <div class="code-block" style="color:#a7f3d0;">
{"available": 16, "as_of": "2026-10-30T03:00:00Z", "inventory_revision": 7}
            </div>
          </div>

          <div class="api-card">
            <div>
              <span class="endpoint-badge badge-post">POST</span>
              <strong style="color:#fff;">/v1/invites</strong> — Tạo Đơn Hàng & Tự Động Gửi Lời Mời Canva
            </div>
            <div style="font-size:12px; color:var(--text-muted); margin-top:4px;">
              Khi khách thanh toán thành công, gọi API này để hệ thống giữ ghế và Worker gửi thư mời vào Canva.
            </div>
            <div class="code-block">
              <button class="copy-btn" onclick="copySnippet(this)">Copy</button>
curl -X POST "http://127.0.0.1:8080/v1/invites" \
  -H "X-API-Key: 6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72" \
  -H "Content-Type: application/json" \
  -d '{
    "order_code": "DH_1001",
    "email": "customer@gmail.com",
    "pool": "canva_default",
    "attempt": 1
  }'
            </div>
            <div style="font-size:11px; color:#94a3b8;">Response JSON (200 OK):</div>
            <div class="code-block" style="color:#a7f3d0;">
{"status": "queued", "service_accepted_at": "2026-10-30T03:00:00Z", "accepted_revision": 8, "wait_reason": null}
            </div>
          </div>

          <div class="api-card">
            <div>
              <span class="endpoint-badge badge-get">GET</span>
              <strong style="color:#fff;">/v1/invites/{order_code}</strong> — Tra Cứu Trạng Thái Đơn & Tiến Độ Vào Đội
            </div>
            <div style="font-size:12px; color:var(--text-muted); margin-top:4px;">
              Kiểm tra đơn hàng đã được gửi thư mời chưa (<code>invited</code>), hoặc khách đã vào đội chưa (<code>joined</code>).
            </div>
            <div class="code-block">
              <button class="copy-btn" onclick="copySnippet(this)">Copy</button>
curl -X GET "http://127.0.0.1:8080/v1/invites/DH_1001" \
  -H "X-API-Key: 6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72"
            </div>
          </div>

          <div class="api-card">
            <div>
              <span class="endpoint-badge badge-get">GET</span>
              <strong style="color:#fff;">/v1/teams</strong> — Lấy Danh Sách Toàn Bộ Các Đội Canva & Ghế Trống
            </div>
            <div style="font-size:12px; color:var(--text-muted); margin-top:4px;">
              Dành cho dashboard bên ngoài theo dõi sức chứa của từng team con.
            </div>
            <div class="code-block">
              <button class="copy-btn" onclick="copySnippet(this)">Copy</button>
curl -X GET "http://127.0.0.1:8080/v1/teams" \
  -H "X-API-Key: 6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72"
            </div>
          </div>
        </div>
      </section>

    </main>
  </div>

  <!-- MODAL 1: TEAM ROSTER MODAL -->
  <div id="rosterModal" class="modal-backdrop">
    <div class="modal">
      <div class="modal-header">
        <div>
          <h3 id="modalTeamName">Chi Tiết Thành Viên Đội</h3>
          <div style="font-size:12px; color:var(--text-muted); margin-top:3px;" id="modalTeamSub">Mã Brand: -</div>
        </div>
        <button class="modal-close" onclick="closeRosterModal()">✕</button>
      </div>
      <div class="modal-body">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:16px;">
          <div style="display:flex; gap:8px;">
            <button class="btn btn-sm btn-outline active" id="modalTabMembersBtn" onclick="switchModalTab('members')">Thành Viên (<span id="modalMembersCount">0</span>)</button>
            <button class="btn btn-sm btn-outline" id="modalTabPendingBtn" onclick="switchModalTab('pending')">Lời Mời Đang Chờ (<span id="modalPendingCount">0</span>)</button>
          </div>
          <input type="text" id="modalSearchInput" placeholder="Tìm thành viên theo tên, email..." oninput="filterModalRoster()" style="width:240px; padding:7px 11px; font-size:12px;" />
        </div>

        <div id="modalMembersContainer" class="table-container">
          <table>
            <thead>
              <tr>
                <th>STT</th>
                <th>Tên Thành Viên</th>
                <th>Email</th>
                <th>Vai Trò</th>
                <th>Canva User ID</th>
                <th>Thời Gian Vào</th>
                <th>Mã Đơn</th>
              </tr>
            </thead>
            <tbody id="modalMembersTableBody">
              <tr><td colspan="7" style="text-align:center;">Đang tải...</td></tr>
            </tbody>
          </table>
        </div>

        <div id="modalPendingContainer" class="table-container" style="display:none;">
          <table>
            <thead>
              <tr>
                <th>Email Đang Chờ</th>
                <th>Vai Trò</th>
                <th>Thao Tác</th>
              </tr>
            </thead>
            <tbody id="modalPendingTableBody">
              <tr><td colspan="3" style="text-align:center;">Đang tải...</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>

  <!-- MODAL 2: QUICK TEST INVITE MODAL -->
  <div id="inviteModal" class="modal-backdrop">
    <div class="modal" style="max-width:500px;">
      <div class="modal-header">
        <h3>🚀 Gửi Lời Mời Canva (Tạo Đơn Hàng)</h3>
        <button class="modal-close" onclick="closeTestInviteModal()">✕</button>
      </div>
      <div class="modal-body">
        <form id="modalInviteForm">
          <div class="form-group">
            <label>Mã Đơn Hàng (Order Code) *</label>
            <input type="text" name="order_code" value="DH_TEST_04" required />
          </div>
          <div class="form-group">
            <label>Email Khách Hàng *</label>
            <input type="email" name="email" placeholder="khachhang@gmail.com" required />
          </div>
          <div style="display:grid; grid-template-columns: 1fr 1fr; gap:12px;">
            <div class="form-group">
              <label>Pool Phân Bổ</label>
              <input type="text" name="pool" value="canva_default" required />
            </div>
            <div class="form-group">
              <label>Lần Thử (Attempt)</label>
              <input type="number" name="attempt" value="1" required />
            </div>
          </div>
          <div style="margin-top:14px;">
            <button type="submit" class="btn btn-success" style="width:100%; justify-content:center; padding:11px;">
              Gửi Lời Mời Ngay
            </button>
          </div>
        </form>
        <div id="modalInviteAlert" class="alert"></div>
      </div>
    </div>
  </div>

  <script>
    let _GLOBAL_TEAMS = [];
    let _GLOBAL_INVITES = [];
    let _CURRENT_MODAL_TEAM = null;
    let _IS_GRID_VIEW = true;

    function esc(s) {
      if (s == null) return '';
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function switchTab(tabId) {
      document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
      document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));

      const targetPanel = document.getElementById('tab-' + tabId);
      if (targetPanel) targetPanel.classList.add('active');

      const targetBtn = document.querySelector(`.nav-btn[data-tab="${tabId}"]`);
      if (targetBtn) targetBtn.classList.add('active');

      const titles = {
        'dashboard': ['📊 Tổng Quan Hệ Thống', 'Theo dõi số lượng đội, dung lượng ghế và phân bổ đơn hàng tự động'],
        'teams': ['👥 Quản Lý Đội Canva (Multi-Team Hub)', 'Quản lý toàn bộ danh sách các đội, sức chứa và kiểm tra thành viên'],
        'import': ['➕ Nạp Cookie Canva & Tự Động Quét Team', 'Dán Cookie để hệ thống tự động bóc tách Brand ID và cấu hình đội'],
        'invites': ['📦 Quản Lý Đơn Hàng & Lời Mời (Invites)', 'Theo dõi trạng thái gửi thư mời và xác nhận vào đội'],
        'telegram': ['🤖 Cấu Hình & Quản Lý Bot Telegram', 'Nhập Token Bot Telegram từ @BotFather để kết nối và tự động hóa'],
        'api': ['🔌 Cổng Tích Hợp API Ngoài', 'Tài liệu API, API Key và cURL mẫu để kết nối Web Shop / Bot ngoài'],
      };
      if (titles[tabId]) {
        document.getElementById('topbarTitle').textContent = titles[tabId][0];
        document.getElementById('topbarSub').textContent = titles[tabId][1];
      }
      if (tabId === 'telegram') {
        loadTelegramConfig();
        loadTelegramLogs();
      }
    }

    async function loadDashboard(fullScan = false) {
      try {
        const [teamsRes, invitesRes, configRes] = await Promise.all([
          fetch('/admin/teams?include_roster=true'),
          fetch('/admin/invites?reveal=true'),
          fetch('/admin/config-summary'),
        ]);

        const teamsData = await teamsRes.json();
        const invitesData = await invitesRes.json();
        const configData = await configRes.json();

        _GLOBAL_TEAMS = teamsData.teams || [];
        _GLOBAL_INVITES = invitesData.invites || [];

        if (configData.api_key) {
          document.getElementById('apiKeyDisplay').textContent = configData.api_key;
        }

        renderKPIs();
        renderTeams();
        renderInvites();
        renderDashboardWidgets();

        document.getElementById('navTeamCount').textContent = _GLOBAL_TEAMS.length;
        document.getElementById('navOrderCount').textContent = _GLOBAL_INVITES.length;
      } catch (err) {
        console.error('Lỗi tải dữ liệu:', err);
      }
    }

    function renderKPIs() {
      let totalCap = 0;
      let totalMembers = 0;
      let totalPending = 0;
      let totalFree = 0;
      let activeTeams = 0;

      for (const t of _GLOBAL_TEAMS) {
        const cap = t.capacity_override || t.capacity_detected || 0;
        const mem = t.members_count || 0;
        const pend = t.pending_count || 0;
        const free = t.free_seats || 0;

        totalCap += cap;
        totalMembers += mem;
        totalPending += pend;
        if (!t.ops_paused) {
          totalFree += free;
          activeTeams++;
        }
      }

      document.getElementById('kpiFree').textContent = totalFree + ' ghế';
      document.getElementById('kpiTotalCapacity').textContent = totalCap + ' ghế';
      document.getElementById('kpiTotalMembers').textContent = totalMembers;
      document.getElementById('kpiPending').textContent = totalPending;
      document.getElementById('kpiTotalTeams').textContent = _GLOBAL_TEAMS.length;
      document.getElementById('kpiTeamsSub').textContent = `${activeTeams} đội đang hoạt động`;

      const usedTotal = totalMembers + totalPending;
      const pct = totalCap > 0 ? Math.min(100, Math.round((usedTotal / totalCap) * 100)) : 0;
      document.getElementById('overallPercent').textContent = `${pct}% đã lấp đầy`;

      const memPct = totalCap > 0 ? (totalMembers / totalCap) * 100 : 0;
      const pendPct = totalCap > 0 ? (totalPending / totalCap) * 100 : 0;
      document.getElementById('overallBarMembers').style.width = memPct + '%';
      document.getElementById('overallBarPending').style.width = pendPct + '%';
    }

    function renderDashboardWidgets() {
      const sortedTeams = [..._GLOBAL_TEAMS].sort((a, b) => (b.free_seats || 0) - (a.free_seats || 0)).slice(0, 4);
      const topContainer = document.getElementById('topTeamsContainer');
      if (sortedTeams.length === 0) {
        topContainer.innerHTML = '<div style="color:var(--text-muted); font-size:13px;">Chưa có đội nào. Hãy nạp cookie ở Tab ➕ Nạp Cookie Team!</div>';
      } else {
        topContainer.innerHTML = sortedTeams.map(t => `
          <div style="background:rgba(15, 23, 42, 0.65); border:1px solid var(--glass-border); border-radius:10px; padding:12px 16px; display:flex; align-items:center; justify-content:space-between; backdrop-filter:blur(10px);">
            <div>
              <div style="font-weight:700; color:#fff; font-size:14px;">${esc(t.team_name || t.external_team_id)}</div>
              <div style="font-size:11px; color:var(--text-dim); margin-top:2px;">Brand: <code>${esc(t.external_team_id)}</code></div>
            </div>
            <div style="text-align:right;">
              <div style="font-weight:800; font-size:15px; color:#34d399;">${t.free_seats ?? 0} ghế trống</div>
              <div style="font-size:11px; color:var(--text-muted);">${t.members_count ?? 0}/${t.capacity_detected ?? 0} thành viên</div>
            </div>
          </div>
        `).join('');
      }

      const recentInvites = _GLOBAL_INVITES.slice(0, 5);
      const ordersContainer = document.getElementById('recentOrdersContainer');
      if (recentInvites.length === 0) {
        ordersContainer.innerHTML = '<div style="color:var(--text-muted); font-size:13px;">Chưa có đơn hàng nào được tạo.</div>';
      } else {
        ordersContainer.innerHTML = recentInvites.map(inv => `
          <div style="background:rgba(15, 23, 42, 0.65); border:1px solid var(--glass-border); border-radius:10px; padding:10px 14px; display:flex; align-items:center; justify-content:space-between; font-size:12px; backdrop-filter:blur(10px);">
            <div>
              <strong style="color:#fff;">${esc(inv.order_code)}</strong>
              <span style="color:var(--text-muted); margin-left:8px;">${esc(inv.email || inv.email_masked)}</span>
            </div>
            <div>
              ${renderInviteBadge(inv.status)}
            </div>
          </div>
        `).join('');
      }
    }

    function renderInviteBadge(status) {
      if (status === 'joined') return '<span class="status-badge badge-ok">✓ ĐÃ VÀO ĐỘI</span>';
      if (status === 'invited') return '<span class="status-badge" style="background:rgba(59,130,246,0.18); color:#60a5fa; border:1px solid rgba(59,130,246,0.4); box-shadow:0 0 10px rgba(59,130,246,0.2);">✉ ĐÃ GỬI THƯ MỜI</span>';
      if (status === 'failed') return '<span class="status-badge badge-full">✕ THẤT BẠI</span>';
      if (status === 'expired') return '<span class="status-badge badge-paused">HẾT HẠN</span>';
      return `<span class="status-badge" style="background:rgba(51,65,85,0.6); color:#cbd5e1;">${esc(status)}</span>`;
    }

    function renderTeams() {
      const q = (document.getElementById('teamSearchInput').value || '').toLowerCase().trim();
      const statusFilter = document.getElementById('teamStatusFilter').value;

      const filtered = _GLOBAL_TEAMS.filter(t => {
        const name = (t.team_name || '').toLowerCase();
        const brand = (t.external_team_id || '').toLowerCase();
        const matchesQuery = !q || name.includes(q) || brand.includes(q);

        if (!matchesQuery) return false;
        if (statusFilter === 'active') return !t.ops_paused;
        if (statusFilter === 'paused') return t.ops_paused;
        if (statusFilter === 'available') return (t.free_seats || 0) > 0;
        if (statusFilter === 'full') return (t.free_seats || 0) <= 0;
        return true;
      });

      const grid = document.getElementById('teamsGridContainer');
      if (filtered.length === 0) {
        grid.innerHTML = '<div style="grid-column: 1/-1; color:var(--text-muted); text-align:center; padding:40px;">Không tìm thấy đội nào phù hợp.</div>';
      } else {
        grid.innerHTML = filtered.map(t => {
          const cap = t.capacity_override || t.capacity_detected || 0;
          const mem = t.members_count || 0;
          const pend = t.pending_count || 0;
          const free = t.free_seats || 0;
          const memPct = cap > 0 ? (mem / cap) * 100 : 0;
          const pendPct = cap > 0 ? (pend / cap) * 100 : 0;

          const isPaused = t.ops_paused;
          const isFull = free <= 0;
          const statusBadge = isPaused 
            ? '<span class="status-badge badge-paused">⏸ Tạm dừng</span>'
            : (isFull ? '<span class="status-badge badge-full">Đầy ghế</span>' : '<span class="status-badge badge-ok">● Hoạt động</span>');

          return `
            <div class="team-card ${isPaused ? 'paused' : ''}">
              <div class="team-top">
                <div class="team-avatar">${(t.team_name || 'T')[0].toUpperCase()}</div>
                <div class="team-meta">
                  <div class="team-name" title="${esc(t.team_name)}">${esc(t.team_name || 'Đội chưa đặt tên')}</div>
                  <div class="team-brand">
                    Brand: <code>${esc(t.external_team_id)}</code>
                    <button class="copy-btn" style="position:static; padding:1px 6px;" onclick="copyText('${esc(t.external_team_id)}')">Copy</button>
                  </div>
                </div>
                <div>${statusBadge}</div>
              </div>

              <div class="capacity-bar-wrap">
                <div class="capacity-stats">
                  <span>${mem} thành viên (${Math.round(memPct)}%)</span>
                  <span style="color:#34d399;">${free} ghế trống / ${cap}</span>
                </div>
                <div class="bar-track">
                  <div class="bar-members" style="width:${memPct}%;"></div>
                  <div class="bar-pending" style="width:${pendPct}%;"></div>
                </div>
              </div>

              <div class="team-details-row">
                <div>Đang chờ (Pending): <strong>${pend}</strong></div>
                <div>Đồng bộ: <strong>${t.profile_synced_at ? t.profile_synced_at.slice(11, 19) : '-'}</strong></div>
              </div>

              <div class="team-actions">
                <button class="btn btn-outline btn-sm" onclick="openTeamRoster(${t.id})">👥 Xem Roster</button>
                <button class="btn btn-outline btn-sm" onclick="scanSingleTeam(${t.id})">🔄 Quét</button>
                <button class="btn ${isPaused ? 'btn-success' : 'btn-outline'} btn-sm" onclick="toggleTeamPause(${t.id}, ${!isPaused})">
                  ${isPaused ? '▶ Mở' : '⏸ Dừng'}
                </button>
              </div>
            </div>
          `;
        }).join('');
      }

      const tbody = document.getElementById('teamsTableBody');
      tbody.innerHTML = filtered.map(t => `
        <tr>
          <td>#${t.id}</td>
          <td><strong>${esc(t.team_name || '-')}</strong></td>
          <td><code>${esc(t.external_team_id)}</code></td>
          <td>${t.capacity_detected ?? '-'}</td>
          <td>${t.members_count ?? 0}</td>
          <td>${t.pending_count ?? 0}</td>
          <td style="color:#34d399; font-weight:700;">${t.free_seats ?? 0}</td>
          <td>${t.ops_paused ? '<span class="status-badge badge-paused">Tạm dừng</span>' : '<span class="status-badge badge-ok">Hoạt động</span>'}</td>
          <td>${t.profile_synced_at ? t.profile_synced_at.slice(11, 19) : '-'}</td>
          <td>
            <button class="btn btn-outline btn-sm" onclick="openTeamRoster(${t.id})">Xem</button>
            <button class="btn btn-outline btn-sm" onclick="scanSingleTeam(${t.id})">Quét</button>
          </td>
        </tr>
      `).join('');
    }

    function toggleTeamsView() {
      _IS_GRID_VIEW = !_IS_GRID_VIEW;
      document.getElementById('teamsGridContainer').style.display = _IS_GRID_VIEW ? 'grid' : 'none';
      document.getElementById('teamsTableContainer').style.display = _IS_GRID_VIEW ? 'none' : 'block';
      document.getElementById('btnToggleView').textContent = _IS_GRID_VIEW ? '📋 Chuyển sang dạng Bảng' : '🔲 Chuyển sang dạng Lưới';
    }

    function filterTeams() {
      renderTeams();
    }

    function renderInvites() {
      const q = (document.getElementById('orderSearchInput').value || '').toLowerCase().trim();
      const statusFilter = document.getElementById('orderStatusFilter').value;

      const filtered = _GLOBAL_INVITES.filter(inv => {
        const code = (inv.order_code || '').toLowerCase();
        const em = (inv.email || inv.email_masked || '').toLowerCase();
        const matchesQuery = !q || code.includes(q) || em.includes(q);

        if (!matchesQuery) return false;
        if (statusFilter !== 'all' && inv.status !== statusFilter) return false;
        return true;
      });

      const tbody = document.getElementById('invitesTableBody');
      if (filtered.length === 0) {
        tbody.innerHTML = '<tr><td colspan="10" style="text-align:center; color:var(--text-muted); padding:30px;">Không tìm thấy đơn hàng nào.</td></tr>';
        return;
      }

      tbody.innerHTML = filtered.map(inv => {
        const teamName = inv.team_id ? `Team #${inv.team_id}` : 'Tự động';
        return `
          <tr>
            <td>#${inv.id}</td>
            <td><strong>${esc(inv.order_code)}</strong></td>
            <td><code style="color:#cbd5e1;">${esc(inv.email || inv.email_masked)}</code></td>
            <td><span style="font-size:12px; color:#38bdf8;">${esc(teamName)}</span></td>
            <td>${renderInviteBadge(inv.status)}</td>
            <td><span style="font-size:11px; padding:2px 7px; border-radius:4px; background:rgba(30,41,59,0.8); color:#94a3b8; border:1px solid rgba(255,255,255,0.06);">${esc(inv.hold_state || '-')}</span></td>
            <td>${inv.joined_at ? inv.joined_at.slice(0, 19).replace('T', ' ') : '-'}</td>
            <td>${inv.attempt || 1}/3</td>
            <td style="font-size:11px; color:#ef4444; max-width:180px; overflow:hidden; text-overflow:ellipsis;">${esc(inv.failure_reason || inv.last_error || '-')}</td>
            <td>
              <div style="display:flex; gap:6px;">
                ${inv.status !== 'joined' ? `<button class="btn btn-outline btn-sm" title="Xác nhận khách đã vào thành công" onclick="resolveInvite('${esc(inv.order_code)}', 'joined')">✓ Đã Vào</button>` : ''}
                ${inv.status === 'failed' || inv.status === 'expired' ? `<button class="btn btn-outline btn-sm" title="Gửi lại thư mời" onclick="reinviteOrder('${esc(inv.order_code)}')">🔄 Mời lại</button>` : ''}
              </div>
            </td>
          </tr>
        `;
      }).join('');
    }

    function filterOrders() {
      renderInvites();
    }

    function openTeamRoster(teamId) {
      const team = _GLOBAL_TEAMS.find(t => t.id === teamId);
      if (!team) return;
      _CURRENT_MODAL_TEAM = team;

      document.getElementById('modalTeamName').textContent = `👥 ${team.team_name || 'Đội Canva'}`;
      document.getElementById('modalTeamSub').textContent = `Mã Brand ID: ${team.external_team_id} · Dung lượng: ${team.members_count || 0}/${team.capacity_detected || 0} ghế`;

      const roster = team.roster || { members: [], pending: [] };
      document.getElementById('modalMembersCount').textContent = roster.members.length;
      document.getElementById('modalPendingCount').textContent = roster.pending.length;

      renderModalRoster(roster);
      document.getElementById('rosterModal').classList.add('show');
    }

    function closeRosterModal() {
      document.getElementById('rosterModal').classList.remove('show');
    }

    function switchModalTab(tab) {
      if (tab === 'members') {
        document.getElementById('modalTabMembersBtn').classList.add('active');
        document.getElementById('modalTabPendingBtn').classList.remove('active');
        document.getElementById('modalMembersContainer').style.display = 'block';
        document.getElementById('modalPendingContainer').style.display = 'none';
      } else {
        document.getElementById('modalTabMembersBtn').classList.remove('active');
        document.getElementById('modalTabPendingBtn').classList.add('active');
        document.getElementById('modalMembersContainer').style.display = 'none';
        document.getElementById('modalPendingContainer').style.display = 'block';
      }
    }

    function renderModalRoster(roster) {
      const q = (document.getElementById('modalSearchInput').value || '').toLowerCase().trim();

      const members = (roster.members || []).filter(m => {
        const em = (m.email || '').toLowerCase();
        const name = (m.display_name || '').toLowerCase();
        return !q || em.includes(q) || name.includes(q);
      });

      const mBody = document.getElementById('modalMembersTableBody');
      if (members.length === 0) {
        mBody.innerHTML = '<tr><td colspan="7" style="text-align:center; color:var(--text-muted); padding:20px;">Không có thành viên nào.</td></tr>';
      } else {
        mBody.innerHTML = members.map((m, idx) => `
          <tr>
            <td>${idx + 1}</td>
            <td><strong>${esc(m.display_name || '-')}</strong></td>
            <td><code>${esc(m.email || '-')}</code></td>
            <td><span class="status-badge" style="background:rgba(30,41,59,0.8); color:#38bdf8; border:1px solid rgba(56,189,248,0.3);">${esc(m.role || 'MEMBER')}</span></td>
            <td><code style="font-size:11px; color:#94a3b8;">${esc(m.user_id || '-')}</code></td>
            <td>${m.joined_at ? m.joined_at.slice(0, 19).replace('T', ' ') : '-'}</td>
            <td>${esc(m.order_code || '-')}</td>
          </tr>
        `).join('');
      }

      const pending = roster.pending || [];
      const pBody = document.getElementById('modalPendingTableBody');
      if (pending.length === 0) {
        pBody.innerHTML = '<tr><td colspan="3" style="text-align:center; color:var(--text-muted); padding:20px;">Không có lời mời nào đang chờ.</td></tr>';
      } else {
        pBody.innerHTML = pending.map(p => `
          <tr>
            <td><code>${esc(p.email)}</code></td>
            <td><span class="status-badge badge-paused">${esc(p.role || 'MEMBER')}</span></td>
            <td>
              <button class="btn btn-danger btn-sm" onclick="revokePendingInvite('${esc(p.email)}')">Thu hồi</button>
            </td>
          </tr>
        `).join('');
      }
    }

    function filterModalRoster() {
      if (_CURRENT_MODAL_TEAM && _CURRENT_MODAL_TEAM.roster) {
        renderModalRoster(_CURRENT_MODAL_TEAM.roster);
      }
    }

    async function revokePendingInvite(email) {
      if (!_CURRENT_MODAL_TEAM) return;
      if (!confirm(`Bạn có chắc muốn thu hồi lời mời của ${email} trên Canva?`)) return;

      const res = await fetch(`/admin/teams/${_CURRENT_MODAL_TEAM.id}/pending/delete`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email }),
      });
      if (res.ok) {
        await scanSingleTeam(_CURRENT_MODAL_TEAM.id);
        openTeamRoster(_CURRENT_MODAL_TEAM.id);
      } else {
        alert('Không thể thu hồi lời mời.');
      }
    }

    async function toggleTeamPause(teamId, opsPaused) {
      await fetch(`/admin/teams/${teamId}/ops-pause`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ops_paused: opsPaused, reason: 'Admin click toggle' }),
      });
      await loadDashboard(false);
    }

    async function scanSingleTeam(teamId) {
      const btn = event?.target;
      if (btn) btn.textContent = '⏳...';
      try {
        const res = await fetch(`/admin/teams/${teamId}/scan`, { method: 'POST' });
        const data = await res.json();
        if (data.status === 'ok') {
          await loadDashboard(false);
          if (_CURRENT_MODAL_TEAM && _CURRENT_MODAL_TEAM.id === teamId) {
            openTeamRoster(teamId);
          }
        }
      } finally {
        if (btn) btn.textContent = '🔄 Quét';
      }
    }

    async function scanAllFromCanva() {
      const btn = document.getElementById('btnScanAll');
      btn.textContent = '⏳ Đang quét đồng bộ từ Canva...';
      btn.disabled = true;
      try {
        await fetch('/admin/teams/scan-all', { method: 'POST' });
        await loadDashboard(false);
      } finally {
        btn.textContent = '⚡ Quét Tất Cả Từ Canva';
        btn.disabled = false;
      }
    }

    async function resolveInvite(orderCode, resolution) {
      if (!confirm(`Xác nhận trạng thái đơn ${orderCode} thành "${resolution}"?`)) return;
      await fetch(`/admin/invites/${encodeURIComponent(orderCode)}/resolve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resolution, note: 'Admin xác nhận thủ công' }),
      });
      await loadDashboard(false);
    }

    async function reinviteOrder(orderCode) {
      const res = await fetch(`/admin/invites/${encodeURIComponent(orderCode)}/reinvite`, { method: 'POST' });
      const data = await res.json();
      if (res.ok) {
        alert(`Đã gửi lại lời mời cho đơn ${orderCode}!`);
        await loadDashboard(false);
      } else {
        alert(`Lỗi gửi lại: ${data.detail || JSON.stringify(data)}`);
      }
    }

    function openTestInviteModal() {
      document.getElementById('inviteModal').classList.add('show');
    }
    function closeTestInviteModal() {
      document.getElementById('inviteModal').classList.remove('show');
    }

    document.getElementById('modalInviteForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const alertBox = document.getElementById('modalInviteAlert');
      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = '⏳ Đang tiếp nhận đơn và gửi lời mời lên Canva...';
      const fd = new FormData(e.target);
      const res = await fetch('/admin/test-invite', { method: 'POST', body: fd });
      const data = await res.json();
      if (!res.ok) {
        alertBox.className = 'alert show alert-err';
        alertBox.textContent = '❌ Lỗi: ' + (data.detail || JSON.stringify(data));
        return;
      }
      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = `✅ Thành công! Đã gửi lời mời cho đơn ${fd.get('order_code')}.`;
      await loadDashboard(false);
      setTimeout(() => closeTestInviteModal(), 1500);
    });

    document.getElementById('quickForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const alertBox = document.getElementById('quickAlert');
      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = '⏳ Đang phân tích Cookie và quét thông tin Team từ Canva...';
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
      alertBox.innerHTML = `✅ <strong>Nạp thành công!</strong> Đội: <strong>${esc(sc.team_name || data.external_team_id)}</strong> · Tổng ghế: <strong>${sc.capacity_detected ?? '-'}</strong> · Thành viên hiện tại: <strong>${sc.members_count ?? '-'}</strong> · Còn trống: <strong>${sc.free_seats ?? '-'} ghế</strong>`;
      await loadDashboard(false);
    });

    function copyText(txt) {
      navigator.clipboard.writeText(txt);
      alert('Đã copy: ' + txt);
    }

    function copyApiKey() {
      const key = document.getElementById('apiKeyDisplay').textContent.trim();
      navigator.clipboard.writeText(key);
      alert('Đã copy API Secret Key!');
    }

    function copySnippet(btn) {
      const code = btn.parentElement.textContent.replace('Copy', '').trim();
      navigator.clipboard.writeText(code);
      btn.textContent = 'Đã copy!';
      setTimeout(() => btn.textContent = 'Copy', 1500);
    }

    async function loadTelegramConfig() {
      try {
        const res = await fetch('/admin/telegram/config');
        const data = await res.json();
        if (data.bot_token) {
          document.getElementById('inputBotToken').value = data.bot_token;
        }
        if (data.admin_ids) {
          document.getElementById('inputAdminIds').value = data.admin_ids;
        }

        const isRunning = data.is_running;
        const badge = document.getElementById('botStatusBadge');
        const navBadge = document.getElementById('navBotBadge');
        const btnStart = document.getElementById('btnStartBot');
        const btnStop = document.getElementById('btnStopBot');
        const nameDisp = document.getElementById('botNameDisplay');

        if (isRunning) {
          badge.innerHTML = '<span class="status-badge badge-ok">🟢 ĐANG CHẠY</span>';
          navBadge.textContent = 'Bật';
          navBadge.style.background = '#10b981';
          btnStart.style.display = 'none';
          btnStop.style.display = 'flex';
          const info = data.bot_info || {};
          nameDisp.innerHTML = `<strong>${esc(info.first_name || 'Bot')}</strong> (<a href="https://t.me/${esc(info.username)}" target="_blank" style="color:#38bdf8;">@${esc(info.username)}</a>)`;
        } else {
          badge.innerHTML = '<span class="status-badge badge-paused">🔴 ĐÃ DỪNG</span>';
          navBadge.textContent = 'Tắt';
          navBadge.style.background = '#475569';
          btnStart.style.display = 'flex';
          btnStop.style.display = 'none';
          nameDisp.textContent = data.bot_token ? 'Đã cấu hình (Chưa bật)' : 'Chưa kết nối';
        }
      } catch (err) {
        console.error('Lỗi load telegram config:', err);
      }
    }

    async function saveTelegramConfig() {
      const token = document.getElementById('inputBotToken').value.trim();
      const adminIds = document.getElementById('inputAdminIds').value.trim();
      const alertBox = document.getElementById('botConfigAlert');

      const fd = new FormData();
      fd.append('bot_token', token);
      fd.append('admin_ids', adminIds);

      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = '⏳ Đang lưu cấu hình...';

      const res = await fetch('/admin/telegram/config', { method: 'POST', body: fd });
      if (res.ok) {
        alertBox.className = 'alert show alert-ok';
        alertBox.textContent = '✅ Đã lưu cấu hình Bot Telegram thành công!';
        await loadTelegramConfig();
        setTimeout(() => alertBox.classList.remove('show'), 3000);
      } else {
        alertBox.className = 'alert show alert-err';
        alertBox.textContent = '❌ Lỗi lưu cấu hình.';
      }
    }

    async function testTelegramToken() {
      const token = document.getElementById('inputBotToken').value.trim();
      const alertBox = document.getElementById('botControlAlert');
      if (!token) {
        alert('Vui lòng nhập Token trước khi kiểm tra!');
        return;
      }
      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = '⏳ Đang kết nối tới máy chủ Telegram kiểm tra Token...';

      const fd = new FormData();
      fd.append('bot_token', token);
      const res = await fetch('/admin/telegram/test', { method: 'POST', body: fd });
      const data = await res.json();

      if (data.success) {
        const bot = data.bot || {};
        alertBox.className = 'alert show alert-ok';
        alertBox.innerHTML = `✅ <strong>Kết nối thành công!</strong> Tên Bot: <strong>${esc(bot.first_name)}</strong> (@${esc(bot.username)}) · ID: ${bot.id}`;
      } else {
        alertBox.className = 'alert show alert-err';
        alertBox.textContent = '❌ Lỗi Token: ' + (data.error || 'Token không hợp lệ.');
      }
    }

    async function startTelegramBot() {
      const token = document.getElementById('inputBotToken').value.trim();
      const adminIds = document.getElementById('inputAdminIds').value.trim();
      const alertBox = document.getElementById('botControlAlert');

      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = '⏳ Đang khởi động Bot Telegram...';

      const fd = new FormData();
      fd.append('bot_token', token);
      fd.append('admin_ids', adminIds);

      const res = await fetch('/admin/telegram/start', { method: 'POST', body: fd });
      const data = await res.json();

      if (data.status === 'ok') {
        alertBox.className = 'alert show alert-ok';
        alertBox.textContent = `🚀 Bot Telegram @${data.bot?.username || ''} đã khởi động thành công và sẵn sàng nhận lệnh!`;
        await loadTelegramConfig();
        await loadTelegramLogs();
      } else {
        alertBox.className = 'alert show alert-err';
        alertBox.textContent = '❌ Không thể bật bot: ' + (data.error || JSON.stringify(data));
      }
    }

    async function stopTelegramBot() {
      const alertBox = document.getElementById('botControlAlert');
      const res = await fetch('/admin/telegram/stop', { method: 'POST' });
      alertBox.className = 'alert show alert-ok';
      alertBox.textContent = '⏹ Đã dừng Bot Telegram.';
      await loadTelegramConfig();
      await loadTelegramLogs();
      setTimeout(() => alertBox.classList.remove('show'), 3000);
    }

    async function loadTelegramLogs() {
      try {
        const res = await fetch('/admin/telegram/logs');
        const data = await res.json();
        const logs = data.logs || [];
        const box = document.getElementById('botLogsContainer');
        if (logs.length === 0) {
          box.innerHTML = '<div style="color:var(--text-dim);">Chưa có nhật ký hoạt động.</div>';
          return;
        }
        box.innerHTML = logs.map(l => {
          const color = l.type === 'error' ? '#f87171' : (l.type === 'success' ? '#34d399' : '#94a3b8');
          return `<div><span style="color:#64748b;">[${esc(l.time)}]</span> <span style="color:${color};">${esc(l.text)}</span></div>`;
        }).join('');
      } catch (err) {}
    }

    function toggleTokenVisibility() {
      const input = document.getElementById('inputBotToken');
      const btn = event.target;
      if (input.type === 'password') {
        input.type = 'text';
        btn.textContent = 'Ẩn';
      } else {
        input.type = 'password';
        btn.textContent = 'Hiện';
      }
    }

    // Auto-load
    loadDashboard(false);
    loadTelegramConfig();
  </script>
</body>
</html>
"""

class TelegramBotEngine:
    def __init__(self):
        self.is_running = False
        self.task: asyncio.Task | None = None
        self.bot_info: dict | None = None
        self.token: str = ""
        self.admin_ids: list[int] = []
        self.auto_start: bool = True
        self.logs: list[dict] = []
        self.user_states: dict[int, str] = {} # chat_id -> state

    def add_log(self, text: str, log_type: str = "info"):
        from datetime import datetime, timezone
        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S")
        self.logs.insert(0, {"time": now_str, "text": text, "type": log_type})
        if len(self.logs) > 50:
            self.logs = self.logs[:50]

    async def test_token(self, token: str) -> dict:
        import httpx
        clean_token = token.strip()
        if not clean_token:
            return {"success": False, "error": "Token không được để trống"}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(f"https://api.telegram.org/bot{clean_token}/getMe")
                data = res.json()
                if data.get("ok"):
                    return {"success": True, "bot": data.get("result", {})}
                return {"success": False, "error": data.get("description", "Token không hợp lệ")}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    async def start(self, token: str, admin_ids: list[int], conn: sqlite3.Connection):
        if self.is_running:
            return {"status": "already_running"}
        test_res = await self.test_token(token)
        if not test_res.get("success"):
            return {"status": "error", "error": test_res.get("error")}

        self.token = token.strip()
        self.admin_ids = admin_ids
        self.bot_info = test_res.get("bot", {})
        self.is_running = True
        self.add_log(f"Khởi động Bot: @{self.bot_info.get('username')}", "success")

        # Launch polling loop in background
        self.task = asyncio.create_task(self._poll_loop())
        return {"status": "ok", "bot": self.bot_info}

    async def stop(self):
        if not self.is_running:
            return {"status": "not_running"}
        self.is_running = False
        if self.task:
            self.task.cancel()
            self.task = None
        self.add_log("Đã dừng Bot Telegram", "warning")
        return {"status": "stopped"}

    async def _poll_loop(self):
        import httpx
        from app.api.routes import _resolve_db_path
        from app.db.connection import connect
        from app.service import invites as invites_svc
        from app.service.stock import pool_available
        from worker.runner import run_worker_tick
        import uuid

        offset = 0
        client = httpx.AsyncClient(timeout=30.0)
        self.add_log("Vòng lặp Polling Telegram bắt đầu", "info")

        try:
            while self.is_running:
                try:
                    res = await client.post(
                        f"https://api.telegram.org/bot{self.token}/getUpdates",
                        json={"offset": offset, "timeout": 15},
                    )
                    data = res.json()
                    if not data.get("ok"):
                        await asyncio.sleep(5)
                        continue

                    updates = data.get("result", [])
                    for up in updates:
                        offset = up["update_id"] + 1
                        msg = up.get("message")
                        cb = up.get("callback_query")

                        db_path = _resolve_db_path()
                        conn = connect(db_path)

                        try:
                            # 1. Handle Inline Button Clicks
                            if cb:
                                chat_id = cb["message"]["chat"]["id"]
                                msg_id = cb["message"]["message_id"]
                                cb_id = cb["id"]
                                data_code = cb.get("data", "")
                                await client.post(f"https://api.telegram.org/bot{self.token}/answerCallbackQuery", json={"callback_query_id": cb_id})

                                if data_code == "btn_stock":
                                    avail, _ = pool_available(conn, "canva_default")
                                    await client.post(
                                        f"https://api.telegram.org/bot{self.token}/sendMessage",
                                        json={
                                            "chat_id": chat_id,
                                            "text": f"📊 <b>KHO GHẾ CANVA HIỆN TẠI</b>\n\n• Ghế trống khả dụng: <b>{avail} ghế</b>\n• Thời gian nhận thư mời: <b>2 - 5 giây</b>",
                                            "parse_mode": "HTML",
                                            "reply_markup": {"inline_keyboard": [[{"text": "🚀 Nhận Lời Mời Ngay", "callback_data": "btn_buy"}]]}
                                        }
                                    )
                                elif data_code == "btn_buy":
                                    avail, _ = pool_available(conn, "canva_default")
                                    if avail <= 0:
                                        await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": "❌ Hiện tại hệ thống đang tạm hết ghế trống. Vui lòng quay lại sau ít phút!"})
                                    else:
                                        self.user_states[chat_id] = "WAITING_EMAIL"
                                        await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": "✍️ <b>Vui lòng nhập Email tài khoản Canva</b> của bạn vào tin nhắn tiếp theo:", "parse_mode": "HTML"})
                                elif data_code == "btn_check":
                                    self.user_states[chat_id] = "WAITING_ORDER"
                                    await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": "🔍 Vui lòng nhập <b>Mã đơn hàng</b> (ví dụ: <code>TG_123456</code> hoặc <code>DH_...</code>):", "parse_mode": "HTML"})
                                elif data_code == "btn_guide":
                                    await client.post(
                                        f"https://api.telegram.org/bot{self.token}/sendMessage",
                                        json={
                                            "chat_id": chat_id,
                                            "text": "📖 <b>HƯỚNG DẪN THAM GIA ĐỘI CANVA:</b>\n1. Nhập email tài khoản Canva.\n2. Kiểm tra hộp thư (cả mục Spam) từ Canva.\n3. Bấm <b>'Accept invitation'</b>.\n4. Đổi sang Đội mới trên Canva!",
                                            "parse_mode": "HTML"
                                        }
                                    )

                            # 2. Handle Text Messages
                            elif msg and "text" in msg:
                                chat_id = msg["chat"]["id"]
                                text = msg["text"].strip()
                                user_name = msg.get("from", {}).get("first_name", "Khách")

                                if text == "/start":
                                    self.user_states.pop(chat_id, None)
                                    avail, _ = pool_available(conn, "canva_default")
                                    welcome = (
                                        f"Xin chào <b>{user_name}</b>! 👋\n\n"
                                        f"Chào mừng bạn đến với hệ thống kích hoạt <b>Canva Pro Tự Động</b>.\n"
                                        f"🟢 <b>Ghế trống khả dụng:</b> <code>{avail} ghế</code>\n\n"
                                        "<i>Chọn chức năng bên dưới để bắt đầu:</i>"
                                    )
                                    kb = {
                                        "inline_keyboard": [
                                            [{"text": "🚀 Mua / Nhận Lời Mời Canva Pro", "callback_data": "btn_buy"}],
                                            [{"text": "🔍 Tra Cứu Đơn", "callback_data": "btn_check"}, {"text": "📦 Kho Ghế", "callback_data": "btn_stock"}],
                                            [{"text": "📖 Hướng Dẫn Vào Team", "callback_data": "btn_guide"}]
                                        ]
                                    }
                                    await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": welcome, "parse_mode": "HTML", "reply_markup": kb})

                                elif self.user_states.get(chat_id) == "WAITING_EMAIL":
                                    email = text.lower()
                                    if "@" not in email or "." not in email:
                                        await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": "⚠️ Email không hợp lệ. Vui lòng nhập lại email (vd: abc@gmail.com):"})
                                    else:
                                        self.user_states.pop(chat_id, None)
                                        order_code = f"TG_{uuid.uuid4().hex[:8].upper()}"
                                        self.add_log(f"Khách {user_name} ({chat_id}) yêu cầu mời: {email}", "info")
                                        try:
                                            admit_res = invites_svc.admit(conn, order_code=order_code, email=email, pool="canva_default", attempt=1)
                                            worker_res = run_worker_tick(conn)
                                            self.add_log(f"Đã xử lý đơn {order_code} cho {email}", "success")
                                            reply_text = (
                                                f"🎉 <b>ĐÃ GỬI LỜI MỜI CANVA THÀNH CÔNG!</b>\n\n"
                                                f"• Mã đơn: <code>{order_code}</code>\n"
                                                f"• Email nhận: <code>{email}</code>\n\n"
                                                "👉 Vui lòng mở hòm thư email của bạn (kiểm tra cả mục <b>Spam</b>) và bấm <b>Accept Invitation</b> để vào đội Canva Pro ngay!"
                                            )
                                            await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": reply_text, "parse_mode": "HTML"})

                                            # Notify admins
                                            for aid in self.admin_ids:
                                                try:
                                                    await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": aid, "text": f"🔔 <b>Đơn Canva mới qua Telegram:</b>\n• Mã đơn: <code>{order_code}</code>\n• Khách: {user_name}\n• Email: <code>{email}</code>", "parse_mode": "HTML"})
                                                except Exception:
                                                    pass
                                        except Exception as exc:
                                            self.add_log(f"Lỗi tạo đơn cho {email}: {exc}", "error")
                                            await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": f"❌ Không thể tạo đơn: {exc}"})

                                elif self.user_states.get(chat_id) == "WAITING_ORDER":
                                    self.user_states.pop(chat_id, None)
                                    oc = text.upper()
                                    detail = invites_svc.get_detail(conn, oc)
                                    if not detail:
                                        await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": f"❌ Không tìm thấy đơn hàng: <code>{oc}</code>", "parse_mode": "HTML"})
                                    else:
                                        st = detail.get("status")
                                        await client.post(f"https://api.telegram.org/bot{self.token}/sendMessage", json={"chat_id": chat_id, "text": f"📦 <b>ĐƠN HÀNG: {oc}</b>\n• Email: <code>{detail.get('email')}</code>\n• Trạng thái: <b>{st}</b>\n• Lần gửi: {detail.get('attempt')}/3", "parse_mode": "HTML"})

                        finally:
                            conn.close()

                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self.add_log(f"Lỗi polling: {exc}", "error")
                    await asyncio.sleep(5)
        finally:
            await client.aclose()
            self.is_running = False

_TELEGRAM_ENGINE = TelegramBotEngine()

def create_admin_app() -> FastAPI:
    admin = FastAPI(title="vhps-canva-admin-ui")


    # --- Telegram Bot Management Endpoints ---
    @admin.get("/admin/telegram/config")
    async def get_telegram_config(conn: sqlite3.Connection = Depends(get_db)) -> dict:
        conn.execute("CREATE TABLE IF NOT EXISTS system_config (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        rows = conn.execute("SELECT key, value FROM system_config").fetchall()
        cfg = {r["key"]: r["value"] for r in rows}

        bot_token = cfg.get("telegram_bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        admin_ids = cfg.get("telegram_admin_ids") or os.environ.get("ADMIN_TELEGRAM_IDS", "")
        auto_start = cfg.get("telegram_auto_start", "1") == "1"

        return {
            "bot_token": bot_token,
            "admin_ids": admin_ids,
            "auto_start": auto_start,
            "is_running": _TELEGRAM_ENGINE.is_running,
            "bot_info": _TELEGRAM_ENGINE.bot_info,
        }

    @admin.post("/admin/telegram/config")
    async def save_telegram_config(
        bot_token: str = Form(""),
        admin_ids: str = Form(""),
        auto_start: bool = Form(True),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        conn.execute("CREATE TABLE IF NOT EXISTS system_config (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        now = _now()
        with write_txn(conn) as txn:
            for k, v in [
                ("telegram_bot_token", bot_token.strip()),
                ("telegram_admin_ids", admin_ids.strip()),
                ("telegram_auto_start", "1" if auto_start else "0"),
            ]:
                txn.execute(
                    "INSERT INTO system_config (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (k, v, now),
                )
        return {"status": "ok"}

    @admin.post("/admin/telegram/test")
    async def test_telegram_token(bot_token: str = Form(...)) -> dict:
        return await _TELEGRAM_ENGINE.test_token(bot_token)

    @admin.post("/admin/telegram/start")
    async def start_telegram_bot(
        bot_token: str = Form(None),
        admin_ids: str = Form(""),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        token = bot_token
        if not token:
            row = conn.execute("SELECT value FROM system_config WHERE key = 'telegram_bot_token'").fetchone()
            if row:
                token = row[0]
        if not token:
            raise HTTPException(status_code=400, detail="Chưa có Telegram Bot Token!")

        a_ids = []
        for s in admin_ids.replace(",", " ").split():
            try:
                a_ids.append(int(s.strip()))
            except ValueError:
                pass

        return await _TELEGRAM_ENGINE.start(token, a_ids, conn)

    @admin.post("/admin/telegram/stop")
    async def stop_telegram_bot() -> dict:
        return await _TELEGRAM_ENGINE.stop()

    @admin.get("/admin/telegram/logs")
    async def get_telegram_logs() -> dict:
        return {"logs": _TELEGRAM_ENGINE.logs, "is_running": _TELEGRAM_ENGINE.is_running}

    @admin.get("/admin/config-summary")
    async def get_config_summary() -> dict:
        secret = os.environ.get("CANVA_API_SECRET", "6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72")
        return {
            "api_url": "http://127.0.0.1:8080/v1",
            "api_key": secret,
            "docs_url": "http://127.0.0.1:8080/docs",
            "db_path": os.environ.get("CANVA_DB_PATH", "./data/canva.db"),
            "itoken_url": os.environ.get("CANVA_I_TOKEN_URL", "http://127.0.0.1:8787/mint-i"),
        }

    @admin.post("/admin/teams/{team_id}/scan")
    async def admin_scan_single_team(
        team_id: int,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if not t or not t["external_team_id"]:
            raise HTTPException(status_code=404, detail="team_not_found")
        roster = _scan_and_cache_team(conn, t)
        t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        return {
            "status": "ok",
            "team_id": team_id,
            "external_team_id": t_after["external_team_id"],
            "team_name": t_after["team_name"],
            "capacity_detected": t_after["capacity_detected"],
            "members_count": len(roster["members"]),
            "pending_count": len(roster["pending"]),
            "free_seats": team_free_seats(conn, t_after),
            "roster": roster,
        }

    @admin.post("/admin/invites/{order_code}/reinvite")
    async def admin_reinvite_order(
        order_code: str,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        from app.service import invites as invites_svc
        from worker.runner import run_worker_tick
        inv = conn.execute("SELECT * FROM invites WHERE order_code = ? ORDER BY attempt DESC LIMIT 1", (order_code,)).fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="order_not_found")
        new_attempt = (inv["attempt"] or 1) + 1
        res = invites_svc.reinvite(conn, order_code=order_code, email=inv["email"], attempt=new_attempt)
        worker_summary = run_worker_tick(conn)
        return {"status": "ok", "reinvite": res, "worker_tick": worker_summary["processed"]}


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
