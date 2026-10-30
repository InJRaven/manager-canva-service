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
        "SELECT * FROM invites WHERE status IN ('queued', 'inviting', 'invited', 'revoking', 'vanished')",
    ).fetchall()
    for o_inv in open_invites:
        o_email = o_inv["email"].strip().lower()
        if o_email in member_emails:
            try:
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
            except Exception as e:
                logger.warning("Auto-reconcile invite exception for %s: %s", o_inv["id"], e)

    # 3. Synchronize team_members persistent history
    existing_rows = conn.execute(
        "SELECT * FROM team_members WHERE team_id = ?", (team_id,)
    ).fetchall()
    existing_map = {r["email"]: dict(r) for r in existing_rows}
    is_first_scan = len(existing_map) == 0

    # 3a. Remove members who left or were kicked from Canva
    member_emails_set = {
        (m.get("email") or "").strip().lower() for m in members_raw if m.get("email")
    }
    if not is_first_scan:
        for ex_email in list(existing_map.keys()):
            if ex_email.lower().strip() not in member_emails_set:
                with write_txn(conn) as txn:
                    txn.execute(
                        "DELETE FROM team_members WHERE team_id = ? AND LOWER(TRIM(email)) = ?",
                        (team_id, ex_email),
                    )
                    txn.execute(
                        """
                        UPDATE invites
                           SET status = 'closed',
                               closed_at = ?,
                               updated_at = ?
                         WHERE (team_id = ? OR pool = ?)
                           AND LOWER(TRIM(email)) = ?
                           AND status = 'joined'
                        """,
                        (now_iso, now_iso, team_id, team_row["pool"], ex_email),
                    )
                existing_map.pop(ex_email, None)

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
  <title>Canva Multi-Team — Hệ Thống Quản Trị Admin Portal</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  
  <!-- React 18 & Babel Standalone -->
  <script src="https://unpkg.com/react@18/umd/react.production.min.js" crossorigin></script>
  <script src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js" crossorigin></script>
  <script src="https://unpkg.com/@babel/standalone/babel.min.js"></script>

  <style>
    :root {
      --bg-app: #080c16;
      --bg-sidebar: #0d121f;
      --bg-header: rgba(13, 18, 31, 0.85);
      --bg-card: #121829;
      --bg-card-subtle: #0a0f1d;
      --bg-card-hover: #182035;
      
      --color-primary: #6366f1;
      --color-primary-hover: #4f46e5;
      --color-primary-light: rgba(99, 102, 241, 0.12);
      
      --color-success: #10b981;
      --color-success-hover: #059669;
      --color-success-light: rgba(16, 185, 129, 0.12);
      
      --color-warning: #f59e0b;
      --color-warning-light: rgba(245, 158, 11, 0.12);
      
      --color-danger: #ef4444;
      --color-danger-hover: #dc2626;
      --color-danger-light: rgba(239, 68, 68, 0.12);
      
      --color-border: rgba(255, 255, 255, 0.08);
      --color-border-bright: rgba(255, 255, 255, 0.15);
      --color-border-active: rgba(99, 102, 241, 0.4);
      
      --text-main: #f8fafc;
      --text-muted: #94a3b8;
      --text-dim: #64748b;
      
      --radius-sm: 6px;
      --radius-md: 8px;
      --radius-lg: 12px;
      
      --shadow-card: 0 4px 16px -2px rgba(0, 0, 0, 0.4), 0 0 0 1px var(--color-border);
      --shadow-elevated: 0 12px 32px -4px rgba(0, 0, 0, 0.6), 0 0 0 1px var(--color-border-bright);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    
    body {
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      background: var(--bg-app);
      color: var(--text-main);
      min-height: 100vh;
      font-size: 13px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
      display: flex;
    }

    a { color: #818cf8; text-decoration: none; cursor: pointer; }
    a:hover { text-decoration: underline; }
    
    code, pre {
      font-family: 'JetBrains Mono', Consolas, monospace;
    }

    /* Scrollbars */
    ::-webkit-scrollbar { width: 6px; height: 6px; }
    ::-webkit-scrollbar-track { background: rgba(0, 0, 0, 0.2); }
    ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.15); border-radius: 4px; }
    ::-webkit-scrollbar-thumb:hover { background: rgba(255, 255, 255, 0.25); }

    /* Accessibility focus ring */
    :focus-visible {
      outline: 2px solid var(--color-primary);
      outline-offset: 2px;
    }

    @keyframes spin {
      from { transform: rotate(0deg); }
      to { transform: rotate(360deg); }
    }
    .spinner {
      animation: spin 0.8s linear infinite;
    }
  </style>
</head>
<body>
  <div id="root" style="width: 100%; display: flex; min-height: 100vh;"></div>

  <script type="text/babel">
    const { useState, useEffect, useMemo, useCallback, useRef } = React;

    // --- Lucide/Heroicon Style Clean SVG Icons ---
    const Icon = ({ name, size = 16, color = "currentColor", className = "" }) => {
      const paths = {
        grid: <><rect x="3" y="3" width="7" height="7" /><rect x="14" y="3" width="7" height="7" /><rect x="14" y="14" width="7" height="7" /><rect x="3" y="14" width="7" height="7" /></>,
        flash: <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2" />,
        inbox: <><polyline points="22 12 16 12 14 15 10 15 8 12 2 12" /><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z" /></>,
        teams: <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2 M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zm14 10v-2a4 4 0 0 0-3-3.87 M16 3.13a4 4 0 0 1 0 7.75" />,
        bot: <><rect x="3" y="11" width="18" height="10" rx="2" /><circle cx="12" cy="5" r="2" /><path d="M12 7v4 M8 16h.01 M16 16h.01" /></>,
        terminal: <><polyline points="4 17 10 11 4 5" /><line x1="12" y1="19" x2="20" y2="19" /></>,
        settings: <><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z" /></>,
        check: <polyline points="20 6 9 17 4 12" />,
        alert: <><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" /><line x1="12" y1="9" x2="12" y2="13" /><line x1="12" y1="17" x2="12.01" y2="17" /></>,
        refresh: <><polyline points="23 4 23 10 17 10" /><polyline points="1 20 1 14 7 14" /><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15" /></>,
        send: <><line x1="22" y1="2" x2="11" y2="13" /><polygon points="22 2 15 22 11 13 2 9 22 2" /></>,
        search: <><circle cx="11" cy="11" r="8" /><line x1="21" y1="21" x2="16.65" y2="16.65" /></>,
        copy: <><rect x="9" y="9" width="13" height="13" rx="2" ry="2" /><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" /></>,
        external: <><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" /><polyline points="15 3 21 3 21 9" /><line x1="10" y1="14" x2="21" y2="3" /></>,
        user: <><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" /><circle cx="12" cy="7" r="4" /></>,
        x: <><line x1="18" y1="6" x2="6" y2="18" /><line x1="6" y1="6" x2="18" y2="18" /></>,
        shield: <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />,
        download: <><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" /><polyline points="7 10 12 15 17 10" /><line x1="12" y1="15" x2="12" y2="3" /></>,
        chevronRight: <polyline points="9 18 15 12 9 6" />,
        eye: <><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" /></>,
        eyeOff: <><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24" /><line x1="1" y1="1" x2="23" y2="23" /></>
      };

      return (
        <svg
          width={size}
          height={size}
          viewBox="0 0 24 24"
          fill="none"
          stroke={color}
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          className={className}
          style={{ display: 'inline-block', verticalAlign: 'middle', flexShrink: 0 }}
        >
          {paths[name] || <circle cx="12" cy="12" r="10" />}
        </svg>
      );
    };

    const generateOrderCode = () => {
      const now = new Date();
      const rand = Math.floor(1000 + Math.random() * 9000);
      return `DH_${now.getFullYear()}${String(now.getMonth()+1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}_${rand}`;
    };

    // --- Master Enterprise Admin App ---
    function EnterpriseAdminPortal() {
      // Views: 'overview' | 'operations' | 'orders' | 'teams' | 'telegram' | 'api'
      const [view, setView] = useState('overview');
      const [loading, setLoading] = useState(false);
      const [toasts, setToasts] = useState([]);

      // Data
      const [teams, setTeams] = useState([]);
      const [invites, setInvites] = useState([]);
      const [configSummary, setConfigSummary] = useState(null);

      // Forms
      const [cookieInput, setCookieInput] = useState('');
      const [brandIdInput, setBrandIdInput] = useState('');
      const [cookieLoading, setCookieLoading] = useState(false);
      const [cookieResult, setCookieResult] = useState(null);

      const [orderCode, setOrderCode] = useState(generateOrderCode());
      const [customerEmail, setCustomerEmail] = useState('');
      const [inviteLoading, setInviteLoading] = useState(false);
      const [inviteResult, setInviteResult] = useState(null);

      // Filters
      const [orderSearch, setOrderSearch] = useState('');
      const [orderStatusFilter, setOrderStatusFilter] = useState('ALL');
      const [teamSearch, setTeamSearch] = useState('');

      // Roster Modal & Direct Team Invite
      const [rosterModal, setRosterModal] = useState({ open: false, team: null, members: [], pending: [], loading: false, tab: 'members' });
      const [rosterSearch, setRosterSearch] = useState('');
      const [modalInviteEmail, setModalInviteEmail] = useState('');
      const [modalInviteCode, setModalInviteCode] = useState(generateOrderCode());
      const [modalInviteLoading, setModalInviteLoading] = useState(false);

      // Telegram
      const [teleConfig, setTeleConfig] = useState({ bot_token: '', admin_ids: '', auto_start: true });
      const [teleStatus, setTeleStatus] = useState({ running: false, username: '', updates_processed: 0 });
      const [teleLogs, setTeleLogs] = useState([]);
      const [showToken, setShowToken] = useState(false);

      const addToast = useCallback((msg, type = 'info') => {
        const id = Date.now() + Math.random();
        setToasts(prev => [...prev, { id, msg, type }]);
        setTimeout(() => setToasts(prev => prev.filter(t => t.id !== id)), 4000);
      }, []);

      const loadData = useCallback(async (silent = false) => {
        if (!silent) setLoading(true);
        try {
          const [tRes, iRes, cRes] = await Promise.all([
            fetch('/admin/teams').then(r => r.json()),
            fetch('/admin/invites').then(r => r.json()),
            fetch('/admin/config-summary').then(r => r.json()).catch(() => null)
          ]);
          if (tRes && tRes.teams) setTeams(tRes.teams);
          if (iRes && iRes.invites) setInvites(iRes.invites);
          if (cRes) setConfigSummary(cRes);
        } catch (err) {
          if (!silent) addToast('Lỗi máy chủ: ' + err.message, 'error');
        } finally {
          if (!silent) setLoading(false);
        }
      }, [addToast]);

      const loadTelegram = useCallback(async () => {
        try {
          const [cfg, logs] = await Promise.all([
            fetch('/admin/telegram/config').then(r => r.json()),
            fetch('/admin/telegram/logs').then(r => r.json())
          ]);
          if (cfg) {
            setTeleConfig({ bot_token: cfg.bot_token || '', admin_ids: cfg.admin_ids || '', auto_start: !!cfg.auto_start });
            setTeleStatus({ running: !!cfg.running, username: cfg.bot_username || '', updates_processed: cfg.updates_processed || 0 });
          }
          if (logs && logs.logs) setTeleLogs(logs.logs);
        } catch (err) {}
      }, []);

      useEffect(() => {
        loadData();
        loadTelegram();
        const interval = setInterval(() => {
          loadData(true);
          if (view === 'telegram') loadTelegram();
        }, 12000);
        return () => clearInterval(interval);
      }, [loadData, loadTelegram, view]);

      // Metrics
      const metrics = useMemo(() => {
        const totalTeams = teams.length;
        const totalCapacity = teams.reduce((acc, t) => acc + (t.capacity_detected || 0), 0);
        const freeSeats = teams.reduce((acc, t) => acc + (t.free_seats || 0), 0);
        const usedSeats = Math.max(0, totalCapacity - freeSeats);
        const percent = totalCapacity > 0 ? Math.round((usedSeats / totalCapacity) * 100) : 0;
        const totalOrders = invites.length;
        const joinedOrders = invites.filter(i => i.status === 'joined').length;
        const pendingOrders = invites.filter(i => i.status === 'invited' || i.status === 'held').length;
        return { totalTeams, totalCapacity, freeSeats, usedSeats, percent, totalOrders, joinedOrders, pendingOrders };
      }, [teams, invites]);

      // Actions
      const handleImportCookie = async (e) => {
        e.preventDefault();
        setCookieResult(null);
        if (!cookieInput.trim()) return addToast('Vui lòng dán chuỗi Raw Cookie!', 'error');
        setCookieLoading(true);
        try {
          const fd = new URLSearchParams();
          if (brandIdInput.trim()) fd.append('external_team_id', brandIdInput.trim());
          fd.append('raw_cookie', cookieInput.trim());

          const res = await fetch('/admin/sessions/import-form', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: fd.toString()
          }).then(r => r.json());

          if (res.status === 'ok') {
            setCookieResult({ success: true, text: `Thành công! Team: "${res.team_name}" • Sức chứa: ${res.capacity_detected} ghế • Ghế trống: ${res.free_seats}` });
            addToast('Nạp cookie Canva thành công!', 'success');
            setCookieInput('');
            setBrandIdInput('');
            loadData(true);
          } else {
            setCookieResult({ success: false, text: res.error || 'Nạp thất bại' });
            addToast('Lỗi: ' + res.error, 'error');
          }
        } catch (err) {
          setCookieResult({ success: false, text: err.message });
        } finally {
          setCookieLoading(false);
        }
      };

      const handleSendInvite = async (e) => {
        e.preventDefault();
        setInviteResult(null);
        const email = customerEmail.trim().toLowerCase();
        if (!email || !email.includes('@')) return addToast('Vui lòng nhập đúng định dạng email!', 'error');
        const codeToSend = orderCode.trim() || generateOrderCode();
        setInviteLoading(true);
        try {
          const fd = new URLSearchParams();
          fd.append('order_code', codeToSend);
          fd.append('email', email);
          fd.append('pool', 'canva_default');
          fd.append('attempt', '1');

          const res = await fetch('/admin/test-invite', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: fd.toString()
          }).then(r => r.json());

          if (res.status === 'ok' || res.worker_tick || res.admission) {
            setInviteResult({ success: true, text: `Đã gửi lời mời Canva cho khách ${email} (Đơn: ${codeToSend})!` });
            addToast(`Đã gửi lời mời cho đơn ${codeToSend}!`, 'success');
            setCustomerEmail('');
            // Tự động sinh mã đơn mới sẵn sàng cho lượt tiếp theo
            const nextCode = generateOrderCode();
            setOrderCode(nextCode);
            loadData(true);
          } else {
            const err = res.detail || res.error || 'Lỗi gửi lời mời';
            setInviteResult({ success: false, text: err });
            addToast('Lỗi: ' + err, 'error');
          }
        } catch (err) {
          setInviteResult({ success: false, text: err.message });
        } finally {
          setInviteLoading(false);
        }
      };

      const handleResolve = async (oc) => {
        try {
          const res = await fetch(`/admin/invites/${oc}/resolve`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ resolution: 'joined', note: 'Xác nhận trực tiếp từ Admin Console' })
          }).then(r => r.json());
          if (res.status === 'ok' || res.status === 'joined') {
            addToast(`Đã xác nhận đơn ${oc} tham gia thành công!`, 'success');
            loadData(true);
          }
        } catch (err) {
          addToast('Lỗi: ' + err.message, 'error');
        }
      };

      const handleReinvite = async (oc) => {
        try {
          const res = await fetch(`/admin/invites/${oc}/reinvite`, { method: 'POST' }).then(r => r.json());
          if (res.status === 'ok') {
            addToast(`Đã xếp hàng gửi lại lời mời cho đơn ${oc}!`, 'success');
            loadData(true);
          }
        } catch (err) {
          addToast('Lỗi: ' + err.message, 'error');
        }
      };

      const openRoster = async (team) => {
        setRosterModal({ open: true, team, members: [], pending: [], loading: true, tab: 'members' });
        setRosterSearch('');
        setModalInviteEmail('');
        setModalInviteCode(generateOrderCode());
        try {
          const res = await fetch(`/admin/teams/${team.id}/roster?scan=true`).then(r => r.json());
          setRosterModal(prev => ({
            ...prev,
            members: res.members || [],
            pending: res.pending || [],
            loading: false
          }));
        } catch (err) {
          addToast('Lỗi tải thành viên: ' + err.message, 'error');
          setRosterModal(prev => ({ ...prev, loading: false }));
        }
      };

      const handleDirectTeamInvite = async (e) => {
        e.preventDefault();
        if (!rosterModal.team) return;
        const email = modalInviteEmail.trim().toLowerCase();
        if (!email || !email.includes('@')) return addToast('Vui lòng nhập đúng email!', 'error');
        const codeToSend = modalInviteCode.trim() || generateOrderCode();
        setModalInviteLoading(true);
        try {
          const fd = new URLSearchParams();
          fd.append('email', email);
          fd.append('order_code', codeToSend);
          fd.append('role', 'B');

          const res = await fetch(`/admin/teams/${rosterModal.team.id}/invite`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: fd.toString()
          }).then(r => r.json());

          if (res.status === 'ok') {
            addToast(`Đã gửi lời mời tới ${email} vào "${rosterModal.team.team_name}"!`, 'success');
            setModalInviteEmail('');
            setModalInviteCode(generateOrderCode());
            const rRes = await fetch(`/admin/teams/${rosterModal.team.id}/roster?scan=true`).then(r => r.json());
            setRosterModal(prev => ({
              ...prev,
              members: rRes.members || [],
              pending: rRes.pending || [],
              tab: (rRes.pending && rRes.pending.length > 0) ? 'pending' : 'members'
            }));
            loadData(true);
          } else {
            addToast('Lỗi: ' + (res.detail || 'Không thể gửi lời mời'), 'error');
          }
        } catch (err) {
          addToast('Lỗi gửi lời mời: ' + err.message, 'error');
        } finally {
          setModalInviteLoading(false);
        }
      };

      const handleRevokePending = async (email) => {
        if (!confirm(`Hủy lời mời Canva gửi tới: ${email}?`)) return;
        try {
          const res = await fetch(`/admin/teams/${rosterModal.team.id}/pending/delete`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email })
          }).then(r => r.json());
          if (res.status === 'ok') {
            addToast(`Đã hủy lời mời gửi tới ${email}!`, 'success');
            setRosterModal(prev => ({
              ...prev,
              pending: (prev.pending || []).filter(p => (p.email || '').toLowerCase() !== email.toLowerCase())
            }));
            loadData(true);
          } else {
            addToast('Lỗi: ' + (res.detail || 'Không thể hủy'), 'error');
          }
        } catch (err) {
          addToast('Lỗi thao tác: ' + err.message, 'error');
        }
      };

      const handleRemoveMember = async (email) => {
        if (!confirm(`Xóa thành viên ${email} khỏi Team Canva này? Thao tác này sẽ giải phóng 1 ghế!`)) return;
        try {
          const res = await fetch(`/admin/teams/${rosterModal.team.id}/members/delete`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email })
          }).then(r => r.json());
          if (res.status === 'ok') {
            addToast(`Đã thu hồi ghế của ${email}!`, 'success');
            setRosterModal(prev => ({ ...prev, members: prev.members.filter(m => m.email.toLowerCase() !== email.toLowerCase()) }));
            loadData(true);
          } else {
            addToast('Lỗi: ' + res.error, 'error');
          }
        } catch (err) {
          addToast('Lỗi: ' + err.message, 'error');
        }
      };

      // Filtered data
      const filteredOrders = useMemo(() => {
        return invites.filter(i => {
          const match = (i.order_code || '').toLowerCase().includes(orderSearch.toLowerCase()) ||
                        (i.email_masked || '').toLowerCase().includes(orderSearch.toLowerCase());
          if (!match) return false;
          if (orderStatusFilter !== 'ALL' && i.status !== orderStatusFilter) return false;
          return true;
        });
      }, [invites, orderSearch, orderStatusFilter]);

      const filteredTeams = useMemo(() => {
        return teams.filter(t => {
          return (t.team_name || '').toLowerCase().includes(teamSearch.toLowerCase()) ||
                 (t.external_team_id || '').toLowerCase().includes(teamSearch.toLowerCase());
        });
      }, [teams, teamSearch]);

      return (
        <div style={{ display: 'flex', width: '100%', minHeight: '100vh', background: 'var(--bg-app)' }}>
          {/* TOAST NOTIFICATIONS */}
          <div style={{ position: 'fixed', bottom: 20, right: 20, zIndex: 9999, display: 'flex', flexDirection: 'column', gap: 8 }}>
            {toasts.map(t => (
              <div
                key={t.id}
                style={{
                  background: t.type === 'error' ? 'var(--color-danger)' : t.type === 'success' ? 'var(--color-success)' : 'var(--color-primary)',
                  color: '#fff',
                  padding: '10px 16px',
                  borderRadius: 'var(--radius-md)',
                  fontSize: 12,
                  fontWeight: 600,
                  boxShadow: 'var(--shadow-elevated)',
                  display: 'flex',
                  alignItems: 'center',
                  gap: 8
                }}
              >
                <Icon name={t.type === 'error' ? 'alert' : t.type === 'success' ? 'check' : 'shield'} size={15} color="#fff" />
                <span>{t.msg}</span>
              </div>
            ))}
          </div>

          {/* ADMIN SIDEBAR */}
          <aside style={{
            width: 250,
            background: 'var(--bg-sidebar)',
            borderRight: '1px solid var(--color-border)',
            display: 'flex',
            flexDirection: 'column',
            justifyContent: 'space-between',
            position: 'sticky',
            top: 0,
            height: '100vh',
            flexShrink: 0
          }}>
            <div>
              {/* Brand Header */}
              <div style={{ padding: '20px 18px', borderBottom: '1px solid var(--color-border)', display: 'flex', alignItems: 'center', gap: 12 }}>
                <div style={{
                  width: 34,
                  height: 34,
                  borderRadius: 8,
                  background: 'linear-gradient(135deg, #6366f1 0%, #38bdf8 100%)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  boxShadow: '0 4px 12px rgba(99, 102, 241, 0.35)'
                }}>
                  <Icon name="shield" size={18} color="#fff" />
                </div>
                <div>
                  <div style={{ fontSize: 14, fontWeight: 800, color: '#fff', letterSpacing: '-0.2px' }}>
                    CANVA ADMIN
                  </div>
                  <div style={{ fontSize: 11, color: 'var(--color-success)', fontWeight: 600, display: 'flex', alignItems: 'center', gap: 4 }}>
                    <span style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--color-success)' }}></span>
                    Enterprise Console
                  </div>
                </div>
              </div>

              {/* Navigation Items */}
              <div style={{ padding: '16px 12px', display: 'flex', flexDirection: 'column', gap: 4 }}>
                <div style={{ fontSize: 10, fontWeight: 700, color: 'var(--text-dim)', padding: '0 8px 6px', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                  QUẢN TRỊ TRUNG TÂM
                </div>

                {[
                  { id: 'overview', label: 'Bảng Tổng Quan', icon: 'grid' },
                  { id: 'operations', label: 'Tác Vụ Nạp & Mời', icon: 'flash' },
                  { id: 'orders', label: 'Quản Lý Đơn Hàng', icon: 'inbox', badge: metrics.totalOrders },
                  { id: 'teams', label: 'Quản Lý Các Team', icon: 'teams', badge: metrics.totalTeams },
                  { id: 'telegram', label: 'Bot Telegram', icon: 'bot', live: teleStatus.running },
                  { id: 'api', label: 'Tích Hợp API', icon: 'terminal' }
                ].map(item => {
                  const active = view === item.id;
                  return (
                    <button
                      key={item.id}
                      onClick={() => setView(item.id)}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        padding: '9px 12px',
                        borderRadius: 'var(--radius-md)',
                        border: 'none',
                        background: active ? 'var(--color-primary-light)' : 'transparent',
                        color: active ? '#fff' : 'var(--text-muted)',
                        cursor: 'pointer',
                        fontSize: 13,
                        fontWeight: active ? 700 : 500,
                        transition: 'all 140ms ease',
                        textAlign: 'left'
                      }}
                      onMouseEnter={(e) => !active && (e.currentTarget.style.background = 'rgba(255, 255, 255, 0.04)')}
                      onMouseLeave={(e) => !active && (e.currentTarget.style.background = 'transparent')}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                        <Icon name={item.icon} size={16} color={active ? 'var(--color-primary)' : 'currentColor'} />
                        <span>{item.label}</span>
                      </div>
                      {item.badge !== undefined && (
                        <span style={{
                          fontSize: 11,
                          padding: '1px 6px',
                          borderRadius: 10,
                          background: active ? 'var(--color-primary)' : 'rgba(255, 255, 255, 0.06)',
                          color: '#fff',
                          fontWeight: 600
                        }}>
                          {item.badge}
                        </span>
                      )}
                      {item.live && (
                        <span style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--color-success)' }}></span>
                      )}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Sidebar Footer Info */}
            <div style={{ padding: '16px', borderTop: '1px solid var(--color-border)', background: 'var(--bg-card-subtle)' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--text-dim)', marginBottom: 6 }}>
                <span>Kho ghế:</span>
                <span style={{ color: '#fff', fontWeight: 600 }}>{metrics.usedSeats} / {metrics.totalCapacity}</span>
              </div>
              <div style={{ width: '100%', height: 4, background: 'rgba(255, 255, 255, 0.08)', borderRadius: 2, overflow: 'hidden' }}>
                <div style={{ width: `${metrics.percent}%`, height: '100%', background: metrics.percent > 85 ? 'var(--color-danger)' : 'var(--color-success)' }}></div>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, marginTop: 8 }}>
                <span style={{ color: 'var(--text-muted)' }}>Còn trống:</span>
                <span style={{ color: 'var(--color-success)', fontWeight: 700 }}>{metrics.freeSeats} ghế</span>
              </div>
            </div>
          </aside>

          {/* MAIN ADMIN WORKSPACE */}
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', minWidth: 0, overflowY: 'auto' }}>
            {/* TOP BAR / BREADCRUMBS */}
            <header style={{
              height: 56,
              background: 'var(--bg-header)',
              backdropFilter: 'blur(12px)',
              borderBottom: '1px solid var(--color-border)',
              padding: '0 24px',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              position: 'sticky',
              top: 0,
              zIndex: 30
            }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, fontSize: 13 }}>
                <span style={{ color: 'var(--text-dim)' }}>Admin Portal</span>
                <Icon name="chevronRight" size={14} color="var(--text-dim)" />
                <span style={{ color: '#fff', fontWeight: 600 }}>
                  {view === 'overview' && 'Bảng Tổng Quan Hoạt Động'}
                  {view === 'operations' && 'Tác Vụ Nạp Cookie & Gửi Lời Mời'}
                  {view === 'orders' && 'Danh Sách Quản Lý Đơn Hàng'}
                  {view === 'teams' && 'Quản Lý Danh Sách Team Canva'}
                  {view === 'telegram' && 'Cấu Hình & Quản Trị Bot Telegram'}
                  {view === 'api' && 'Tích Hợp API Lập Trình Viên'}
                </span>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <div style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  padding: '4px 10px',
                  borderRadius: 20,
                  fontSize: 11,
                  fontWeight: 600,
                  background: 'var(--color-success-light)',
                  color: 'var(--color-success)',
                  border: '1px solid rgba(16, 185, 129, 0.25)'
                }}>
                  <span style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--color-success)' }}></span>
                  <span>{metrics.freeSeats} Ghế Trống Sẵn Sàng</span>
                </div>

                <button
                  onClick={() => { loadData(); if (view === 'telegram') loadTelegram(); addToast('Đã làm mới dữ liệu!', 'info'); }}
                  disabled={loading}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    background: 'var(--bg-card)',
                    border: '1px solid var(--color-border)',
                    color: 'var(--text-main)',
                    padding: '6px 12px',
                    borderRadius: 'var(--radius-sm)',
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer'
                  }}
                >
                  <Icon name="refresh" size={13} className={loading ? 'spinner' : ''} />
                  <span>Đồng bộ</span>
                </button>
              </div>
            </header>

            {/* VIEW CONTENT */}
            <main style={{ padding: '24px', flex: 1, maxWidth: 1400, width: '100%', margin: '0 auto' }}>

              {/* VIEW 1: OVERVIEW (DASHBOARD) */}
              {view === 'overview' && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
                  {/* KPI Cards Grid */}
                  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: 14 }}>
                    {[
                      { label: 'Tổng Số Team', val: metrics.totalTeams, sub: 'Đội đang quản lý', icon: 'teams', color: 'var(--color-primary)' },
                      { label: 'Ghế Còn Trống', val: metrics.freeSeats, sub: 'Có thể bán ngay', icon: 'check', color: 'var(--color-success)', bold: true },
                      { label: 'Ghế Đã Dùng', val: `${metrics.usedSeats} / ${metrics.totalCapacity}`, sub: `${metrics.percent}% công suất`, icon: 'user', color: 'var(--color-warning)' },
                      { label: 'Đơn Đã Tham Gia', val: metrics.joinedOrders, sub: 'Khách đã vào team', icon: 'shield', color: '#38bdf8' },
                      { label: 'Đơn Đang Chờ/Mời', val: metrics.pendingOrders, sub: 'Đang xếp hàng', icon: 'inbox', color: '#a855f7' }
                    ].map((c, i) => (
                      <div key={i} style={{
                        background: 'var(--bg-card)',
                        borderRadius: 'var(--radius-lg)',
                        padding: '16px 18px',
                        boxShadow: 'var(--shadow-card)',
                        border: c.bold ? '1px solid rgba(16, 185, 129, 0.35)' : '1px solid var(--color-border)'
                      }}>
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>{c.label}</span>
                          <Icon name={c.icon} size={16} color={c.color} />
                        </div>
                        <div style={{ fontSize: 24, fontWeight: 800, color: c.bold ? 'var(--color-success)' : '#fff', marginTop: 8 }}>
                          {c.val}
                        </div>
                        <div style={{ fontSize: 11, color: 'var(--text-dim)', marginTop: 2 }}>{c.sub}</div>
                      </div>
                    ))}
                  </div>

                  {/* 2-Column Overview Split */}
                  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(440px, 1fr))', gap: 18 }}>
                    {/* Top Teams with Free Seats */}
                    <div style={{ background: 'var(--bg-card)', borderRadius: 'var(--radius-lg)', padding: 18, boxShadow: 'var(--shadow-card)' }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14 }}>
                        <h3 style={{ fontSize: 14, fontWeight: 700, color: '#fff', margin: 0 }}>Các Team Sẵn Sàng Nhận Khách</h3>
                        <button onClick={() => setView('teams')} style={{ background: 'none', border: 'none', color: '#818cf8', fontSize: 12, cursor: 'pointer' }}>Xem tất cả →</button>
                      </div>

                      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                        {teams.slice(0, 4).map(t => (
                          <div key={t.id} style={{
                            display: 'flex',
                            justifyContent: 'space-between',
                            alignItems: 'center',
                            padding: '10px 12px',
                            background: 'var(--bg-card-subtle)',
                            borderRadius: 'var(--radius-md)',
                            border: '1px solid var(--color-border)'
                          }}>
                            <div>
                              <div style={{ fontWeight: 600, color: '#fff' }}>{t.team_name}</div>
                              <div style={{ fontSize: 11, color: 'var(--text-dim)', fontFamily: 'JetBrains Mono' }}>Brand ID: {t.external_team_id || 'N/A'}</div>
                            </div>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                              <span style={{ fontSize: 13, fontWeight: 700, color: 'var(--color-success)' }}>{t.free_seats} ghế trống</span>
                              <button
                                onClick={() => openRoster(t)}
                                style={{
                                  background: 'var(--bg-card)',
                                  border: '1px solid var(--color-border)',
                                  color: 'var(--text-muted)',
                                  padding: '4px 8px',
                                  borderRadius: 'var(--radius-sm)',
                                  fontSize: 11,
                                  cursor: 'pointer'
                                }}
                              >
                                Roster
                              </button>
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>

                    {/* Quick Operations Callout */}
                    <div style={{ background: 'var(--bg-card)', borderRadius: 'var(--radius-lg)', padding: 18, boxShadow: 'var(--shadow-card)', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}>
                      <div>
                        <h3 style={{ fontSize: 14, fontWeight: 700, color: '#fff', margin: '0 0 8px' }}>Thao Tác Nhanh Quản Trị</h3>
                        <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '0 0 16px', lineHeight: 1.6 }}>
                          Hệ thống hỗ trợ nạp tự động cookie Canva, tự động gán team còn trống và gửi thư mời lập tức cho khách hàng.
                        </p>

                        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
                          <button
                            onClick={() => setView('operations')}
                            style={{
                              background: 'var(--color-primary-light)',
                              border: '1px solid rgba(99, 102, 241, 0.3)',
                              color: '#fff',
                              padding: '14px',
                              borderRadius: 'var(--radius-md)',
                              textAlign: 'left',
                              cursor: 'pointer'
                            }}
                          >
                            <Icon name="download" size={18} color="var(--color-primary)" />
                            <div style={{ fontWeight: 700, marginTop: 8 }}>Nạp Cookie Team</div>
                            <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>Thêm tài khoản Canva</div>
                          </button>

                          <button
                            onClick={() => setView('operations')}
                            style={{
                              background: 'var(--color-success-light)',
                              border: '1px solid rgba(16, 185, 129, 0.3)',
                              color: '#fff',
                              padding: '14px',
                              borderRadius: 'var(--radius-md)',
                              textAlign: 'left',
                              cursor: 'pointer'
                            }}
                          >
                            <Icon name="send" size={18} color="var(--color-success)" />
                            <div style={{ fontWeight: 700, marginTop: 8 }}>Gửi Thư Mời Khách</div>
                            <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>Tạo đơn hàng ngay</div>
                          </button>
                        </div>
                      </div>

                      <div style={{ marginTop: 14, paddingTop: 12, borderTop: '1px solid var(--color-border)', display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--text-dim)' }}>
                        <span>Swagger Docs: <a href="/docs" target="_blank">http://127.0.0.1:8080/docs</a></span>
                        <span>Cổng dịch vụ: :8081 / :8080</span>
                      </div>
                    </div>
                  </div>

                  {/* Recent Orders in Overview */}
                  <div style={{ background: 'var(--bg-card)', borderRadius: 'var(--radius-lg)', padding: 18, boxShadow: 'var(--shadow-card)' }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
                      <h3 style={{ fontSize: 14, fontWeight: 700, color: '#fff', margin: 0 }}>Đơn Hàng Lời Mời Gần Đây</h3>
                      <button onClick={() => setView('orders')} style={{ background: 'none', border: 'none', color: '#818cf8', fontSize: 12, cursor: 'pointer' }}>Xem toàn bộ danh sách →</button>
                    </div>

                    <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 12 }}>
                      <thead>
                        <tr style={{ color: 'var(--text-dim)', borderBottom: '1px solid var(--color-border)', fontSize: 11 }}>
                          <th style={{ padding: '8px 10px' }}>MÃ ĐƠN</th>
                          <th style={{ padding: '8px 10px' }}>EMAIL KHÁCH</th>
                          <th style={{ padding: '8px 10px' }}>TEAM CANVA</th>
                          <th style={{ padding: '8px 10px' }}>TRẠNG THÁI</th>
                          <th style={{ padding: '8px 10px', textAlign: 'right' }}>THAO TÁC</th>
                        </tr>
                      </thead>
                      <tbody>
                        {invites.slice(0, 5).map(inv => {
                          const isJoined = inv.status === 'joined';
                          return (
                            <tr key={inv.id} style={{ borderBottom: '1px solid rgba(255,255,255,0.04)' }}>
                              <td style={{ padding: '10px 10px', fontWeight: 600, fontFamily: 'JetBrains Mono', color: '#fff' }}>{inv.order_code}</td>
                              <td style={{ padding: '10px 10px', color: 'var(--text-main)', fontFamily: 'JetBrains Mono' }}>{inv.email_masked}</td>
                              <td style={{ padding: '10px 10px', color: 'var(--text-muted)' }}>Team #{inv.team_id || 'Auto'}</td>
                              <td style={{ padding: '10px 10px' }}>
                                <span style={{
                                  fontSize: 10,
                                  fontWeight: 700,
                                  padding: '2px 6px',
                                  borderRadius: 8,
                                  background: isJoined ? 'var(--color-success-light)' : 'var(--color-primary-light)',
                                  color: isJoined ? 'var(--color-success)' : 'var(--color-primary)'
                                }}>
                                  {isJoined ? 'ĐÃ VÀO' : 'ĐÃ GỬI THƯ'}
                                </span>
                              </td>
                              <td style={{ padding: '10px 10px', textAlign: 'right' }}>
                                {!isJoined && (
                                  <button
                                    onClick={() => handleResolve(inv.order_code)}
                                    style={{
                                      background: 'var(--color-success-light)',
                                      color: 'var(--color-success)',
                                      border: '1px solid rgba(16, 185, 129, 0.3)',
                                      padding: '3px 8px',
                                      borderRadius: 'var(--radius-sm)',
                                      fontSize: 11,
                                      cursor: 'pointer'
                                    }}
                                  >
                                    ✓ Đã vào
                                  </button>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {/* VIEW 2: OPERATIONS (NẠP & GỬI LỜI MỜI) */}
              {view === 'operations' && (
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(460px, 1fr))', gap: 20 }}>
                  {/* NẠP COOKIE */}
                  <div style={{ background: 'var(--bg-card)', borderRadius: 'var(--radius-lg)', padding: 22, boxShadow: 'var(--shadow-card)' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 8 }}>
                      <span style={{ width: 28, height: 28, borderRadius: 6, background: 'var(--color-primary-light)', color: 'var(--color-primary)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontWeight: 800 }}>1</span>
                      <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0 }}>Nạp Cookie Canva Mới</h3>
                    </div>
                    <p style={{ fontSize: 12, color: 'var(--text-muted)', marginBottom: 16 }}>
                      Dán nguyên chuỗi Cookie F12 từ tài khoản Canva Owner/Admin. Hệ thống tự nhận diện Brand ID, tổng số ghế và thành viên.
                    </p>

                    <form onSubmit={handleImportCookie} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                      <div>
                        <label style={{ display: 'block', fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                          Mã Brand ID (Tùy chọn — để trống hệ thống tự tách):
                        </label>
                        <input
                          type="text"
                          value={brandIdInput}
                          onChange={(e) => setBrandIdInput(e.target.value)}
                          placeholder="VD: BAHYANr--xI hoặc để trống"
                          style={{
                            width: '100%',
                            background: 'var(--bg-card-subtle)',
                            border: '1px solid var(--color-border)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '8px 12px',
                            color: '#fff',
                            fontSize: 12,
                            fontFamily: 'JetBrains Mono',
                            outline: 'none'
                          }}
                        />
                      </div>

                      <div>
                        <label style={{ display: 'block', fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                          Raw Cookie (Chuỗi F12 Network canva.com):
                        </label>
                        <textarea
                          rows="6"
                          value={cookieInput}
                          onChange={(e) => setCookieInput(e.target.value)}
                          placeholder="CAZ=...; __cuid=...; CB=...;"
                          style={{
                            width: '100%',
                            background: 'var(--bg-card-subtle)',
                            border: '1px solid var(--color-border)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '10px 12px',
                            color: '#fff',
                            fontSize: 12,
                            fontFamily: 'JetBrains Mono',
                            outline: 'none',
                            resize: 'vertical'
                          }}
                        />
                      </div>

                      <button
                        type="submit"
                        disabled={cookieLoading}
                        style={{
                          background: 'var(--color-primary)',
                          color: '#fff',
                          border: 'none',
                          borderRadius: 'var(--radius-sm)',
                          padding: '10px',
                          fontSize: 13,
                          fontWeight: 700,
                          cursor: cookieLoading ? 'not-allowed' : 'pointer',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'center',
                          gap: 8
                        }}
                      >
                        <Icon name="download" size={16} />
                        <span>{cookieLoading ? 'Đang phân tích & Quét Team...' : 'Nạp Cookie & Nhận Diện Team'}</span>
                      </button>
                    </form>

                    {cookieResult && (
                      <div style={{
                        marginTop: 12,
                        padding: '10px 12px',
                        borderRadius: 'var(--radius-sm)',
                        fontSize: 12,
                        fontWeight: 600,
                        background: cookieResult.success ? 'var(--color-success-light)' : 'var(--color-danger-light)',
                        color: cookieResult.success ? 'var(--color-success)' : 'var(--color-danger)'
                      }}>
                        {cookieResult.text}
                      </div>
                    )}
                  </div>

                  {/* GỬI LỜI MỜI */}
                  <div style={{ background: 'var(--bg-card)', borderRadius: 'var(--radius-lg)', padding: 22, boxShadow: 'var(--shadow-card)' }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 8 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                        <span style={{ width: 28, height: 28, borderRadius: 6, background: 'var(--color-success-light)', color: 'var(--color-success)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontWeight: 800 }}>2</span>
                        <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0 }}>Gửi Lời Mời Khách Hàng (Tạo Đơn)</h3>
                      </div>
                      <button
                        type="button"
                        onClick={() => setOrderCode(generateOrderCode())}
                        style={{ background: 'none', border: 'none', color: 'var(--text-muted)', fontSize: 11, cursor: 'pointer' }}
                      >
                        Đổi mã mới
                      </button>
                    </div>
                    <p style={{ fontSize: 12, color: 'var(--text-muted)', marginBottom: 16 }}>
                      Tiếp nhận đơn khách, tự động giữ chỗ trên Team còn trống và kích hoạt gửi thư mời Canva ngay lập tức.
                    </p>

                    <form onSubmit={handleSendInvite} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                      <div>
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                          <label style={{ fontSize: 11, fontWeight: 600, color: 'var(--text-muted)' }}>
                            Mã Đơn Hàng (Order Code):
                          </label>
                          <button
                            type="button"
                            onClick={() => {
                              const newCode = generateOrderCode();
                              setOrderCode(newCode);
                              addToast('Đã sinh mã đơn mới: ' + newCode, 'info');
                            }}
                            style={{ background: 'none', border: 'none', color: '#818cf8', fontSize: 11, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4 }}
                          >
                            <Icon name="refresh" size={12} /> Đổi mã mới
                          </button>
                        </div>
                        <input
                          type="text"
                          value={orderCode}
                          onChange={(e) => setOrderCode(e.target.value)}
                          style={{
                            width: '100%',
                            background: 'var(--bg-card-subtle)',
                            border: '1px solid var(--color-border)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '8px 12px',
                            color: '#fff',
                            fontSize: 12,
                            fontFamily: 'JetBrains Mono',
                            outline: 'none'
                          }}
                        />
                      </div>

                      <div>
                        <label style={{ display: 'block', fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                          Email tài khoản Canva của khách hàng:
                        </label>
                        <input
                          type="email"
                          required
                          value={customerEmail}
                          onChange={(e) => setCustomerEmail(e.target.value)}
                          placeholder="khachhang@gmail.com"
                          style={{
                            width: '100%',
                            background: 'var(--bg-card-subtle)',
                            border: '1px solid var(--color-border)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '9px 12px',
                            color: '#fff',
                            fontSize: 13,
                            outline: 'none'
                          }}
                        />
                      </div>

                      <button
                        type="submit"
                        disabled={inviteLoading}
                        style={{
                          background: 'var(--color-success)',
                          color: '#fff',
                          border: 'none',
                          borderRadius: 'var(--radius-sm)',
                          padding: '10px',
                          fontSize: 13,
                          fontWeight: 700,
                          cursor: inviteLoading ? 'not-allowed' : 'pointer',
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'center',
                          gap: 8,
                          marginTop: 6
                        }}
                      >
                        <Icon name="send" size={16} />
                        <span>{inviteLoading ? 'Đang gửi thư mời Canva...' : 'Gửi Lời Mời Canva Ngay'}</span>
                      </button>
                    </form>

                    {inviteResult && (
                      <div style={{
                        marginTop: 12,
                        padding: '10px 12px',
                        borderRadius: 'var(--radius-sm)',
                        fontSize: 12,
                        fontWeight: 600,
                        background: inviteResult.success ? 'var(--color-success-light)' : 'var(--color-danger-light)',
                        color: inviteResult.success ? 'var(--color-success)' : 'var(--color-danger)'
                      }}>
                        {inviteResult.text}
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* VIEW 3: ORDERS (DANH SÁCH ĐƠN HÀNG) */}
              {view === 'orders' && (
                <div style={{ background: 'var(--bg-card)', borderRadius: 'var(--radius-lg)', padding: 20, boxShadow: 'var(--shadow-card)' }}>
                  <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: 12, marginBottom: 16 }}>
                    <div>
                      <h2 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0 }}>Quản Lý Đơn Hàng & Lời Mời</h2>
                      <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>Tổng số: {filteredOrders.length} đơn hàng</div>
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                      <div style={{ position: 'relative', width: 260 }}>
                        <span style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--text-dim)' }}>
                          <Icon name="search" size={14} />
                        </span>
                        <input
                          type="text"
                          value={orderSearch}
                          onChange={(e) => setOrderSearch(e.target.value)}
                          placeholder="Tìm mã đơn hoặc email..."
                          style={{
                            width: '100%',
                            background: 'var(--bg-card-subtle)',
                            border: '1px solid var(--color-border)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '7px 10px 7px 30px',
                            color: '#fff',
                            fontSize: 12,
                            outline: 'none'
                          }}
                        />
                      </div>

                      <select
                        value={orderStatusFilter}
                        onChange={(e) => setOrderStatusFilter(e.target.value)}
                        style={{
                          background: 'var(--bg-card-subtle)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-sm)',
                          padding: '7px 10px',
                          color: '#fff',
                          fontSize: 12,
                          outline: 'none'
                        }}
                      >
                        <option value="ALL">Tất cả trạng thái</option>
                        <option value="invited">Đã gửi thư (invited)</option>
                        <option value="joined">Đã tham gia (joined)</option>
                        <option value="failed">Lỗi (failed)</option>
                      </select>
                    </div>
                  </div>

                  <div style={{ overflowX: 'auto', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-sm)' }}>
                    <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 12 }}>
                      <thead>
                        <tr style={{ background: 'var(--bg-card-subtle)', borderBottom: '1px solid var(--color-border)', color: 'var(--text-dim)', fontSize: 11 }}>
                          <th style={{ padding: '10px 12px' }}>MÃ ĐƠN HÀNG</th>
                          <th style={{ padding: '10px 12px' }}>EMAIL KHÁCH</th>
                          <th style={{ padding: '10px 12px' }}>TEAM / POOL</th>
                          <th style={{ padding: '10px 12px' }}>TRẠNG THÁI</th>
                          <th style={{ padding: '10px 12px' }}>LẦN THỬ</th>
                          <th style={{ padding: '10px 12px', textAlign: 'right' }}>THAO TÁC</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredOrders.length === 0 ? (
                          <tr><td colSpan="6" style={{ padding: 30, textAlign: 'center', color: 'var(--text-dim)' }}>Không tìm thấy đơn hàng nào.</td></tr>
                        ) : (
                          filteredOrders.map(inv => {
                            const isJoined = inv.status === 'joined';
                            return (
                              <tr key={inv.id} style={{ borderBottom: '1px solid rgba(255,255,255,0.04)' }}>
                                <td style={{ padding: '10px 12px', fontWeight: 600, fontFamily: 'JetBrains Mono', color: '#fff' }}>{inv.order_code}</td>
                                <td style={{ padding: '10px 12px', color: 'var(--text-main)', fontFamily: 'JetBrains Mono' }}>{inv.email_masked}</td>
                                <td style={{ padding: '10px 12px', color: 'var(--text-muted)' }}>Team #{inv.team_id || 'Auto'} ({inv.pool})</td>
                                <td style={{ padding: '10px 12px' }}>
                                  <span style={{
                                    fontSize: 10,
                                    fontWeight: 700,
                                    padding: '2px 8px',
                                    borderRadius: 10,
                                    background: isJoined ? 'var(--color-success-light)' : inv.status === 'invited' ? 'var(--color-primary-light)' : 'var(--color-danger-light)',
                                    color: isJoined ? 'var(--color-success)' : inv.status === 'invited' ? 'var(--color-primary)' : 'var(--color-danger)'
                                  }}>
                                    {isJoined ? 'ĐÃ VÀO' : inv.status === 'invited' ? 'ĐÃ GỬI THƯ' : inv.status.toUpperCase()}
                                  </span>
                                </td>
                                <td style={{ padding: '10px 12px', color: 'var(--text-dim)' }}>{inv.attempt}/3</td>
                                <td style={{ padding: '10px 12px', textAlign: 'right' }}>
                                  {!isJoined && (
                                    <button
                                      onClick={() => handleResolve(inv.order_code)}
                                      style={{
                                        background: 'var(--color-success-light)',
                                        color: 'var(--color-success)',
                                        border: '1px solid rgba(16, 185, 129, 0.3)',
                                        padding: '4px 8px',
                                        borderRadius: 'var(--radius-sm)',
                                        fontSize: 11,
                                        fontWeight: 600,
                                        cursor: 'pointer',
                                        marginRight: 6
                                      }}
                                    >
                                      ✓ Đã vào
                                    </button>
                                  )}
                                  <button
                                    onClick={() => handleReinvite(inv.order_code)}
                                    style={{
                                      background: 'var(--bg-card)',
                                      color: 'var(--text-muted)',
                                      border: '1px solid var(--color-border)',
                                      padding: '4px 8px',
                                      borderRadius: 'var(--radius-sm)',
                                      fontSize: 11,
                                      cursor: 'pointer'
                                    }}
                                  >
                                    Gửi lại
                                  </button>
                                </td>
                              </tr>
                            );
                          })
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {/* VIEW 4: TEAMS (QUẢN LÝ TEAM) */}
              {view === 'teams' && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <div>
                      <h2 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0 }}>Quản Lý Các Team Canva</h2>
                      <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>Theo dõi tỷ lệ lấp đầy, sức chứa và danh sách thành viên</div>
                    </div>
                    <button
                      onClick={() => setView('operations')}
                      style={{
                        background: 'var(--color-primary)',
                        color: '#fff',
                        border: 'none',
                        padding: '7px 14px',
                        borderRadius: 'var(--radius-sm)',
                        fontSize: 12,
                        fontWeight: 600,
                        cursor: 'pointer'
                      }}
                    >
                      + Nạp Team Mới
                    </button>
                  </div>

                  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(340px, 1fr))', gap: 14 }}>
                    {filteredTeams.map(t => {
                      const used = (t.capacity_detected || 0) - (t.free_seats || 0);
                      const pct = t.capacity_detected > 0 ? Math.round((used / t.capacity_detected) * 100) : 0;
                      return (
                        <div
                          key={t.id}
                          onClick={() => openRoster(t)}
                          style={{
                            background: 'var(--bg-card)',
                            borderRadius: 'var(--radius-lg)',
                            padding: 18,
                            boxShadow: 'var(--shadow-card)',
                            display: 'flex',
                            flexDirection: 'column',
                            justifyContent: 'space-between',
                            gap: 12,
                            cursor: 'pointer',
                            border: '1px solid var(--color-border)',
                            transition: 'all 0.15s ease'
                          }}
                          onMouseEnter={(e) => { e.currentTarget.style.borderColor = 'rgba(99,102,241,0.6)'; e.currentTarget.style.transform = 'translateY(-2px)'; }}
                          onMouseLeave={(e) => { e.currentTarget.style.borderColor = 'var(--color-border)'; e.currentTarget.style.transform = 'none'; }}
                        >
                          <div>
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
                              <div>
                                <h3 style={{ fontSize: 15, fontWeight: 700, color: '#fff', margin: 0, display: 'flex', alignItems: 'center', gap: 6 }}>
                                  <Icon name="teams" size={16} color="#818cf8" />
                                  {t.team_name}
                                </h3>
                                <div style={{ fontSize: 11, color: 'var(--text-dim)', fontFamily: 'JetBrains Mono', marginTop: 2 }}>Brand ID: {t.external_team_id || 'N/A'}</div>
                              </div>
                              <span style={{
                                fontSize: 10,
                                fontWeight: 700,
                                padding: '2px 8px',
                                borderRadius: 8,
                                background: t.ops_paused ? 'var(--color-danger-light)' : 'var(--color-success-light)',
                                color: t.ops_paused ? 'var(--color-danger)' : 'var(--color-success)'
                              }}>
                                {t.ops_paused ? 'TẠM DỪNG' : 'HOẠT ĐỘNG'}
                              </span>
                            </div>

                            <div style={{ marginTop: 12 }}>
                              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>
                                <span>Lấp đầy {pct}%</span>
                                <span><strong>{used}</strong> / {t.capacity_detected} ghế</span>
                              </div>
                              <div style={{ width: '100%', height: 6, background: 'rgba(255,255,255,0.08)', borderRadius: 3, overflow: 'hidden' }}>
                                <div style={{ width: `${pct}%`, height: '100%', background: pct > 85 ? 'var(--color-danger)' : 'var(--color-success)' }}></div>
                              </div>
                            </div>

                            <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, marginTop: 10 }}>
                              <span style={{ color: 'var(--text-dim)' }}>Pool: {t.pool}</span>
                              <span style={{ color: 'var(--color-success)', fontWeight: 700 }}>Trống {t.free_seats} ghế</span>
                            </div>
                          </div>

                          <div style={{ display: 'flex', gap: 6, paddingTop: 10, borderTop: '1px solid var(--color-border)' }} onClick={(e) => e.stopPropagation()}>
                            <button
                              onClick={() => openRoster(t)}
                              style={{
                                flex: 1,
                                background: 'linear-gradient(135deg, rgba(99,102,241,0.2) 0%, rgba(99,102,241,0.1) 100%)',
                                color: '#818cf8',
                                border: '1px solid rgba(99, 102, 241, 0.4)',
                                padding: '7px 10px',
                                borderRadius: 'var(--radius-sm)',
                                fontSize: 11,
                                fontWeight: 700,
                                cursor: 'pointer',
                                display: 'flex',
                                alignItems: 'center',
                                justifyContent: 'center',
                                gap: 6
                              }}
                            >
                              <Icon name="user" size={13} /> Quản Lý & Mời Khách
                            </button>
                            <button
                              onClick={async () => {
                                addToast('Đang quét lại thành viên từ Canva...', 'info');
                                const r = await fetch(`/admin/teams/${t.id}/scan`, { method: 'POST' }).then(res => res.json());
                                if (r.status === 'ok') {
                                  addToast(`Quét xong! Trống ${r.free_seats} ghế`, 'success');
                                  loadData(true);
                                }
                              }}
                              style={{
                                background: 'var(--bg-card-subtle)',
                                border: '1px solid var(--color-border)',
                                color: 'var(--text-muted)',
                                padding: '6px 10px',
                                borderRadius: 'var(--radius-sm)',
                                fontSize: 11,
                                cursor: 'pointer'
                              }}
                            >
                              Quét
                            </button>
                            <button
                              onClick={async () => {
                                const next = !t.ops_paused;
                                await fetch(`/admin/teams/${t.id}/ops-pause`, {
                                  method: 'POST',
                                  headers: { 'Content-Type': 'application/json' },
                                  body: JSON.stringify({ ops_paused: next, reason: 'Chỉnh từ admin' })
                                });
                                addToast(next ? 'Đã tạm dừng nhận đơn cho Team này' : 'Đã mở lại Team', 'info');
                                loadData(true);
                              }}
                              style={{
                                background: t.ops_paused ? 'var(--color-success-light)' : 'var(--color-danger-light)',
                                color: t.ops_paused ? 'var(--color-success)' : 'var(--color-danger)',
                                border: 'none',
                                padding: '6px 10px',
                                borderRadius: 'var(--radius-sm)',
                                fontSize: 11,
                                cursor: 'pointer'
                              }}
                            >
                              {t.ops_paused ? 'Mở lại' : 'Dừng'}
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}

              {/* VIEW 5: TELEGRAM (BOT CẤU HÌNH) */}
              {view === 'telegram' && (
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(420px, 1fr))', gap: 20 }}>
                  <div style={{ background: 'var(--bg-card)', borderRadius: 'var(--radius-lg)', padding: 22, boxShadow: 'var(--shadow-card)', display: 'flex', flexDirection: 'column', gap: 14 }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <h3 style={{ fontSize: 15, fontWeight: 700, color: '#fff', margin: 0 }}>Cấu Hình Bot Telegram</h3>
                      <span style={{
                        fontSize: 10,
                        fontWeight: 700,
                        padding: '2px 8px',
                        borderRadius: 8,
                        background: teleStatus.running ? 'var(--color-success-light)' : 'var(--color-danger-light)',
                        color: teleStatus.running ? 'var(--color-success)' : 'var(--color-danger)'
                      }}>
                        {teleStatus.running ? 'BOT ĐANG CHẠY' : 'BOT ĐÃ DỪNG'}
                      </span>
                    </div>

                    <div>
                      <label style={{ display: 'block', fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                        Bot Token (@BotFather):
                      </label>
                      <div style={{ position: 'relative' }}>
                        <input
                          type={showToken ? 'text' : 'password'}
                          value={teleConfig.bot_token}
                          onChange={(e) => setTeleConfig(prev => ({ ...prev, bot_token: e.target.value }))}
                          placeholder="123456789:ABCdefGHIjkl..."
                          style={{
                            width: '100%',
                            background: 'var(--bg-card-subtle)',
                            border: '1px solid var(--color-border)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '8px 36px 8px 12px',
                            color: '#fff',
                            fontSize: 12,
                            fontFamily: 'JetBrains Mono',
                            outline: 'none'
                          }}
                        />
                        <button
                          type="button"
                          onClick={() => setShowToken(!showToken)}
                          style={{ position: 'absolute', right: 8, top: '50%', transform: 'translateY(-50%)', background: 'none', border: 'none', color: 'var(--text-dim)', cursor: 'pointer' }}
                        >
                          <Icon name={showToken ? 'eyeOff' : 'eye'} size={14} />
                        </button>
                      </div>
                    </div>

                    <div>
                      <label style={{ display: 'block', fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                        Admin Telegram Chat IDs (phân cách dấu phẩy):
                      </label>
                      <input
                        type="text"
                        value={teleConfig.admin_ids}
                        onChange={(e) => setTeleConfig(prev => ({ ...prev, admin_ids: e.target.value }))}
                        placeholder="VD: 123456789, 987654321"
                        style={{
                          width: '100%',
                          background: 'var(--bg-card-subtle)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-sm)',
                          padding: '8px 12px',
                          color: '#fff',
                          fontSize: 12,
                          fontFamily: 'JetBrains Mono',
                          outline: 'none'
                        }}
                      />
                    </div>

                    <div style={{ display: 'flex', gap: 8, marginTop: 4 }}>
                      <button
                        type="button"
                        onClick={async () => {
                          if (!teleConfig.bot_token.trim()) return addToast('Vui lòng nhập Token!', 'error');
                          const res = await fetch('/admin/telegram/test', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ token: teleConfig.bot_token.trim() })
                          }).then(r => r.json());
                          if (res.success) addToast(`Kết nối OK: @${res.bot.username}`, 'success');
                          else addToast('Lỗi: ' + res.error, 'error');
                        }}
                        style={{
                          flex: 1,
                          background: 'var(--bg-card-subtle)',
                          border: '1px solid var(--color-border)',
                          color: '#fff',
                          padding: '8px',
                          borderRadius: 'var(--radius-sm)',
                          fontSize: 11,
                          fontWeight: 600,
                          cursor: 'pointer'
                        }}
                      >
                        Kiểm Tra Token
                      </button>

                      <button
                        type="button"
                        onClick={async () => {
                          await fetch('/admin/telegram/config', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({
                              bot_token: teleConfig.bot_token.trim(),
                              admin_ids: teleConfig.admin_ids.trim(),
                              auto_start: teleConfig.auto_start ? 1 : 0
                            })
                          });
                          addToast('Đã lưu cấu hình Bot!', 'success');
                          loadTelegram();
                        }}
                        style={{
                          flex: 1,
                          background: 'var(--color-primary)',
                          border: 'none',
                          color: '#fff',
                          padding: '8px',
                          borderRadius: 'var(--radius-sm)',
                          fontSize: 11,
                          fontWeight: 600,
                          cursor: 'pointer'
                        }}
                      >
                        Lưu Cấu Hình
                      </button>
                    </div>

                    <div style={{ paddingTop: 10, borderTop: '1px solid var(--color-border)', display: 'flex', gap: 8 }}>
                      {teleStatus.running ? (
                        <button
                          onClick={async () => {
                            await fetch('/admin/telegram/stop', { method: 'POST' });
                            addToast('Đã dừng Bot', 'info');
                            loadTelegram();
                          }}
                          style={{
                            width: '100%',
                            background: 'var(--color-danger-light)',
                            color: 'var(--color-danger)',
                            border: '1px solid var(--color-danger)',
                            padding: '8px',
                            borderRadius: 'var(--radius-sm)',
                            fontSize: 12,
                            fontWeight: 600,
                            cursor: 'pointer'
                          }}
                        >
                          Dừng Bot Telegram
                        </button>
                      ) : (
                        <button
                          onClick={async () => {
                            const res = await fetch('/admin/telegram/start', { method: 'POST' }).then(r => r.json());
                            if (res.status === 'ok') {
                              addToast(`Khởi động Bot thành công: @${res.bot.username}`, 'success');
                              loadTelegram();
                            } else {
                              addToast('Lỗi: ' + res.error, 'error');
                            }
                          }}
                          style={{
                            width: '100%',
                            background: 'var(--color-success)',
                            color: '#fff',
                            border: 'none',
                            padding: '8px',
                            borderRadius: 'var(--radius-sm)',
                            fontSize: 12,
                            fontWeight: 600,
                            cursor: 'pointer'
                          }}
                        >
                          Khởi Động Bot Telegram
                        </button>
                      )}
                    </div>
                  </div>

                  {/* NHẬT KÝ CONSOLE */}
                  <div style={{ background: '#050811', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-lg)', padding: 18, display: 'flex', flexDirection: 'column', height: 320 }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10, paddingBottom: 6, borderBottom: '1px solid rgba(255,255,255,0.06)' }}>
                      <span style={{ fontSize: 11, fontWeight: 700, color: 'var(--text-dim)' }}>LIVE BOT CONSOLE</span>
                      <button onClick={loadTelegram} style={{ background: 'none', border: 'none', color: 'var(--text-muted)', fontSize: 11, cursor: 'pointer' }}>Làm mới</button>
                    </div>

                    <div style={{ flex: 1, overflowY: 'auto', fontFamily: 'JetBrains Mono', fontSize: 11, lineHeight: 1.6 }}>
                      {teleLogs.length === 0 ? (
                        <div style={{ color: 'var(--text-dim)', fontStyle: 'italic' }}>Chưa có bản ghi nào...</div>
                      ) : (
                        teleLogs.map((l, i) => (
                          <div key={i} style={{ display: 'flex', gap: 8 }}>
                            <span style={{ color: 'var(--text-dim)' }}>[{l.time}]</span>
                            <span style={{ color: l.type === 'error' ? 'var(--color-danger)' : l.type === 'success' ? 'var(--color-success)' : 'var(--text-muted)' }}>{l.text}</span>
                          </div>
                        ))
                      )}
                    </div>
                  </div>
                </div>
              )}

              {/* VIEW 6: API (TÍCH HỢP CHO BACKEND KHÁC) */}
              {view === 'api' && (
                <ApiExportPortal configSummary={configSummary} addToast={addToast} />
              )}
</main>
          </div>

          {/* ROSTER MODAL & TEAM WORKSPACE */}
          {rosterModal.open && (
            <div
              style={{
                position: 'fixed',
                inset: 0,
                background: 'rgba(0,0,0,0.8)',
                backdropFilter: 'blur(8px)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                zIndex: 1000,
                padding: 16
              }}
              onClick={() => setRosterModal(prev => ({ ...prev, open: false }))}
            >
              <div
                style={{
                  width: '100%',
                  maxWidth: 920,
                  background: 'var(--bg-card)',
                  border: '1px solid var(--color-border-bright)',
                  borderRadius: 'var(--radius-lg)',
                  boxShadow: 'var(--shadow-elevated)',
                  display: 'flex',
                  flexDirection: 'column',
                  maxHeight: '90vh',
                  overflow: 'hidden'
                }}
                onClick={(e) => e.stopPropagation()}
              >
                {/* Header */}
                <div style={{ padding: '16px 20px', borderBottom: '1px solid var(--color-border)', display: 'flex', justifyContent: 'space-between', alignItems: 'center', background: 'var(--bg-card-subtle)' }}>
                  <div>
                    <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                      <Icon name="teams" size={18} color="#818cf8" />
                      Không Gian Quản Lý — {rosterModal.team ? rosterModal.team.team_name : 'Canva Team'}
                    </h3>
                    <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 4, display: 'flex', alignItems: 'center', gap: 12 }}>
                      <span>Thành viên: <strong style={{ color: '#fff' }}>{rosterModal.members.length}</strong> / {rosterModal.team ? (rosterModal.team.capacity_detected || 50) : 50}</span>
                      <span>•</span>
                      <span>Chờ duyệt: <strong style={{ color: '#a855f7' }}>{rosterModal.pending ? rosterModal.pending.length : 0}</strong></span>
                      <span>•</span>
                      <span>Ghế trống: <strong style={{ color: 'var(--color-success)' }}>{rosterModal.team ? rosterModal.team.free_seats : 0}</strong></span>
                    </div>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                    <button
                      onClick={async () => {
                        if (!rosterModal.team) return;
                        addToast('Đang đồng bộ live từ Canva...', 'info');
                        setRosterModal(prev => ({ ...prev, loading: true }));
                        try {
                          await fetch('/admin/teams/' + rosterModal.team.id + '/scan', { method: 'POST' });
                          const res = await fetch('/admin/teams/' + rosterModal.team.id + '/roster?scan=true').then(r => r.json());
                          setRosterModal(prev => ({ ...prev, members: res.members || [], pending: res.pending || [], loading: false }));
                          addToast('Đã đồng bộ mới nhất từ Canva!', 'success');
                          loadData(true);
                        } catch (e) {
                          addToast('Lỗi quét: ' + e.message, 'error');
                          setRosterModal(prev => ({ ...prev, loading: false }));
                        }
                      }}
                      style={{
                        background: 'var(--bg-card)',
                        border: '1px solid var(--color-border)',
                        color: 'var(--text-muted)',
                        padding: '6px 12px',
                        borderRadius: 'var(--radius-sm)',
                        fontSize: 12,
                        cursor: 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: 6
                      }}
                    >
                      <Icon name="refresh" size={13} /> Quét Canva
                    </button>
                    <button onClick={() => setRosterModal(prev => ({ ...prev, open: false }))} style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 4 }}>
                      <Icon name="x" size={20} />
                    </button>
                  </div>
                </div>

                {/* DIRECT TEAM INVITE ACTION BAR */}
                <div style={{ padding: '14px 20px', background: 'linear-gradient(180deg, rgba(99,102,241,0.08) 0%, rgba(99,102,241,0.02) 100%)', borderBottom: '1px solid var(--color-border)' }}>
                  <form onSubmit={handleDirectTeamInvite} style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'flex-end' }}>
                    <div style={{ flex: '2 1 240px' }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                        <label style={{ fontSize: 11, fontWeight: 700, color: '#818cf8', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                          MỜI TRỰC TIẾP VÀO TEAM NÀY
                        </label>
                        <span style={{ fontSize: 11, color: 'var(--text-dim)' }}>
                          Khóa cố định: <strong>{rosterModal.team ? rosterModal.team.team_name : ''}</strong>
                        </span>
                      </div>
                      <div style={{ position: 'relative' }}>
                        <input
                          type="email"
                          required
                          placeholder="Nhập email Canva của khách..."
                          value={modalInviteEmail}
                          onChange={(e) => setModalInviteEmail(e.target.value)}
                          style={{
                            width: '100%',
                            background: 'var(--bg-card-subtle)',
                            border: '1px solid rgba(99,102,241,0.3)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '8px 10px 8px 32px',
                            fontSize: 12,
                            color: '#fff',
                            outline: 'none'
                          }}
                        />
                        <div style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--text-dim)' }}>
                          <Icon name="user" size={13} />
                        </div>
                      </div>
                    </div>

                    <div style={{ flex: '1 1 180px' }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                        <label style={{ fontSize: 10, color: 'var(--text-muted)' }}>Mã đơn:</label>
                        <button
                          type="button"
                          onClick={() => setModalInviteCode(generateOrderCode())}
                          style={{ background: 'none', border: 'none', color: '#818cf8', fontSize: 10, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 2 }}
                        >
                          <Icon name="refresh" size={10} /> Đổi mã
                        </button>
                      </div>
                      <input
                        type="text"
                        value={modalInviteCode}
                        onChange={(e) => setModalInviteCode(e.target.value)}
                        style={{
                          width: '100%',
                          background: 'var(--bg-card-subtle)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-sm)',
                          padding: '8px 10px',
                          fontSize: 11,
                          fontFamily: 'JetBrains Mono',
                          color: '#fff',
                          outline: 'none'
                        }}
                      />
                    </div>

                    <button
                      type="submit"
                      disabled={modalInviteLoading}
                      style={{
                        background: 'linear-gradient(135deg, #6366f1 0%, #4f46e5 100%)',
                        color: '#fff',
                        border: 'none',
                        borderRadius: 'var(--radius-sm)',
                        padding: '8px 18px',
                        fontSize: 12,
                        fontWeight: 700,
                        cursor: modalInviteLoading ? 'not-allowed' : 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: 6,
                        boxShadow: '0 2px 8px rgba(99,102,241,0.3)',
                        height: 35
                      }}
                    >
                      {modalInviteLoading ? (
                        <>Đang gửi...</>
                      ) : (
                        <>
                          <Icon name="send" size={13} />
                          Gửi Lời Mời Ngay
                        </>
                      )}
                    </button>
                  </form>
                </div>

                {/* Sub Tabs: Members vs Pending */}
                <div style={{ display: 'flex', borderBottom: '1px solid var(--color-border)', background: 'var(--bg-card-subtle)', padding: '0 20px' }}>
                  <button
                    onClick={() => setRosterModal(prev => ({ ...prev, tab: 'members' }))}
                    style={{
                      background: 'none',
                      border: 'none',
                      borderBottom: rosterModal.tab === 'members' ? '2px solid #818cf8' : '2px solid transparent',
                      color: rosterModal.tab === 'members' ? '#fff' : 'var(--text-muted)',
                      padding: '10px 16px',
                      fontSize: 12,
                      fontWeight: 700,
                      cursor: 'pointer',
                      display: 'flex',
                      alignItems: 'center',
                      gap: 6
                    }}
                  >
                    <Icon name="teams" size={14} />
                    Thành Viên Chính Thức ({rosterModal.members.length})
                  </button>
                  <button
                    onClick={() => setRosterModal(prev => ({ ...prev, tab: 'pending' }))}
                    style={{
                      background: 'none',
                      border: 'none',
                      borderBottom: rosterModal.tab === 'pending' ? '2px solid #a855f7' : '2px solid transparent',
                      color: rosterModal.tab === 'pending' ? '#fff' : 'var(--text-muted)',
                      padding: '10px 16px',
                      fontSize: 12,
                      fontWeight: 700,
                      cursor: 'pointer',
                      display: 'flex',
                      alignItems: 'center',
                      gap: 6
                    }}
                  >
                    <Icon name="inbox" size={14} />
                    Lời Mời Đang Chờ ({rosterModal.pending ? rosterModal.pending.length : 0})
                    {rosterModal.pending && rosterModal.pending.length > 0 && (
                      <span style={{ fontSize: 10, background: '#a855f7', color: '#fff', padding: '1px 6px', borderRadius: 8, fontWeight: 800 }}>
                        {rosterModal.pending.length}
                      </span>
                    )}
                  </button>
                </div>

                {/* Search Bar (Only shown on members tab) */}
                {rosterModal.tab === 'members' && (
                  <div style={{ padding: '10px 20px', borderBottom: '1px solid var(--color-border)', display: 'flex', gap: 12, alignItems: 'center', background: 'rgba(0,0,0,0.15)' }}>
                    <div style={{ position: 'relative', flex: 1 }}>
                      <input
                        type="text"
                        placeholder="Tìm theo email, tên hiển thị, vai trò..."
                        value={rosterSearch}
                        onChange={(e) => setRosterSearch(e.target.value)}
                        style={{
                          width: '100%',
                          background: 'var(--bg-card-subtle)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-sm)',
                          padding: '7px 10px 7px 32px',
                          fontSize: 12,
                          color: '#fff',
                          outline: 'none'
                        }}
                      />
                      <div style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--text-dim)', pointerEvents: 'none' }}>
                        <Icon name="search" size={14} />
                      </div>
                    </div>
                    <div style={{ fontSize: 12, color: 'var(--text-dim)', whiteSpace: 'nowrap' }}>
                      Hiển thị {rosterModal.members.filter(m => {
                        if (!rosterSearch) return true;
                        const q = rosterSearch.toLowerCase();
                        return (
                          (m.email && m.email.toLowerCase().includes(q)) ||
                          (m.display_name && m.display_name.toLowerCase().includes(q)) ||
                          (m.role && m.role.toLowerCase().includes(q))
                        );
                      }).length} / {rosterModal.members.length} thành viên
                    </div>
                  </div>
                )}

                {/* Content Area */}
                <div style={{ flex: 1, overflowY: 'auto', padding: '10px 20px' }}>
                  {rosterModal.loading ? (
                    <div style={{ padding: 40, textAlign: 'center', color: 'var(--text-dim)' }}>
                      <div style={{ marginTop: 10 }}>Đang tải danh sách...</div>
                    </div>
                  ) : rosterModal.tab === 'pending' ? (
                    /* TAB 2: PENDING INVITATIONS */
                    (!rosterModal.pending || rosterModal.pending.length === 0) ? (
                      <div style={{ padding: 40, textAlign: 'center', color: 'var(--text-dim)' }}>
                        <Icon name="inbox" size={32} color="var(--text-dim)" />
                        <div style={{ marginTop: 10, fontSize: 13 }}>Hiện tại không có lời mời nào đang chờ chấp nhận.</div>
                      </div>
                    ) : (
                      <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 12 }}>
                        <thead>
                          <tr style={{ borderBottom: '1px solid var(--color-border)', color: 'var(--text-dim)', fontSize: 11 }}>
                            <th style={{ padding: '10px 8px' }}>EMAIL NHẬN LỜI MỜI</th>
                            <th style={{ padding: '10px 8px' }}>VAI TRÒ</th>
                            <th style={{ padding: '10px 8px' }}>TRẠNG THÁI</th>
                            <th style={{ padding: '10px 8px', textAlign: 'right' }}>THAO TÁC</th>
                          </tr>
                        </thead>
                        <tbody>
                          {rosterModal.pending.map((p, idx) => (
                            <tr key={idx} style={{ borderBottom: '1px solid rgba(255,255,255,0.04)' }}>
                              <td style={{ padding: '10px 8px', color: '#fff', fontFamily: 'JetBrains Mono', fontSize: 12 }}>
                                {p.email}
                              </td>
                              <td style={{ padding: '10px 8px' }}>
                                <span style={{ fontSize: 10, fontWeight: 700, padding: '2px 7px', borderRadius: 4, background: 'rgba(168,85,247,0.15)', color: '#c084fc' }}>
                                  {p.role === 'B' ? 'MEMBER' : (p.role === 'C' ? 'DESIGNER' : p.role || 'MEMBER')}
                                </span>
                              </td>
                              <td style={{ padding: '10px 8px' }}>
                                <span style={{ fontSize: 11, color: '#f59e0b' }}>
                                  ● Đang chờ khách bấm Accept
                                </span>
                              </td>
                              <td style={{ padding: '10px 8px', textAlign: 'right' }}>
                                <button
                                  onClick={() => handleRevokePending(p.email)}
                                  style={{
                                    background: 'var(--color-danger-light)',
                                    color: 'var(--color-danger)',
                                    border: '1px solid rgba(239, 68, 68, 0.3)',
                                    padding: '4px 8px',
                                    borderRadius: 'var(--radius-sm)',
                                    fontSize: 11,
                                    fontWeight: 600,
                                    cursor: 'pointer'
                                  }}
                                >
                                  Hủy lời mời
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )
                  ) : rosterModal.members.length === 0 ? (
                    /* TAB 1 EMPTY: NO MEMBERS */
                    <div style={{ padding: 40, textAlign: 'center', color: 'var(--text-dim)' }}>
                      <Icon name="teams" size={32} color="var(--text-dim)" />
                      <div style={{ marginTop: 10, fontSize: 13 }}>Team chưa có thành viên nào hoặc chưa đồng bộ dữ liệu.</div>
                    </div>
                  ) : (
                    /* TAB 1: MEMBERS TABLE */
                    <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 12 }}>
                      <thead>
                        <tr style={{ borderBottom: '1px solid var(--color-border)', color: 'var(--text-dim)', fontSize: 11 }}>
                          <th style={{ padding: '10px 8px' }}>TÊN THÀNH VIÊN</th>
                          <th style={{ padding: '10px 8px' }}>EMAIL LIÊN HỆ</th>
                          <th style={{ padding: '10px 8px' }}>VAI TRÒ</th>
                          <th style={{ padding: '10px 8px' }}>NGÀY THAM GIA</th>
                          <th style={{ padding: '10px 8px', textAlign: 'right' }}>THAO TÁC</th>
                        </tr>
                      </thead>
                      <tbody>
                        {rosterModal.members.filter(m => {
                          if (!rosterSearch) return true;
                          const q = rosterSearch.toLowerCase();
                          return (
                            (m.email && m.email.toLowerCase().includes(q)) ||
                            (m.display_name && m.display_name.toLowerCase().includes(q)) ||
                            (m.role && m.role.toLowerCase().includes(q))
                          );
                        }).map((m, idx) => {
                          const isOwner = m.role === 'OWNER' || m.role === 'ADMIN' || m.role === 'A';
                          return (
                            <tr key={idx} style={{ borderBottom: '1px solid rgba(255,255,255,0.04)' }}>
                              <td style={{ padding: '10px 8px', fontWeight: 600, color: '#fff' }}>
                                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                                  <div style={{ width: 24, height: 24, borderRadius: '50%', background: isOwner ? 'rgba(99,102,241,0.2)' : 'rgba(255,255,255,0.08)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 11, fontWeight: 700, color: isOwner ? '#818cf8' : 'var(--text-muted)' }}>
                                    {(m.display_name || m.email || 'U')[0].toUpperCase()}
                                  </div>
                                  <div>
                                    {m.display_name || 'Thành viên Canva'}
                                    {m.order_code && (
                                      <span style={{ marginLeft: 6, fontSize: 10, background: 'rgba(255,255,255,0.06)', padding: '1px 5px', borderRadius: 3, color: 'var(--text-dim)', fontFamily: 'JetBrains Mono' }}>
                                        {m.order_code}
                                      </span>
                                    )}
                                  </div>
                                </div>
                              </td>
                              <td style={{ padding: '10px 8px', color: 'var(--text-muted)', fontFamily: 'JetBrains Mono', fontSize: 11 }}>
                                <span style={{ cursor: 'pointer' }} onClick={() => { navigator.clipboard.writeText(m.email); addToast('Đã sao chép email!', 'info'); }}>
                                  {m.email}
                                </span>
                              </td>
                              <td style={{ padding: '10px 8px' }}>
                                <span style={{
                                  fontSize: 10,
                                  fontWeight: 700,
                                  padding: '2px 7px',
                                  borderRadius: 4,
                                  background: isOwner ? 'var(--color-primary-light)' : (m.role === 'DESIGNER' || m.role === 'C') ? 'rgba(56,189,248,0.15)' : 'rgba(255,255,255,0.06)',
                                  color: isOwner ? '#818cf8' : (m.role === 'DESIGNER' || m.role === 'C') ? '#38bdf8' : 'var(--text-dim)'
                                }}>
                                  {m.role || 'MEMBER'}
                                </span>
                              </td>
                              <td style={{ padding: '10px 8px', color: 'var(--text-dim)', fontSize: 11 }}>
                                {m.joined_at ? m.joined_at.slice(0, 16).replace('T', ' ') : '—'}
                              </td>
                              <td style={{ padding: '10px 8px', textAlign: 'right' }}>
                                {!isOwner && (
                                  <button
                                    onClick={() => handleRemoveMember(m.email)}
                                    style={{
                                      background: 'var(--color-danger-light)',
                                      color: 'var(--color-danger)',
                                      border: '1px solid rgba(239, 68, 68, 0.3)',
                                      padding: '4px 8px',
                                      borderRadius: 'var(--radius-sm)',
                                      fontSize: 11,
                                      fontWeight: 600,
                                      cursor: 'pointer'
                                    }}
                                  >
                                    Thu hồi ghế
                                  </button>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  )}
                </div>
              </div>
            </div>
          )}

        </div>
      );
    }

    
    // ==========================================
    // CỔNG XUẤT API CHO BACKEND KHÁC (API EXPORT & DEVELOPER PORTAL)
    // ==========================================
    function ApiExportPortal({ configSummary, addToast }) {
      const [subTab, setSubTab] = useState('endpoints');
      const [codeLang, setCodeLang] = useState('node');

      const NL = String.fromCharCode(10);
      const BS = String.fromCharCode(92);

      const secret = (configSummary && (configSummary.secret_key || configSummary.api_key)) || '6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72';
      const baseUrl = window.location.origin.replace(':8081', ':8080') + '/v1';
      const openApiUrl = window.location.origin.replace(':8081', ':8080') + '/openapi.json';
      const swaggerUrl = window.location.origin.replace(':8081', ':8080') + '/docs';

      // Tester State
      const defaultPayload = JSON.stringify({
        order_code: "DH_TEST_99",
        email: "khachhang@gmail.com",
        pool: "canva_default",
        attempt: 1
      }, null, 2);

      const [testMethod, setTestMethod] = useState('GET');
      const [testPath, setTestPath] = useState('/v1/stock?pool=canva_default');
      const [testBody, setTestBody] = useState(defaultPayload);
      const [testLoading, setTestLoading] = useState(false);
      const [testResult, setTestResult] = useState(null);

      const copyText = (txt, label = 'Đã sao chép!') => {
        navigator.clipboard.writeText(txt);
        addToast(label, 'success');
      };

      const handleRunTest = async () => {
        setTestLoading(true);
        setTestResult(null);
        const startTime = Date.now();
        try {
          let parsedBody = null;
          if (testMethod === 'POST' && testBody.trim()) {
            try {
              parsedBody = JSON.parse(testBody);
            } catch (err) {
              addToast('Lỗi cú pháp JSON Body!', 'error');
              setTestLoading(false);
              return;
            }
          }

          const res = await fetch('/admin/api/proxy', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              method: testMethod,
              path: testPath.trim(),
              headers: {
                'X-API-Key': secret,
                'Content-Type': 'application/json'
              },
              body: parsedBody
            })
          }).then(r => r.json());

          const duration = Date.now() - startTime;
          setTestResult({
            statusCode: res.status_code,
            duration,
            data: res.data
          });
        } catch (err) {
          setTestResult({
            statusCode: 500,
            duration: Date.now() - startTime,
            data: { error: err.message }
          });
        } finally {
          setTestLoading(false);
        }
      };

      const handleSelectEndpoint = (m, p, defaultB = '') => {
        setTestMethod(m);
        setTestPath(p);
        if (defaultB) setTestBody(defaultB);
        setTestResult(null);
      };

      // Code Snippets for Backends
      const snippetNode = [
        "// ========================================================",
        "// Node.js / TypeScript (NestJS, Express, Axios)",
        "// Cài đặt: npm install axios",
        "// ========================================================",
        "import axios from 'axios';",
        "",
        "const canvaClient = axios.create({",
        "  baseURL: '" + baseUrl + "',",
        "  headers: {",
        "    'X-API-Key': '" + secret + "',",
        "    'Content-Type': 'application/json',",
        "  },",
        "  timeout: 10000",
        "});",
        "",
        "// 1. Kiểm tra số lượng ghế trống còn lại",
        "export async function checkCanvaStock(pool = 'canva_default') {",
        "  const { data } = await canvaClient.get('/stock', { params: { pool } });",
        "  console.log('Ghế trống:', data.available);",
        "  return data.available; // Số ghế khả dụng để bán",
        "}",
        "",
        "// 2. Tiếp nhận đơn hàng & Bắn lời mời Canva cho khách",
        "export async function createCanvaInvite(orderCode, customerEmail) {",
        "  try {",
        "    const { data } = await canvaClient.post('/invites', {",
        "      order_code: orderCode,        // Mã đơn hàng (VD: DH_1001)",
        "      email: customerEmail.trim(),  // Email tài khoản Canva",
        "      pool: 'canva_default',",
        "      attempt: 1",
        "    });",
        "    console.log('Trạng thái đơn:', data.status); // 'queued'",
        "    return data;",
        "  } catch (error) {",
        "    if (error.response?.status === 409) {",
        "      console.warn('Xung đột đơn / Khách đã có trong team:', error.response.data.detail);",
        "    }",
        "    throw error;",
        "  }",
        "}",
        "",
        "// 3. Tra cứu tiến độ đơn hàng",
        "export async function getInviteStatus(orderCode) {",
        "  const { data } = await canvaClient.get('/invites/' + orderCode);",
        "  console.log('Tiến độ:', data.status); // 'queued' | 'invited' | 'joined' | 'failed'",
        "  return data;",
        "}"
      ].join(NL);

      const snippetPython = [
        "# ========================================================",
        "# Python 3 (Backend FastAPI, Django, Telegram Bot)",
        "# Cài đặt: pip install httpx",
        "# ========================================================",
        "import httpx",
        "",
        "class CanvaServiceAPI:",
        "    def __init__(self, base_url='" + baseUrl + "', api_key='" + secret + "'):",
        "        self.client = httpx.Client(",
        "            base_url=base_url,",
        "            headers={'X-API-Key': api_key, 'Content-Type': 'application/json'},",
        "            timeout=10.0",
        "        )",
        "",
        "    def get_stock(self, pool='canva_default') -> int:",
        "        # Kiểm tra số ghế trống khả dụng trước khi bán",
        "        res = self.client.get('/stock', params={'pool': pool})",
        "        res.raise_for_status()",
        "        return res.json()['available']",
        "",
        "    def create_invite(self, order_code: str, email: str, pool='canva_default') -> dict:",
        "        # Tạo đơn và gửi thư mời Canva cho khách (Idempotent)",
        "        payload = {",
        "            'order_code': order_code,",
        "            'email': email.strip().lower(),",
        "            'pool': pool,",
        "            'attempt': 1",
        "        }",
        "        res = self.client.post('/invites', json=payload)",
        "        res.raise_for_status()",
        "        return res.json()",
        "",
        "    def get_invite_detail(self, order_code: str) -> dict:",
        "        # Kiểm tra trạng thái đơn: queued, invited, joined",
        "        res = self.client.get('/invites/' + order_code)",
        "        res.raise_for_status()",
        "        return res.json()"
      ].join(NL);

      const snippetPhp = [
        "<?php",
        "// ========================================================",
        "// PHP / Laravel (Web bán hàng, WooCommerce, Laravel)",
        "// ========================================================",
        "use Illuminate\\Support\\Facades\\Http;",
        "",
        "class CanvaService {",
        "    protected $baseUrl = '" + baseUrl + "';",
        "    protected $apiKey = '" + secret + "';",
        "",
        "    public function getStock($pool = 'canva_default') {",
        "        $response = Http::withHeaders([",
        "            'X-API-Key' => $this->apiKey",
        "        ])->get($this->baseUrl . '/stock', ['pool' => $pool]);",
        "        return $response->json()['available'] ?? 0;",
        "    }",
        "",
        "    public function inviteCustomer($orderCode, $customerEmail) {",
        "        $response = Http::withHeaders([",
        "            'X-API-Key' => $this->apiKey,",
        "            'Content-Type' => 'application/json'",
        "        ])->post($this->baseUrl . '/invites', [",
        "            'order_code' => $orderCode,",
        "            'email' => strtolower(trim($customerEmail)),",
        "            'pool' => 'canva_default',",
        "            'attempt' => 1",
        "        ]);",
        "        return $response->json();",
        "    }",
        "}"
      ].join(NL);

      const snippetCurl = [
        "# ========================================================",
        "# cURL CLI (Thử nghiệm Terminal hoặc Shell Script)",
        "# ========================================================",
        "",
        "# 1. Kiểm tra số lượng ghế trống",
        "curl -X GET '" + baseUrl + "/stock?pool=canva_default' " + BS,
        "  -H 'X-API-Key: " + secret + "'",
        "",
        "# 2. Tiếp nhận đơn hàng & Gửi lời mời Canva cho khách",
        "curl -X POST '" + baseUrl + "/invites' " + BS,
        "  -H 'X-API-Key: " + secret + "' " + BS,
        "  -H 'Content-Type: application/json' " + BS,
        "  -d '" + JSON.stringify({order_code: "DH_20261030_1001", email: "khachhang@gmail.com", pool: "canva_default", attempt: 1}) + "'",
        "",
        "# 3. Tra cứu trạng thái đơn hàng",
        "curl -X GET '" + baseUrl + "/invites/DH_20261030_1001' " + BS,
        "  -H 'X-API-Key: " + secret + "'",
        "",
        "# 4. Lấy danh sách các Team Canva đang chạy",
        "curl -X GET '" + baseUrl + "/teams' " + BS,
        "  -H 'X-API-Key: " + secret + "'",
        "",
        "# 5. Hủy đơn hàng và giải phóng ghế",
        "curl -X POST '" + baseUrl + "/invites/DH_20261030_1001/cancel' " + BS,
        "  -H 'X-API-Key: " + secret + "' " + BS,
        "  -H 'Content-Type: application/json' " + BS,
        "  -d '" + JSON.stringify({reason: "Khách hủy đơn"}) + "'"
      ].join(NL);

      const codeSnippets = {
        node: snippetNode,
        python: snippetPython,
        php: snippetPhp,
        curl: snippetCurl
      };

      const endpointsList = [
        {
          method: 'GET',
          path: '/v1/stock?pool=canva_default',
          title: 'Kiểm Tra Số Lượng Ghế Trống (Check Stock)',
          desc: 'Website bán hàng gọi trước khi thanh toán để biết hệ thống còn ghế Canva để bán hay không.',
          response: JSON.stringify({ available: 13, inventory_revision: 16, as_of: "2026-10-30T07:31:02Z" }, null, 2)
        },
        {
          method: 'POST',
          path: '/v1/invites',
          title: 'Tiếp Nhận Đơn Hàng & Gửi Lời Mời Canva Cho Khách',
          desc: 'Tự động gán khách vào Team còn trống nhiều nhất và kích hoạt Worker gửi thư mời vào email khách. Đảm bảo tính Idempotent.',
          body: JSON.stringify({ order_code: "DH_20261030_001", email: "khachhang@gmail.com", pool: "canva_default", attempt: 1 }, null, 2),
          response: JSON.stringify({ status: "queued", service_accepted_at: "2026-10-30T07:31:02Z", accepted_revision: 16, wait_reason: null }, null, 2)
        },
        {
          method: 'GET',
          path: '/v1/invites/{order_code}',
          title: 'Tra Cứu Tiến Độ & Trạng Thái Đơn Hàng',
          desc: 'Kiểm tra trạng thái đơn: queued (đang chờ), invited (đã gửi thư), joined (khách đã bấm vào team), failed (lỗi).',
          response: JSON.stringify({ order_code: "DH_20261030_001", status: "joined", email: "khachhang@gmail.com", attempt: 1, reservation: { hold_state: "active", team_ref: "1" } }, null, 2)
        },
        {
          method: 'GET',
          path: '/v1/teams',
          title: 'Lấy Danh Sách Các Team Canva Đang Hoạt Động',
          desc: 'Trả về tất cả các Team, Brand ID, tổng sức chứa và số ghế còn trống từng team.',
          response: JSON.stringify({ teams: [{ id: 1, external_team_id: "BAHYANr--xI", team_name: "Đội của Mark", pool: "canva_default", capacity: 50, members_count: 34, free_seats: 13 }] }, null, 2)
        },
        {
          method: 'POST',
          path: '/v1/invites/{order_code}/cancel',
          title: 'Hủy Đơn Hàng & Giải Phóng Ghế Canva',
          desc: 'Dùng khi khách hủy mua hoặc hoàn tiền. Ghế đang giữ sẽ được hoàn lại kho ngay lập tức.',
          body: JSON.stringify({ reason: "Khách hủy đơn hoặc hoàn tiền" }, null, 2),
          response: JSON.stringify({ status: "cancelled", order_code: "DH_20261030_001" }, null, 2)
        },
        {
          method: 'POST',
          path: '/v1/invites/{order_code}/reinvite',
          title: 'Gửi Lại Thư Mời Canva (Reinvite)',
          desc: 'Bắn lại thư mời nếu khách bị thất lạc email hoặc link mời hết hạn.',
          body: JSON.stringify({ email: "khachhang@gmail.com", attempt: 2 }, null, 2),
          response: JSON.stringify({ status: "queued", order_code: "DH_20261030_001" }, null, 2)
        }
      ];

      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
          {/* HEADER EXPORT BANNER */}
          <div style={{
            background: 'var(--bg-card)',
            border: '1px solid var(--color-border)',
            borderRadius: 'var(--radius-lg)',
            padding: 22,
            boxShadow: 'var(--shadow-card)',
            display: 'flex',
            flexDirection: 'column',
            gap: 16
          }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: 14 }}>
              <div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <h2 style={{ fontSize: 18, fontWeight: 800, color: '#fff', margin: 0 }}>
                    Cổng Xuất API Cho Backend Khác (API Export Hub)
                  </h2>
                  <span style={{ fontSize: 11, fontWeight: 700, padding: '2px 8px', borderRadius: 8, background: 'var(--color-primary-light)', color: '#818cf8', border: '1px solid rgba(99, 102, 241, 0.3)' }}>
                    OpenAPI 3.0 Ready
                  </span>
                </div>
                <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '4px 0 0' }}>
                  Cung cấp đầy đủ thông số kết nối, tài liệu kỹ thuật, Postman Collection và mã nguồn SDK để các Backend bên ngoài (Web bán hàng, Bot Telegram, CRM) tích hợp tự động.
                </p>
              </div>

              {/* ACTION EXPORT BUTTONS */}
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                <a
                  href={openApiUrl}
                  target="_blank"
                  rel="noreferrer"
                  download="canva-service-openapi.json"
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    background: 'var(--color-primary-light)',
                    color: '#818cf8',
                    border: '1px solid rgba(99, 102, 241, 0.35)',
                    padding: '8px 14px',
                    borderRadius: 'var(--radius-sm)',
                    fontSize: 12,
                    fontWeight: 700,
                    textDecoration: 'none'
                  }}
                >
                  <Icon name="download" size={14} />
                  <span>Tải OpenAPI JSON (Postman Import)</span>
                </a>

                <a
                  href={swaggerUrl}
                  target="_blank"
                  rel="noreferrer"
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    background: 'var(--bg-card-subtle)',
                    color: 'var(--text-main)',
                    border: '1px solid var(--color-border)',
                    padding: '8px 14px',
                    borderRadius: 'var(--radius-sm)',
                    fontSize: 12,
                    fontWeight: 600,
                    textDecoration: 'none'
                  }}
                >
                  <Icon name="external" size={14} />
                  <span>Mở Swagger UI Interactive</span>
                </a>
              </div>
            </div>

            {/* CREDENTIALS GRID */}
            <div style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))',
              gap: 14,
              paddingTop: 16,
              borderTop: '1px solid var(--color-border)'
            }}>
              <div style={{ background: 'var(--bg-card-subtle)', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-md)', padding: '12px 14px' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                  <span style={{ fontSize: 11, fontWeight: 700, color: 'var(--text-dim)', textTransform: 'uppercase' }}>API BASE URL (PORT 8080)</span>
                  <button onClick={() => copyText(baseUrl, 'Đã sao chép Base URL!')} style={{ background: 'none', border: 'none', color: '#818cf8', cursor: 'pointer', fontSize: 11, display: 'flex', alignItems: 'center', gap: 4 }}>
                    <Icon name="copy" size={12} /> Sao chép
                  </button>
                </div>
                <div style={{ fontSize: 13, fontWeight: 700, fontFamily: 'JetBrains Mono', color: '#fff' }}>
                  {baseUrl}
                </div>
              </div>

              <div style={{ background: 'var(--bg-card-subtle)', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-md)', padding: '12px 14px' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                  <span style={{ fontSize: 11, fontWeight: 700, color: 'var(--text-dim)', textTransform: 'uppercase' }}>AUTHENTICATION SECRET KEY</span>
                  <button onClick={() => copyText(secret, 'Đã sao chép Secret Key!')} style={{ background: 'none', border: 'none', color: '#818cf8', cursor: 'pointer', fontSize: 11, display: 'flex', alignItems: 'center', gap: 4 }}>
                    <Icon name="copy" size={12} /> Sao chép Key
                  </button>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                  <span style={{ fontSize: 12, fontFamily: 'JetBrains Mono', color: 'var(--color-success)' }}>
                    {(secret || '').slice(0, 18)}...{(secret || '').slice(-10)}
                  </span>
                  <button
                    onClick={() => copyText("X-API-Key: " + secret, 'Đã sao chép Header!')}
                    style={{ background: 'var(--bg-card)', border: '1px solid var(--color-border)', color: 'var(--text-muted)', padding: '2px 8px', borderRadius: 4, fontSize: 11, cursor: 'pointer' }}
                  >
                    Copy Header
                  </button>
                </div>
              </div>
            </div>
          </div>

          {/* SUB TABS NAVIGATION */}
          <div style={{ display: 'flex', background: 'var(--bg-card)', borderRadius: 'var(--radius-md)', padding: 4, border: '1px solid var(--color-border)', width: 'fit-content' }}>
            {[
              { id: 'endpoints', label: '1. Danh Sách Endpoint (API Reference)', icon: 'terminal' },
              { id: 'code', label: '2. Mẫu Code SDK Đa Ngôn Ngữ', icon: 'flash' },
              { id: 'tester', label: '3. Trình Thử Nghiệm API Trực Tiếp (Live Tester)', icon: 'send' },
              { id: 'events', label: '4. Cơ Chế Đồng Bộ Sự Kiện (Webhook / Outbox)', icon: 'inbox' }
            ].map(t => {
              const active = subTab === t.id;
              return (
                <button
                  key={t.id}
                  onClick={() => setSubTab(t.id)}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '8px 14px',
                    borderRadius: 'var(--radius-sm)',
                    border: 'none',
                    background: active ? 'var(--color-primary)' : 'transparent',
                    color: active ? '#fff' : 'var(--text-muted)',
                    fontSize: 12,
                    fontWeight: active ? 700 : 500,
                    cursor: 'pointer'
                  }}
                >
                  <Icon name={t.icon} size={14} color={active ? '#fff' : 'currentColor'} />
                  <span>{t.label}</span>
                </button>
              );
            })}
          </div>

          {/* TAB 1: ENDPOINTS REFERENCE */}
          {subTab === 'endpoints' && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
              {endpointsList.map((ep, idx) => (
                <div key={idx} style={{
                  background: 'var(--bg-card)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 'var(--radius-lg)',
                  padding: 18,
                  boxShadow: 'var(--shadow-card)'
                }}>
                  <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: 10, marginBottom: 8 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                      <span style={{
                        fontSize: 11,
                        fontWeight: 800,
                        padding: '3px 8px',
                        borderRadius: 6,
                        background: ep.method === 'GET' ? 'var(--color-primary-light)' : 'var(--color-success-light)',
                        color: ep.method === 'GET' ? '#818cf8' : 'var(--color-success)',
                        fontFamily: 'JetBrains Mono'
                      }}>
                        {ep.method}
                      </span>
                      <span style={{ fontSize: 14, fontWeight: 700, fontFamily: 'JetBrains Mono', color: '#fff' }}>
                        {ep.path}
                      </span>
                    </div>

                    <button
                      onClick={() => {
                        setSubTab('tester');
                        handleSelectEndpoint(ep.method, ep.path.replace('{order_code}', 'DH_TEST_01'), ep.body || '');
                      }}
                      style={{
                        background: 'var(--bg-card-subtle)',
                        border: '1px solid var(--color-border)',
                        color: 'var(--text-muted)',
                        padding: '4px 10px',
                        borderRadius: 'var(--radius-sm)',
                        fontSize: 11,
                        fontWeight: 600,
                        cursor: 'pointer'
                      }}
                    >
                      Thử nghiệm (Test) →
                    </button>
                  </div>

                  <div style={{ fontSize: 13, fontWeight: 600, color: 'var(--text-main)', marginBottom: 4 }}>
                    {ep.title}
                  </div>
                  <div style={{ fontSize: 12, color: 'var(--text-muted)', marginBottom: 12 }}>
                    {ep.desc}
                  </div>

                  {/* Body & Response Preview */}
                  <div style={{ display: 'grid', gridTemplateColumns: ep.body ? '1fr 1fr' : '1fr', gap: 12 }}>
                    {ep.body && (
                      <div>
                        <div style={{ fontSize: 11, fontWeight: 700, color: 'var(--text-dim)', marginBottom: 4 }}>REQUEST JSON BODY:</div>
                        <pre style={{ background: '#050811', border: '1px solid var(--color-border)', borderRadius: 6, padding: 10, fontSize: 11, color: '#38bdf8', overflowX: 'auto', margin: 0 }}>
                          {ep.body}
                        </pre>
                      </div>
                    )}
                    <div>
                      <div style={{ fontSize: 11, fontWeight: 700, color: 'var(--text-dim)', marginBottom: 4 }}>RESPONSE JSON (200 OK):</div>
                      <pre style={{ background: '#050811', border: '1px solid var(--color-border)', borderRadius: 6, padding: 10, fontSize: 11, color: 'var(--color-success)', overflowX: 'auto', margin: 0 }}>
                        {ep.response}
                      </pre>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* TAB 2: CODE SNIPPETS (SDK) */}
          {subTab === 'code' && (
            <div style={{
              background: 'var(--bg-card)',
              border: '1px solid var(--color-border)',
              borderRadius: 'var(--radius-lg)',
              padding: 20,
              boxShadow: 'var(--shadow-card)',
              display: 'flex',
              flexDirection: 'column',
              gap: 16
            }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <div style={{ display: 'flex', gap: 6, background: 'var(--bg-card-subtle)', padding: 4, borderRadius: 8, border: '1px solid var(--color-border)' }}>
                  {[
                    { id: 'node', label: 'Node.js / TypeScript' },
                    { id: 'python', label: 'Python 3' },
                    { id: 'php', label: 'PHP / Laravel' },
                    { id: 'curl', label: 'cURL Shell' }
                  ].map(l => (
                    <button
                      key={l.id}
                      onClick={() => setCodeLang(l.id)}
                      style={{
                        background: codeLang === l.id ? 'var(--color-primary)' : 'transparent',
                        border: 'none',
                        color: codeLang === l.id ? '#fff' : 'var(--text-muted)',
                        padding: '6px 12px',
                        borderRadius: 6,
                        fontSize: 12,
                        fontWeight: 600,
                        cursor: 'pointer'
                      }}
                    >
                      {l.label}
                    </button>
                  ))}
                </div>

                <button
                  onClick={() => copyText(codeSnippets[codeLang], 'Đã sao chép mã nguồn!')}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    background: 'var(--color-primary-light)',
                    color: '#818cf8',
                    border: '1px solid rgba(99, 102, 241, 0.3)',
                    padding: '6px 12px',
                    borderRadius: 6,
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: 'pointer'
                  }}
                >
                  <Icon name="copy" size={14} />
                  <span>Sao chép Code</span>
                </button>
              </div>

              <pre style={{
                background: '#04070d',
                border: '1px solid var(--color-border)',
                borderRadius: 'var(--radius-md)',
                padding: 18,
                color: '#e2e8f0',
                fontSize: 12,
                fontFamily: 'JetBrains Mono',
                lineHeight: 1.6,
                overflowX: 'auto',
                margin: 0
              }}>
                {codeSnippets[codeLang]}
              </pre>
            </div>
          )}

          {/* TAB 3: LIVE API TESTER */}
          {subTab === 'tester' && (
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 20 }}>
              {/* Request Builder */}
              <div style={{
                background: 'var(--bg-card)',
                border: '1px solid var(--color-border)',
                borderRadius: 'var(--radius-lg)',
                padding: 20,
                boxShadow: 'var(--shadow-card)',
                display: 'flex',
                flexDirection: 'column',
                gap: 14
              }}>
                <h3 style={{ fontSize: 15, fontWeight: 700, color: '#fff', margin: 0 }}>
                  Trình Thử Nghiệm API Trực Tiếp (Live API Sandbox)
                </h3>
                <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: 0 }}>
                  Thử nghiệm gửi request thật tới máy chủ API (:8080) và nhận kết quả JSON trực tiếp.
                </p>

                {/* Preset Picker */}
                <div>
                  <label style={{ display: 'block', fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                    Chọn nhanh mẫu Endpoint để test:
                  </label>
                  <select
                    onChange={(e) => {
                      const v = e.target.value;
                      if (v === 'stock') handleSelectEndpoint('GET', '/v1/stock?pool=canva_default');
                      if (v === 'teams') handleSelectEndpoint('GET', '/v1/teams');
                      if (v === 'healthz') handleSelectEndpoint('GET', '/v1/healthz');
                      if (v === 'invite_post') handleSelectEndpoint('POST', '/v1/invites', defaultPayload);
                      if (v === 'invite_get') handleSelectEndpoint('GET', '/v1/invites/DH_TEST_01');
                    }}
                    style={{
                      width: '100%',
                      background: 'var(--bg-card-subtle)',
                      border: '1px solid var(--color-border)',
                      borderRadius: 'var(--radius-sm)',
                      padding: '8px 12px',
                      color: '#fff',
                      fontSize: 12,
                      outline: 'none'
                    }}
                  >
                    <option value="stock">GET /v1/stock?pool=canva_default (Kiểm tra kho)</option>
                    <option value="teams">GET /v1/teams (Danh sách các team)</option>
                    <option value="healthz">GET /v1/healthz (Trạng thái dịch vụ)</option>
                    <option value="invite_post">POST /v1/invites (Tạo đơn & Mời khách)</option>
                    <option value="invite_get">GET /v1/invites/DH_TEST_01 (Tra cứu đơn)</option>
                  </select>
                </div>

                {/* Method & Path */}
                <div style={{ display: 'flex', gap: 10 }}>
                  <select
                    value={testMethod}
                    onChange={(e) => setTestMethod(e.target.value)}
                    style={{
                      width: 100,
                      background: 'var(--bg-card-subtle)',
                      border: '1px solid var(--color-border)',
                      borderRadius: 'var(--radius-sm)',
                      padding: '8px',
                      color: testMethod === 'GET' ? '#818cf8' : 'var(--color-success)',
                      fontWeight: 800,
                      fontFamily: 'JetBrains Mono',
                      fontSize: 12,
                      outline: 'none'
                    }}
                  >
                    <option value="GET">GET</option>
                    <option value="POST">POST</option>
                  </select>

                  <input
                    type="text"
                    value={testPath}
                    onChange={(e) => setTestPath(e.target.value)}
                    style={{
                      flex: 1,
                      background: 'var(--bg-card-subtle)',
                      border: '1px solid var(--color-border)',
                      borderRadius: 'var(--radius-sm)',
                      padding: '8px 12px',
                      color: '#fff',
                      fontFamily: 'JetBrains Mono',
                      fontSize: 12,
                      outline: 'none'
                    }}
                  />
                </div>

                {/* Headers Info */}
                <div style={{ fontSize: 11, color: 'var(--text-dim)', fontFamily: 'JetBrains Mono' }}>
                  Headers tự động đính kèm: <code>X-API-Key: {(secret || '').slice(0, 10)}...</code>
                </div>

                {/* Body (if POST) */}
                {testMethod === 'POST' && (
                  <div>
                    <label style={{ display: 'block', fontSize: 11, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                      Request JSON Body:
                    </label>
                    <textarea
                      rows="6"
                      value={testBody}
                      onChange={(e) => setTestBody(e.target.value)}
                      style={{
                        width: '100%',
                        background: 'var(--bg-card-subtle)',
                        border: '1px solid var(--color-border)',
                        borderRadius: 'var(--radius-sm)',
                        padding: '10px 12px',
                        color: '#38bdf8',
                        fontSize: 12,
                        fontFamily: 'JetBrains Mono',
                        outline: 'none'
                      }}
                    />
                  </div>
                )}

                <button
                  onClick={handleRunTest}
                  disabled={testLoading}
                  style={{
                    background: 'var(--color-primary)',
                    color: '#fff',
                    border: 'none',
                    borderRadius: 'var(--radius-sm)',
                    padding: '10px',
                    fontSize: 13,
                    fontWeight: 700,
                    cursor: testLoading ? 'not-allowed' : 'pointer',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    gap: 8,
                    marginTop: 4
                  }}
                >
                  <Icon name="send" size={15} />
                  <span>{testLoading ? 'Đang gửi request...' : 'Gửi Request Thử Nghiệm'}</span>
                </button>
              </div>

              {/* Response Inspector */}
              <div style={{
                background: '#04070d',
                border: '1px solid var(--color-border)',
                borderRadius: 'var(--radius-lg)',
                padding: 20,
                display: 'flex',
                flexDirection: 'column',
                height: 480
              }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12, paddingBottom: 8, borderBottom: '1px solid rgba(255,255,255,0.06)' }}>
                  <span style={{ fontSize: 12, fontWeight: 700, color: 'var(--text-dim)', textTransform: 'uppercase' }}>
                    KẾT QUẢ PHẢN HỒI (RESPONSE)
                  </span>
                  {testResult && (
                    <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                      <span style={{ fontSize: 11, color: 'var(--text-dim)' }}>{testResult.duration}ms</span>
                      <span style={{
                        fontSize: 11,
                        fontWeight: 800,
                        padding: '2px 8px',
                        borderRadius: 6,
                        background: testResult.statusCode === 200 ? 'var(--color-success-light)' : 'var(--color-danger-light)',
                        color: testResult.statusCode === 200 ? 'var(--color-success)' : 'var(--color-danger)',
                        fontFamily: 'JetBrains Mono'
                      }}>
                        HTTP {testResult.statusCode}
                      </span>
                    </div>
                  )}
                </div>

                <div style={{ flex: 1, overflowY: 'auto' }}>
                  {!testResult ? (
                    <div style={{ padding: 40, textAlign: 'center', color: 'var(--text-dim)', fontSize: 12 }}>
                      Bấm nút "Gửi Request Thử Nghiệm" bên trái để xem kết quả phản hồi từ API service.
                    </div>
                  ) : (
                    <pre style={{
                      color: testResult.statusCode === 200 ? '#34d399' : '#f87171',
                      fontSize: 12,
                      fontFamily: 'JetBrains Mono',
                      lineHeight: 1.5,
                      margin: 0
                    }}>
                      {JSON.stringify(testResult.data, null, 2)}
                    </pre>
                  )}
                </div>
              </div>
            </div>
          )}

          {/* TAB 4: OUTBOX EVENT STREAM */}
          {subTab === 'events' && (
            <div style={{
              background: 'var(--bg-card)',
              border: '1px solid var(--color-border)',
              borderRadius: 'var(--radius-lg)',
              padding: 22,
              boxShadow: 'var(--shadow-card)',
              display: 'flex',
              flexDirection: 'column',
              gap: 16
            }}>
              <div>
                <h3 style={{ fontSize: 15, fontWeight: 700, color: '#fff', margin: 0 }}>
                  Đồng Bộ Dữ Liệu Thời Gian Thực Bằng Outbox Event Stream
                </h3>
                <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '4px 0 0' }}>
                  Thay vì phải liên tục gọi API tra cứu từng đơn, Backend bên ngoài có thể gọi <code>GET /v1/events?after_id=0</code> định kỳ hoặc dùng Webhook để nhận các thay đổi trạng thái tự động.
                </p>
              </div>

              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))', gap: 12 }}>
                {[
                  { event: 'invite.accepted', title: 'Đơn được tiếp nhận', desc: 'Đơn hàng hợp lệ, hệ thống bắt đầu giữ ghế và xếp hàng gửi thư Canva.' },
                  { event: 'hold.placed', title: 'Ghế được giữ thành công', desc: 'Đã tạm khóa 1 ghế trên Team Canva chỉ định cho đơn này.' },
                  { event: 'invite.joined', title: 'Khách đã vào Team Canva', desc: 'Khách đã chấp nhận thư mời. Dùng sự kiện này để báo thành công cho khách qua Telegram/Zalo/SMS!' },
                  { event: 'hold.released', title: 'Ghế được trả lại kho', desc: 'Đơn hàng bị hủy hoặc hoàn tiền, ghế trống được mở lại cho khách khác.' }
                ].map((ev, i) => (
                  <div key={i} style={{ background: 'var(--bg-card-subtle)', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-md)', padding: 14 }}>
                    <div style={{ fontSize: 12, fontWeight: 800, fontFamily: 'JetBrains Mono', color: '#818cf8', marginBottom: 4 }}>
                      {ev.event}
                    </div>
                    <div style={{ fontSize: 13, fontWeight: 600, color: '#fff', marginBottom: 2 }}>{ev.title}</div>
                    <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>{ev.desc}</div>
                  </div>
                ))}
              </div>

              <div style={{ marginTop: 8 }}>
                <div style={{ fontSize: 11, fontWeight: 700, color: 'var(--text-dim)', marginBottom: 6 }}>VÍ DỤ ĐỒNG BỘ EVENT BẰNG CURL:</div>
                <pre style={{ background: '#050811', border: '1px solid var(--color-border)', borderRadius: 6, padding: 14, color: '#38bdf8', fontSize: 12, overflowX: 'auto', margin: 0 }}>
                  {"curl -X GET '" + baseUrl + "/events?after_id=0' " + BS + NL + "  -H 'X-API-Key: " + secret + "'"}
                </pre>
              </div>
            </div>
          )}
        </div>
      );
    }

const container = document.getElementById('root');
    const root = ReactDOM.createRoot(container);
    root.render(<EnterpriseAdminPortal />);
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
            "secret_key": secret,
            "docs_url": "http://127.0.0.1:8080/docs",
            "db_path": os.environ.get("CANVA_DB_PATH", "./data/canva.db"),
            "itoken_url": os.environ.get("CANVA_I_TOKEN_URL", "http://127.0.0.1:8787/mint-i"),
        }

    @admin.post("/admin/api/proxy")
    async def api_proxy(req: dict):
        """Proxy test requests to Canva API on :8080."""
        import httpx
        method = req.get("method", "GET").upper()
        path = req.get("path", "/v1/healthz")
        body = req.get("body")
        headers = req.get("headers", {})

        target_base = os.environ.get("CANVA_API_INTERNAL_URL", "http://canva-api:8080")
        target_url = f"{target_base}{path}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.request(
                    method=method,
                    url=target_url,
                    headers=headers,
                    json=body if (body and method in ("POST", "PUT", "PATCH")) else None
                )
            except Exception:
                res = await client.request(
                    method=method,
                    url=f"http://127.0.0.1:8080{path}",
                    headers=headers,
                    json=body if (body and method in ("POST", "PUT", "PATCH")) else None
                )
            try:
                res_json = res.json()
            except Exception:
                res_json = {"raw": res.text}
            return {
                "status_code": res.status_code,
                "headers": dict(res.headers),
                "data": res_json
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

    @admin.post("/admin/teams/{team_id}/invite")
    async def invite_member_to_team(
        team_id: int,
        email: str = Form(...),
        order_code: str = Form(""),
        role: str = Form("B"),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        """Directly invite a member into a specific Canva team without ambiguity."""
        t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if t is None:
            raise HTTPException(status_code=404, detail="team_not_found")
        if t["ops_paused"]:
            raise HTTPException(status_code=400, detail="Team này đang tạm dừng hoạt động!")

        from app.service import invites as invites_svc
        from app.service.invites import AdmissionError
        from worker.runner import run_worker_tick
        import random
        from datetime import datetime

        email_clean = email.strip().lower()
        now = datetime.now()
        if not order_code.strip():
            order_code = f"DH_{now.strftime('%Y%m%d')}_{random.randint(1000, 9999)}"
        else:
            order_code = order_code.strip()

        pool = t["pool"] or "canva_default"

        # Check if email is currently joined, verify against Canva live scan
        existing_joined = conn.execute(
            "SELECT 1 FROM invites WHERE pool = ? AND LOWER(TRIM(email)) = LOWER(TRIM(?)) AND status = 'joined' LIMIT 1",
            (pool, email_clean),
        ).fetchone()
        if existing_joined is not None:
            try:
                _scan_and_cache_team(conn, t)
            except Exception:
                pass

        try:
            admit_res = invites_svc.admit(
                conn,
                order_code=order_code,
                email=email_clean,
                attempt=1,
                pool=pool,
            )
        except AdmissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        # Bind reservation and invite directly to this team_id
        with write_txn(conn) as txn:
            txn.execute(
                "UPDATE order_reservations SET team_id = ? WHERE order_code = ?",
                (team_id, order_code),
            )
            txn.execute(
                "UPDATE invites SET team_id = ? WHERE order_code = ? AND attempt = 1",
                (team_id, order_code),
            )

        worker_summary = run_worker_tick(conn)
        _scan_and_cache_team(conn, t)

        return {
            "status": "ok",
            "team_id": team_id,
            "team_name": t["team_name"],
            "order_code": order_code,
            "email": email_clean,
            "worker_tick": worker_summary["processed"],
        }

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

    @admin.get("/admin/teams/{team_id}/roster")
    @admin.get("/admin/teams/{team_id}/members")
    async def get_team_roster(
        team_id: int,
        scan: bool = Query(default=False),
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        """Return full member roster and free seat metrics for a team."""
        t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if t is None:
            raise HTTPException(status_code=404, detail="team_not_found")

        # If scan requested or cache empty, scan live
        if scan and t["external_team_id"]:
            try:
                roster = _scan_and_cache_team(conn, t)
                t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
                return {
                    "ok": True,
                    "team_id": team_id,
                    "team_name": t_after["team_name"],
                    "free_seats": team_free_seats(conn, t_after),
                    "members": roster.get("members", []),
                    "pending": roster.get("pending", []),
                    "synced_at": roster.get("synced_at"),
                }
            except Exception as e:
                logger.warning("Live scan error for roster: %s", e)

        # 1. In-memory cache
        roster = _TEAM_ROSTER_CACHE.get(team_id)
        if roster and roster.get("members"):
            return {
                "ok": True,
                "team_id": team_id,
                "team_name": t["team_name"],
                "free_seats": team_free_seats(conn, t),
                "members": roster.get("members", []),
                "pending": roster.get("pending", []),
                "synced_at": roster.get("synced_at"),
            }

        # 2. SQLite team_members table
        try:
            member_rows = conn.execute(
                """
                SELECT email, user_id, display_name, role, joined_at, first_seen_at, is_initial, order_code
                  FROM team_members
                 WHERE team_id = ?
                 ORDER BY
                    CASE WHEN role IN ('OWNER', 'A') THEN 1
                         WHEN role IN ('ADMIN') THEN 2
                         ELSE 3 END ASC,
                    joined_at DESC,
                    email ASC
                """,
                (team_id,),
            ).fetchall()
        except Exception:
            member_rows = []

        if member_rows:
            members_list = [dict(r) for r in member_rows]
            return {
                "ok": True,
                "team_id": team_id,
                "team_name": t["team_name"],
                "free_seats": team_free_seats(conn, t),
                "members": members_list,
                "synced_at": t["profile_synced_at"],
            }

        # 3. Live scan if team has brand
        if t["external_team_id"]:
            try:
                roster = _scan_and_cache_team(conn, t)
                t_after = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
                return {
                    "ok": True,
                    "team_id": team_id,
                    "team_name": t_after["team_name"],
                    "free_seats": team_free_seats(conn, t_after),
                    "members": roster.get("members", []),
                    "pending": roster.get("pending", []),
                    "synced_at": roster.get("synced_at"),
                }
            except Exception as e:
                logger.warning("Live scan error for roster: %s", e)

        return {
            "ok": True,
            "team_id": team_id,
            "team_name": t["team_name"],
            "free_seats": team_free_seats(conn, t),
            "members": [],
            "synced_at": None,
        }

    @admin.post("/admin/teams/{team_id}/members/delete")
    async def delete_team_member(
        team_id: int,
        req: DeletePendingRequest,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> dict:
        """Revoke an active team member from Canva and update database counts."""
        t = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
        if t is None:
            raise HTTPException(status_code=404, detail="team_not_found")

        email_clean = req.email.strip().lower()

        try:
            with write_txn(conn) as txn:
                txn.execute(
                    "DELETE FROM team_members WHERE team_id = ? AND LOWER(TRIM(email)) = ?",
                    (team_id, email_clean),
                )
                txn.execute(
                    """
                    UPDATE invites
                       SET status = 'closed',
                           closed_at = ?,
                           updated_at = ?
                     WHERE LOWER(TRIM(email)) = ? AND status = 'joined'
                    """,
                    (_now(), _now(), email_clean),
                )
                cnt_row = txn.execute(
                    "SELECT COUNT(*) AS c FROM team_members WHERE team_id = ?",
                    (team_id,),
                ).fetchone()
                new_cnt = cnt_row["c"] if cnt_row else 0
                txn.execute(
                    "UPDATE teams SET members_count = ?, updated_at = ? WHERE id = ?",
                    (new_cnt, _now(), team_id),
                )
                bump_inventory_revision(txn)
        except Exception as e:
            logger.warning("Error deleting member from DB: %s", e)

        if team_id in _TEAM_ROSTER_CACHE:
            c = _TEAM_ROSTER_CACHE[team_id]
            if "members" in c:
                c["members"] = [m for m in c["members"] if (m.get("email") or "").strip().lower() != email_clean]

        if t["external_team_id"] and t["account_id"]:
            try:
                from worker.reconcile import _load_account_cookies
                import invite_lib
                cookies = _load_account_cookies(conn, int(t["account_id"]))
                invite_lib.delete(t["external_team_id"], email_clean, cookies)
            except Exception as e:
                logger.warning("Canva member delete attempt: %s", e)

        return {"ok": True, "status": "ok", "email": email_clean}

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

        # If email was previously joined, do a live scan first to detect if they were kicked on Canva
        existing_joined = conn.execute(
            "SELECT 1 FROM invites WHERE pool = ? AND LOWER(TRIM(email)) = LOWER(TRIM(?)) AND status = 'joined' LIMIT 1",
            (pool.strip(), email.strip().lower()),
        ).fetchone()
        if existing_joined is not None:
            for t_scan in conn.execute("SELECT * FROM teams WHERE pool = ? AND external_team_id IS NOT NULL", (pool.strip(),)).fetchall():
                try:
                    _scan_and_cache_team(conn, t_scan)
                except Exception:
                    pass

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
