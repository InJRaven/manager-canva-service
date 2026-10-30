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
  <title>VHPS Canva Multi-Team — Hệ Thống Quản Trị Dịch Vụ Canva Pro</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  
  <!-- React 18 & Babel Standalone -->
  <script src="https://unpkg.com/react@18/umd/react.production.min.js" crossorigin></script>
  <script src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js" crossorigin></script>
  <script src="https://unpkg.com/@babel/standalone/babel.min.js"></script>

  <style>
    :root {
      --bg-base: #090d16;
      --bg-surface: #111827;
      --bg-surface-elevated: #1e293b;
      --bg-surface-subtle: #0f172a;
      
      --color-primary: #6366f1;
      --color-primary-hover: #4f46e5;
      --color-primary-light: rgba(99, 102, 241, 0.15);
      
      --color-success: #10b981;
      --color-success-hover: #059669;
      --color-success-light: rgba(16, 185, 129, 0.15);
      
      --color-warning: #f59e0b;
      --color-warning-light: rgba(245, 158, 11, 0.15);
      
      --color-danger: #ef4444;
      --color-danger-hover: #dc2626;
      --color-danger-light: rgba(239, 68, 68, 0.15);
      
      --color-border: rgba(255, 255, 255, 0.08);
      --color-border-bright: rgba(255, 255, 255, 0.16);
      --color-border-active: rgba(99, 102, 241, 0.4);
      
      --text-main: #f8fafc;
      --text-muted: #94a3b8;
      --text-dim: #64748b;
      
      --radius-sm: 6px;
      --radius-md: 10px;
      --radius-lg: 14px;
      
      --shadow-sm: 0 2px 6px rgba(0, 0, 0, 0.3);
      --shadow-md: 0 10px 24px -6px rgba(0, 0, 0, 0.5);
      --shadow-lg: 0 20px 40px -10px rgba(0, 0, 0, 0.7);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    
    body {
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      background: var(--bg-base);
      background-image: 
        radial-gradient(circle at 10% 10%, rgba(99, 102, 241, 0.08) 0%, transparent 45%),
        radial-gradient(circle at 90% 15%, rgba(56, 189, 248, 0.07) 0%, transparent 40%),
        radial-gradient(circle at 50% 95%, rgba(16, 185, 129, 0.06) 0%, transparent 50%);
      background-attachment: fixed;
      color: var(--text-main);
      min-height: 100vh;
      font-size: 14px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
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

    /* Accessible focus rings */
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
  <div id="root"></div>

  <script type="text/babel">
    const { useState, useEffect, useMemo, useCallback, useRef } = React;

    // --- Lucide/Heroicon Style Clean SVG Icons ---
    const Icon = ({ name, size = 18, color = "currentColor", className = "" }) => {
      const paths = {
        home: <path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z M9 22V12h6v10" />,
        teams: <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2 M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zm14 10v-2a4 4 0 0 0-3-3.87 M16 3.13a4 4 0 0 1 0 7.75" />,
        telegram: <path d="M22 2L11 13 M22 2l-7 20-4-9-9-4 20-7z" />,
        api: <path d="M16 18l6-6-6-6 M8 6l-6 6 6 6" />,
        check: <path d="M20 6L9 17l-5-5" />,
        alert: <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z M12 9v4 M12 17h.01" />,
        refresh: <path d="M23 4v6h-6 M1 20v-6h6 M3.51 9a9 9 0 0 1 14.85-3.36L23 10 M1 14l4.64 4.36A9 9 0 0 0 20.49 15" />,
        send: <path d="M22 2L11 13 M22 2l-7 20-4-9-9-4 20-7z" />,
        plus: <path d="M12 5v14 M5 12h14" />,
        search: <><circle cx="11" cy="11" r="8" /><line x1="21" y1="21" x2="16.65" y2="16.65" /></>,
        copy: <><rect x="9" y="9" width="13" height="13" rx="2" ry="2" /><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" /></>,
        external: <><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" /><polyline points="15 3 21 3 21 9" /><line x1="10" y1="14" x2="21" y2="3" /></>,
        user: <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2 M12 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8z" />,
        userMinus: <><path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2 M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8z" /><line x1="23" y1="11" x2="17" y2="11" /></>,
        shield: <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />,
        info: <><circle cx="12" cy="12" r="10" /><line x1="12" y1="16" x2="12" y2="12" /><line x1="12" y1="8" x2="12.01" y2="8" /></>,
        x: <path d="M18 6L6 18 M6 6l12 12" />,
        chevronDown: <polyline points="6 9 12 15 18 9" />,
        chevronUp: <polyline points="18 15 12 9 6 15" />,
        eye: <><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" /></>,
        eyeOff: <><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94 M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19 M1 1l22 22" /></>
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

    // Helper: Tạo mã đơn hàng ngẫu nhiên thân thiện
    const generateOrderCode = () => {
      const now = new Date();
      const rand = Math.floor(1000 + Math.random() * 9000);
      return `DH_${now.getFullYear()}${String(now.getMonth()+1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}_${rand}`;
    };

    // --- Main App Component ---
    function CanvaAdminApp() {
      // Navigation Tab: 'ops' (Tác vụ & Đơn hàng) | 'teams' (Quản lý các Team) | 'telegram' (Bot Telegram) | 'api' (Kết nối API)
      const [currentTab, setCurrentTab] = useState('ops');
      const [loading, setLoading] = useState(false);
      const [toasts, setToasts] = useState([]);

      // System Data
      const [teams, setTeams] = useState([]);
      const [invites, setInvites] = useState([]);
      const [configSummary, setConfigSummary] = useState(null);

      // Form 1: Nạp Cookie State
      const [cookieInput, setCookieInput] = useState('');
      const [brandIdInput, setBrandIdInput] = useState('');
      const [cookieLoading, setCookieLoading] = useState(false);
      const [cookieResult, setCookieResult] = useState(null);
      const [showF12Guide, setShowF12Guide] = useState(false);

      // Form 2: Gửi Lời Mời State
      const [orderCode, setOrderCode] = useState(generateOrderCode());
      const [customerEmail, setCustomerEmail] = useState('');
      const [inviteLoading, setInviteLoading] = useState(false);
      const [inviteResult, setInviteResult] = useState(null);

      // Filter Invites Table
      const [inviteSearch, setInviteSearch] = useState('');
      const [statusFilter, setStatusFilter] = useState('ALL');

      // Modal Roster
      const [rosterModal, setRosterModal] = useState({ open: false, team: null, members: [], loading: false, search: '' });

      // Telegram Bot State
      const [teleConfig, setTeleConfig] = useState({ bot_token: '', admin_ids: '', auto_start: true });
      const [teleStatus, setTeleStatus] = useState({ running: false, username: '', updates_processed: 0 });
      const [teleLogs, setTeleLogs] = useState([]);
      const [showToken, setShowToken] = useState(false);

      // Toast Notifications
      const addToast = useCallback((msg, type = 'info') => {
        const id = Date.now() + Math.random();
        setToasts(prev => [...prev, { id, msg, type }]);
        setTimeout(() => setToasts(prev => prev.filter(t => t.id !== id)), 4500);
      }, []);

      // Fetch Data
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
          if (!silent) addToast('Lỗi kết nối máy chủ: ' + err.message, 'error');
        } finally {
          if (!silent) setLoading(false);
        }
      }, [addToast]);

      // Fetch Telegram
      const loadTelegram = useCallback(async () => {
        try {
          const [cfg, logs] = await Promise.all([
            fetch('/admin/telegram/config').then(r => r.json()),
            fetch('/admin/telegram/logs').then(r => r.json())
          ]);
          if (cfg) {
            setTeleConfig({
              bot_token: cfg.bot_token || '',
              admin_ids: cfg.admin_ids || '',
              auto_start: !!cfg.auto_start
            });
            setTeleStatus({
              running: !!cfg.running,
              username: cfg.bot_username || '',
              updates_processed: cfg.updates_processed || 0
            });
          }
          if (logs && logs.logs) setTeleLogs(logs.logs);
        } catch (err) {}
      }, []);

      useEffect(() => {
        loadData();
        loadTelegram();
        const timer = setInterval(() => {
          loadData(true);
          if (currentTab === 'telegram') loadTelegram();
        }, 12000);
        return () => clearInterval(timer);
      }, [loadData, loadTelegram, currentTab]);

      // Tính toán tồn kho & KPI
      const kpis = useMemo(() => {
        const totalTeams = teams.length;
        const totalCapacity = teams.reduce((acc, t) => acc + (t.capacity_detected || 0), 0);
        const freeSeats = teams.reduce((acc, t) => acc + (t.free_seats || 0), 0);
        const usedSeats = Math.max(0, totalCapacity - freeSeats);
        const totalInvites = invites.length;
        return { totalTeams, totalCapacity, freeSeats, usedSeats, totalInvites };
      }, [teams, invites]);

      // XỬ LÝ 1: Nạp Cookie Canva
      const handleImportCookie = async (e) => {
        e.preventDefault();
        setCookieResult(null);
        if (!cookieInput.trim()) {
          addToast('Vui lòng dán chuỗi Raw Cookie Canva!', 'error');
          return;
        }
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
            setCookieResult({
              success: true,
              message: `Đã nạp thành công! Đội: "${res.team_name}" • Sức chứa: ${res.capacity_detected} ghế • Ghế trống: ${res.free_seats} ghế`
            });
            addToast('Nạp Cookie & Nhận diện Team thành công!', 'success');
            setCookieInput('');
            setBrandIdInput('');
            loadData(true);
          } else {
            setCookieResult({ success: false, message: res.error || 'Nạp Cookie thất bại' });
            addToast('Lỗi: ' + (res.error || 'Nạp cookie thất bại'), 'error');
          }
        } catch (err) {
          setCookieResult({ success: false, message: 'Lỗi mạng: ' + err.message });
          addToast('Lỗi: ' + err.message, 'error');
        } finally {
          setCookieLoading(false);
        }
      };

      // XỬ LÝ 2: Gửi Lời Mời Cho Khách
      const handleSendInvite = async (e) => {
        e.preventDefault();
        setInviteResult(null);
        const cleanEmail = customerEmail.trim().toLowerCase();
        if (!cleanEmail || !cleanEmail.includes('@')) {
          addToast('Vui lòng nhập email hợp lệ của khách hàng!', 'error');
          return;
        }
        if (!orderCode.trim()) {
          addToast('Vui lòng nhập hoặc tạo mã đơn hàng!', 'error');
          return;
        }

        setInviteLoading(true);
        try {
          const fd = new URLSearchParams();
          fd.append('order_code', orderCode.trim());
          fd.append('email', cleanEmail);
          fd.append('pool', 'canva_default');
          fd.append('attempt', '1');

          const res = await fetch('/admin/test-invite', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: fd.toString()
          }).then(r => r.json());

          if (res.worker_tick || res.admission) {
            setInviteResult({
              success: true,
              message: `Đã gửi lời mời Canva thành công cho khách [${cleanEmail}] với mã đơn [${orderCode.trim()}]!`
            });
            addToast(`Đã gửi lời mời cho đơn ${orderCode}!`, 'success');
            setCustomerEmail('');
            setOrderCode(generateOrderCode());
            loadData(true);
          } else {
            const err = res.detail || res.error || 'Không thể gửi lời mời';
            setInviteResult({ success: false, message: err });
            addToast('Lỗi: ' + err, 'error');
          }
        } catch (err) {
          setInviteResult({ success: false, message: 'Lỗi: ' + err.message });
          addToast('Lỗi kết nối: ' + err.message, 'error');
        } finally {
          setInviteLoading(false);
        }
      };

      // XỬ LÝ: Xác nhận khách đã vào (Resolve)
      const handleResolveOrder = async (oc) => {
        try {
          const res = await fetch(`/admin/invites/${oc}/resolve`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ resolution: 'joined', note: 'Xác nhận trực tiếp từ Admin' })
          }).then(r => r.json());

          if (res.status === 'ok' || res.status === 'joined') {
            addToast(`Đơn ${oc} đã được chuyển sang trạng thái ĐÃ VÀO (joined)!`, 'success');
            loadData(true);
          }
        } catch (err) {
          addToast('Lỗi: ' + err.message, 'error');
        }
      };

      // XỬ LÝ: Gửi lại lời mời (Reinvite)
      const handleReinvite = async (oc) => {
        try {
          const res = await fetch(`/admin/invites/${oc}/reinvite`, { method: 'POST' }).then(r => r.json());
          if (res.status === 'ok') {
            addToast(`Đã xếp hàng gửi lại lời mời cho đơn ${oc}!`, 'success');
            loadData(true);
          } else {
            addToast('Lỗi gửi lại: ' + (res.error || 'Thất bại'), 'error');
          }
        } catch (err) {
          addToast('Lỗi: ' + err.message, 'error');
        }
      };

      // XỬ LÝ: Mở Modal Roster (Xem thành viên Team)
      const openRoster = async (team) => {
        setRosterModal({ open: true, team, members: [], loading: true, search: '' });
        try {
          const res = await fetch(`/admin/teams/${team.id}/roster`).then(r => r.json());
          setRosterModal(prev => ({ ...prev, members: res.members || [], loading: false }));
        } catch (err) {
          addToast('Lỗi tải danh sách thành viên: ' + err.message, 'error');
          setRosterModal(prev => ({ ...prev, loading: false }));
        }
      };

      // XỬ LÝ: Thu hồi ghế / Xóa thành viên
      const handleRemoveMember = async (email) => {
        if (!confirm(`Bạn có chắc muốn xóa thành viên ${email} khỏi Team Canva này không?`)) return;
        try {
          const res = await fetch(`/admin/teams/${rosterModal.team.id}/members/delete`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email })
          }).then(r => r.json());

          if (res.status === 'ok') {
            addToast(`Đã thu hồi ghế của ${email}!`, 'success');
            setRosterModal(prev => ({
              ...prev,
              members: prev.members.filter(m => m.email.toLowerCase() !== email.toLowerCase())
            }));
            loadData(true);
          } else {
            addToast('Lỗi: ' + (res.error || 'Không thể xóa'), 'error');
          }
        } catch (err) {
          addToast('Lỗi gọi API: ' + err.message, 'error');
        }
      };

      // Lọc danh sách đơn hàng
      const filteredInvites = useMemo(() => {
        return invites.filter(inv => {
          const match = (inv.order_code || '').toLowerCase().includes(inviteSearch.toLowerCase()) ||
                        (inv.email_masked || '').toLowerCase().includes(inviteSearch.toLowerCase());
          if (!match) return false;
          if (statusFilter !== 'ALL' && inv.status !== statusFilter) return false;
          return true;
        });
      }, [invites, inviteSearch, statusFilter]);

      return (
        <div style={{ minHeight: '100vh', display: 'flex', flexDirection: 'column' }}>
          {/* TOAST STACK */}
          <div style={{ position: 'fixed', bottom: 20, right: 20, zIndex: 9999, display: 'flex', flexDirection: 'column', gap: 10 }}>
            {toasts.map(t => (
              <div
                key={t.id}
                style={{
                  background: t.type === 'error' ? 'var(--color-danger)' : t.type === 'success' ? 'var(--color-success)' : 'var(--color-primary)',
                  color: '#fff',
                  padding: '12px 18px',
                  borderRadius: 10,
                  fontSize: 13,
                  fontWeight: 600,
                  boxShadow: 'var(--shadow-lg)',
                  display: 'flex',
                  alignItems: 'center',
                  gap: 10
                }}
              >
                <Icon name={t.type === 'error' ? 'alert' : t.type === 'success' ? 'check' : 'info'} size={18} color="#fff" />
                <span>{t.msg}</span>
              </div>
            ))}
          </div>

          {/* TOP NAVBAR */}
          <header style={{
            background: 'var(--bg-surface)',
            borderBottom: '1px solid var(--color-border)',
            padding: '14px 28px',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            position: 'sticky',
            top: 0,
            zIndex: 40
          }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 16 }}>
              <div style={{
                width: 36,
                height: 36,
                borderRadius: 8,
                background: 'linear-gradient(135deg, #6366f1 0%, #10b981 100%)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                boxShadow: '0 4px 12px rgba(16, 185, 129, 0.3)'
              }}>
                <Icon name="shield" size={20} color="#fff" />
              </div>
              <div>
                <div style={{ fontSize: 16, fontWeight: 800, color: '#fff', letterSpacing: '-0.3px' }}>
                  VIỆT HÀ SHOP — CANVA PRO MANAGER
                </div>
                <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                  Hệ Thống Tự Động Quản Lý Đội & Gửi Lời Mời Khách Hàng
                </div>
              </div>
            </div>

            {/* TAB SELECTOR */}
            <nav style={{ display: 'flex', background: 'var(--bg-surface-subtle)', borderRadius: 10, padding: 4, border: '1px solid var(--color-border)' }}>
              {[
                { id: 'ops', label: 'Tác Vụ & Đơn Hàng', icon: 'home' },
                { id: 'teams', label: `Quản Lý Các Team (${teams.length})`, icon: 'teams' },
                { id: 'telegram', label: 'Bot Telegram', icon: 'telegram', live: teleStatus.running },
                { id: 'api', label: 'Kết Nối API', icon: 'api' }
              ].map(tab => {
                const active = currentTab === tab.id;
                return (
                  <button
                    key={tab.id}
                    onClick={() => setCurrentTab(tab.id)}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 8,
                      padding: '8px 16px',
                      borderRadius: 8,
                      border: 'none',
                      background: active ? 'var(--color-primary)' : 'transparent',
                      color: active ? '#fff' : 'var(--text-muted)',
                      fontSize: 13,
                      fontWeight: active ? 700 : 500,
                      cursor: 'pointer',
                      transition: 'all 150ms ease'
                    }}
                  >
                    <Icon name={tab.icon} size={16} color={active ? '#fff' : 'currentColor'} />
                    <span>{tab.label}</span>
                    {tab.live && (
                      <span style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--color-success)', display: 'inline-block' }}></span>
                    )}
                  </button>
                );
              })}
            </nav>

            {/* QUICK ACTIONS */}
            <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
              <button
                onClick={() => { loadData(); addToast('Đã làm mới dữ liệu!', 'info'); }}
                disabled={loading}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  background: 'var(--bg-surface-elevated)',
                  border: '1px solid var(--color-border)',
                  color: 'var(--text-main)',
                  padding: '7px 14px',
                  borderRadius: 8,
                  fontSize: 12,
                  fontWeight: 600,
                  cursor: 'pointer'
                }}
              >
                <Icon name="refresh" size={14} className={loading ? 'spinner' : ''} />
                <span>Làm mới</span>
              </button>
            </div>
          </header>

          {/* MAIN CONTENT */}
          <main style={{ flex: 1, maxWidth: 1320, width: '100%', margin: '0 auto', padding: '24px 20px' }}>
            
            {/* KPI STATS BANNER */}
            <div style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
              gap: 16,
              marginBottom: 24
            }}>
              <div style={{
                background: 'var(--bg-surface)',
                border: '1px solid var(--color-border)',
                borderRadius: 'var(--radius-lg)',
                padding: '16px 20px',
                display: 'flex',
                alignItems: 'center',
                gap: 16
              }}>
                <div style={{ width: 44, height: 44, borderRadius: 10, background: 'rgba(99, 102, 241, 0.15)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <Icon name="teams" size={22} color="var(--color-primary)" />
                </div>
                <div>
                  <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>Tổng Số Team Canva</div>
                  <div style={{ fontSize: 24, fontWeight: 800, color: '#fff' }}>{kpis.totalTeams} <span style={{ fontSize: 13, fontWeight: 400, color: 'var(--text-dim)' }}>đội</span></div>
                </div>
              </div>

              <div style={{
                background: 'var(--bg-surface)',
                border: '1px solid rgba(16, 185, 129, 0.3)',
                borderRadius: 'var(--radius-lg)',
                padding: '16px 20px',
                display: 'flex',
                alignItems: 'center',
                gap: 16
              }}>
                <div style={{ width: 44, height: 44, borderRadius: 10, background: 'rgba(16, 185, 129, 0.15)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <Icon name="check" size={22} color="var(--color-success)" />
                </div>
                <div>
                  <div style={{ fontSize: 12, color: 'var(--color-success)', fontWeight: 600 }}>Ghế Còn Trống (Bán Ngay)</div>
                  <div style={{ fontSize: 24, fontWeight: 800, color: 'var(--color-success)' }}>{kpis.freeSeats} <span style={{ fontSize: 13, fontWeight: 400, color: 'var(--text-dim)' }}>ghế sẵn sàng</span></div>
                </div>
              </div>

              <div style={{
                background: 'var(--bg-surface)',
                border: '1px solid var(--color-border)',
                borderRadius: 'var(--radius-lg)',
                padding: '16px 20px',
                display: 'flex',
                alignItems: 'center',
                gap: 16
              }}>
                <div style={{ width: 44, height: 44, borderRadius: 10, background: 'rgba(245, 158, 11, 0.15)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <Icon name="user" size={22} color="var(--color-warning)" />
                </div>
                <div>
                  <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>Ghế Đã Có Khách Dùng</div>
                  <div style={{ fontSize: 24, fontWeight: 800, color: '#fff' }}>{kpis.usedSeats} / {kpis.totalCapacity} <span style={{ fontSize: 13, fontWeight: 400, color: 'var(--text-dim)' }}>ghế</span></div>
                </div>
              </div>

              <div style={{
                background: 'var(--bg-surface)',
                border: '1px solid var(--color-border)',
                borderRadius: 'var(--radius-lg)',
                padding: '16px 20px',
                display: 'flex',
                alignItems: 'center',
                gap: 16
              }}>
                <div style={{ width: 44, height: 44, borderRadius: 10, background: 'rgba(56, 189, 248, 0.15)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <Icon name="send" size={22} color="#38bdf8" />
                </div>
                <div>
                  <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>Tổng Lời Mời / Đơn Hàng</div>
                  <div style={{ fontSize: 24, fontWeight: 800, color: '#fff' }}>{kpis.totalInvites} <span style={{ fontSize: 13, fontWeight: 400, color: 'var(--text-dim)' }}>đơn</span></div>
                </div>
              </div>
            </div>

            {/* TAB 1: TÁC VỤ & ĐƠN HÀNG (CORE OPERATIONS) */}
            {currentTab === 'ops' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
                
                {/* 2 KHỐI THAO TÁC SONG SONG TRÊN CÙNG */}
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(460px, 1fr))', gap: 20 }}>
                  
                  {/* KHỐI 1: NẠP COOKIE CANVA */}
                  <div style={{
                    background: 'var(--bg-surface)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 'var(--radius-lg)',
                    padding: 22,
                    boxShadow: 'var(--shadow-md)',
                    display: 'flex',
                    flexDirection: 'column',
                    justifyContent: 'space-between'
                  }}>
                    <div>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                          <span style={{
                            width: 26,
                            height: 26,
                            borderRadius: '50%',
                            background: 'var(--color-primary-light)',
                            color: 'var(--color-primary)',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'center',
                            fontWeight: 800,
                            fontSize: 13
                          }}>1</span>
                          <h2 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0 }}>
                            Nạp Cookie Canva & Quét Team
                          </h2>
                        </div>

                        <button
                          type="button"
                          onClick={() => setShowF12Guide(!showF12Guide)}
                          style={{
                            background: 'none',
                            border: 'none',
                            color: 'var(--text-muted)',
                            fontSize: 12,
                            cursor: 'pointer',
                            display: 'flex',
                            alignItems: 'center',
                            gap: 4
                          }}
                        >
                          <Icon name="info" size={14} />
                          <span>{showF12Guide ? 'Ẩn hướng dẫn' : 'Cách lấy Cookie'}</span>
                        </button>
                      </div>

                      <p style={{ fontSize: 12, color: 'var(--text-muted)', marginBottom: 16 }}>
                        Hệ thống tự động tách Brand ID từ Cookie, quét tổng số ghế tối đa và toàn bộ danh sách thành viên hiện có.
                      </p>

                      {/* HƯỚNG DẪN F12 THU GỌN */}
                      {showF12Guide && (
                        <div style={{
                          background: 'var(--bg-surface-subtle)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-md)',
                          padding: 12,
                          marginBottom: 16,
                          fontSize: 12,
                          color: 'var(--text-muted)',
                          lineHeight: 1.6
                        }}>
                          <div><strong>Bước 1:</strong> Mở Canva trên trình duyệt (tài khoản Chủ/Admin team).</div>
                          <div><strong>Bước 2:</strong> Bấm F12 → chọn tab <code>Network</code> → tải lại trang (F5).</div>
                          <div><strong>Bước 3:</strong> Bấm vào request bất kỳ của canva.com → copy dòng <code>Cookie</code> trong Headers rồi dán vào ô bên dưới.</div>
                        </div>
                      )}

                      <form onSubmit={handleImportCookie} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                        <div>
                          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                            Mã Brand ID (Tùy chọn — để trống sẽ tự động lấy từ Cookie):
                          </label>
                          <input
                            type="text"
                            value={brandIdInput}
                            onChange={(e) => setBrandIdInput(e.target.value)}
                            placeholder="VD: BAHYANr--xI hoặc để trống"
                            style={{
                              width: '100%',
                              background: 'var(--bg-surface-subtle)',
                              border: '1px solid var(--color-border)',
                              borderRadius: 'var(--radius-sm)',
                              padding: '8px 12px',
                              color: '#fff',
                              fontSize: 13,
                              fontFamily: 'JetBrains Mono',
                              outline: 'none'
                            }}
                          />
                        </div>

                        <div>
                          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                            Raw Cookie (Dán nguyên chuỗi Cookie từ F12 vào đây):
                          </label>
                          <textarea
                            rows="5"
                            value={cookieInput}
                            onChange={(e) => setCookieInput(e.target.value)}
                            placeholder="CAZ=...; __cuid=...; CB=...;"
                            style={{
                              width: '100%',
                              background: 'var(--bg-surface-subtle)',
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
                            padding: '11px',
                            fontSize: 13,
                            fontWeight: 700,
                            cursor: cookieLoading ? 'not-allowed' : 'pointer',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'center',
                            gap: 8,
                            marginTop: 4
                          }}
                        >
                          <Icon name="shield" size={16} />
                          <span>{cookieLoading ? 'Đang phân tích Cookie & Quét Team...' : 'Nạp Cookie & Quét Team Ngay'}</span>
                        </button>
                      </form>
                    </div>

                    {/* BANNER KẾT QUẢ NẠP */}
                    {cookieResult && (
                      <div style={{
                        marginTop: 14,
                        padding: '10px 14px',
                        borderRadius: 'var(--radius-sm)',
                        fontSize: 12,
                        fontWeight: 600,
                        background: cookieResult.success ? 'var(--color-success-light)' : 'var(--color-danger-light)',
                        color: cookieResult.success ? 'var(--color-success)' : 'var(--color-danger)',
                        border: `1px solid ${cookieResult.success ? 'var(--color-success)' : 'var(--color-danger)'}40`
                      }}>
                        {cookieResult.message}
                      </div>
                    )}
                  </div>

                  {/* KHỐI 2: GỬI LỜI MỜI CANVA (TẠO ĐƠN HÀNG) */}
                  <div style={{
                    background: 'var(--bg-surface)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 'var(--radius-lg)',
                    padding: 22,
                    boxShadow: 'var(--shadow-md)',
                    display: 'flex',
                    flexDirection: 'column',
                    justifyContent: 'space-between'
                  }}>
                    <div>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                          <span style={{
                            width: 26,
                            height: 26,
                            borderRadius: '50%',
                            background: 'var(--color-success-light)',
                            color: 'var(--color-success)',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'center',
                            fontWeight: 800,
                            fontSize: 13
                          }}>2</span>
                          <h2 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0 }}>
                            Gửi Lời Mời Canva (Tạo Đơn Hàng)
                          </h2>
                        </div>

                        <button
                          type="button"
                          onClick={() => setOrderCode(generateOrderCode())}
                          style={{
                            background: 'none',
                            border: 'none',
                            color: 'var(--text-muted)',
                            fontSize: 12,
                            cursor: 'pointer',
                            display: 'flex',
                            alignItems: 'center',
                            gap: 4
                          }}
                        >
                          <Icon name="refresh" size={12} />
                          <span>Tạo mã mới</span>
                        </button>
                      </div>

                      <p style={{ fontSize: 12, color: 'var(--text-muted)', marginBottom: 16 }}>
                        Tiếp nhận đơn khách, tự động gán vào Team còn ghế trống và kích hoạt hệ thống gửi lời mời Canva ngay lập tức.
                      </p>

                      <form onSubmit={handleSendInvite} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                        <div>
                          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                            Mã đơn hàng (Order Code):
                          </label>
                          <input
                            type="text"
                            value={orderCode}
                            onChange={(e) => setOrderCode(e.target.value)}
                            placeholder="VD: DH_TEST_01"
                            style={{
                              width: '100%',
                              background: 'var(--bg-surface-subtle)',
                              border: '1px solid var(--color-border)',
                              borderRadius: 'var(--radius-sm)',
                              padding: '8px 12px',
                              color: '#fff',
                              fontSize: 13,
                              fontFamily: 'JetBrains Mono',
                              outline: 'none'
                            }}
                          />
                        </div>

                        <div>
                          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                            Email tài khoản Canva của khách hàng:
                          </label>
                          <input
                            type="email"
                            required
                            value={customerEmail}
                            onChange={(e) => setCustomerEmail(e.target.value)}
                            placeholder="VD: khachhang99@gmail.com"
                            style={{
                              width: '100%',
                              background: 'var(--bg-surface-subtle)',
                              border: '1px solid var(--color-border)',
                              borderRadius: 'var(--radius-sm)',
                              padding: '10px 12px',
                              color: '#fff',
                              fontSize: 13,
                              outline: 'none'
                            }}
                          />
                        </div>

                        <div style={{ display: 'flex', gap: 12 }}>
                          <div style={{ flex: 1 }}>
                            <label style={{ display: 'block', fontSize: 11, color: 'var(--text-dim)', marginBottom: 4 }}>
                              Pool chỉ định:
                            </label>
                            <input
                              type="text"
                              disabled
                              value="canva_default (Tự động)"
                              style={{
                                width: '100%',
                                background: 'rgba(0,0,0,0.2)',
                                border: '1px solid var(--color-border)',
                                borderRadius: 'var(--radius-sm)',
                                padding: '6px 10px',
                                color: 'var(--text-dim)',
                                fontSize: 12
                              }}
                            />
                          </div>

                          <div style={{ width: 100 }}>
                            <label style={{ display: 'block', fontSize: 11, color: 'var(--text-dim)', marginBottom: 4 }}>
                              Lần thử:
                            </label>
                            <input
                              type="number"
                              disabled
                              value="1"
                              style={{
                                width: '100%',
                                background: 'rgba(0,0,0,0.2)',
                                border: '1px solid var(--color-border)',
                                borderRadius: 'var(--radius-sm)',
                                padding: '6px 10px',
                                color: 'var(--text-dim)',
                                fontSize: 12,
                                textAlign: 'center'
                              }}
                            />
                          </div>
                        </div>

                        <button
                          type="submit"
                          disabled={inviteLoading}
                          style={{
                            background: 'var(--color-success)',
                            color: '#fff',
                            border: 'none',
                            borderRadius: 'var(--radius-sm)',
                            padding: '11px',
                            fontSize: 13,
                            fontWeight: 700,
                            cursor: inviteLoading ? 'not-allowed' : 'pointer',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'center',
                            gap: 8,
                            marginTop: 4
                          }}
                        >
                          <Icon name="send" size={16} />
                          <span>{inviteLoading ? 'Đang giữ ghế & Gửi thư mời Canva...' : 'Gửi Lời Mời Canva Ngay'}</span>
                        </button>
                      </form>
                    </div>

                    {/* BANNER KẾT QUẢ GỬI */}
                    {inviteResult && (
                      <div style={{
                        marginTop: 14,
                        padding: '10px 14px',
                        borderRadius: 'var(--radius-sm)',
                        fontSize: 12,
                        fontWeight: 600,
                        background: inviteResult.success ? 'var(--color-success-light)' : 'var(--color-danger-light)',
                        color: inviteResult.success ? 'var(--color-success)' : 'var(--color-danger)',
                        border: `1px solid ${inviteResult.success ? 'var(--color-success)' : 'var(--color-danger)'}40`
                      }}>
                        {inviteResult.message}
                      </div>
                    )}
                  </div>

                </div>

                {/* KHỐI 3: QUẢN LÝ ĐƠN HÀNG & TRẠNG THÁI LỜI MỜI */}
                <div style={{
                  background: 'var(--bg-surface)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 'var(--radius-lg)',
                  padding: 22,
                  boxShadow: 'var(--shadow-md)'
                }}>
                  <div style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    gap: 12,
                    marginBottom: 16
                  }}>
                    <div>
                      <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0 }}>
                        Quản Lý Đơn Hàng & Khách Mua (Invites)
                      </h3>
                      <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '2px 0 0' }}>
                        Theo dõi trạng thái khách đã nhận được thư mời hay đã tham gia vào Team thành công
                      </p>
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                      <div style={{ position: 'relative', width: 280 }}>
                        <span style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)', color: 'var(--text-dim)' }}>
                          <Icon name="search" size={14} />
                        </span>
                        <input
                          type="text"
                          value={inviteSearch}
                          onChange={(e) => setInviteSearch(e.target.value)}
                          placeholder="Tìm theo mã đơn hoặc email..."
                          style={{
                            width: '100%',
                            background: 'var(--bg-surface-subtle)',
                            border: '1px solid var(--color-border)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '7px 10px 7px 32px',
                            color: '#fff',
                            fontSize: 12,
                            outline: 'none'
                          }}
                        />
                      </div>

                      <select
                        value={statusFilter}
                        onChange={(e) => setStatusFilter(e.target.value)}
                        style={{
                          background: 'var(--bg-surface-subtle)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-sm)',
                          padding: '7px 12px',
                          color: '#fff',
                          fontSize: 12,
                          outline: 'none',
                          cursor: 'pointer'
                        }}
                      >
                        <option value="ALL">Tất cả trạng thái</option>
                        <option value="invited">Đã gửi thư (invited)</option>
                        <option value="joined">Đã tham gia (joined)</option>
                        <option value="failed">Lỗi (failed)</option>
                      </select>
                    </div>
                  </div>

                  {/* BẢNG ĐƠN HÀNG */}
                  <div style={{ overflowX: 'auto', border: '1px solid var(--color-border)', borderRadius: 'var(--radius-sm)' }}>
                    <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 13 }}>
                      <thead>
                        <tr style={{ background: 'var(--bg-surface-subtle)', borderBottom: '1px solid var(--color-border)', color: 'var(--text-dim)', fontSize: 11 }}>
                          <th style={{ padding: '10px 14px' }}>MÃ ĐƠN HÀNG</th>
                          <th style={{ padding: '10px 14px' }}>EMAIL KHÁCH HÀNG</th>
                          <th style={{ padding: '10px 14px' }}>PHÂN BỔ TEAM</th>
                          <th style={{ padding: '10px 14px' }}>TRẠNG THÁI</th>
                          <th style={{ padding: '10px 14px' }}>LẦN THỬ</th>
                          <th style={{ padding: '10px 14px', textAlign: 'right' }}>THAO TÁC</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredInvites.length === 0 ? (
                          <tr>
                            <td colSpan="6" style={{ padding: 32, textAlign: 'center', color: 'var(--text-dim)' }}>
                              Chưa có đơn hàng nào khớp với tìm kiếm.
                            </td>
                          </tr>
                        ) : (
                          filteredInvites.map(inv => {
                            const isJoined = inv.status === 'joined';
                            return (
                              <tr key={inv.id} style={{ borderBottom: '1px solid var(--color-border)' }}>
                                <td style={{ padding: '12px 14px', fontWeight: 600, fontFamily: 'JetBrains Mono', color: '#fff' }}>
                                  {inv.order_code}
                                </td>
                                <td style={{ padding: '12px 14px', color: 'var(--text-main)', fontFamily: 'JetBrains Mono', fontSize: 12 }}>
                                  {inv.email_masked}
                                </td>
                                <td style={{ padding: '12px 14px', color: 'var(--text-muted)' }}>
                                  Team #{inv.team_id || 'Auto'} ({inv.pool})
                                </td>
                                <td style={{ padding: '12px 14px' }}>
                                  <span style={{
                                    fontSize: 11,
                                    fontWeight: 700,
                                    padding: '3px 8px',
                                    borderRadius: 12,
                                    background: isJoined ? 'var(--color-success-light)' : inv.status === 'invited' ? 'var(--color-primary-light)' : 'var(--color-danger-light)',
                                    color: isJoined ? 'var(--color-success)' : inv.status === 'invited' ? 'var(--color-primary)' : 'var(--color-danger)'
                                  }}>
                                    {isJoined ? 'ĐÃ VÀO (JOINED)' : inv.status === 'invited' ? 'ĐÃ GỬI THƯ (INVITED)' : inv.status.toUpperCase()}
                                  </span>
                                </td>
                                <td style={{ padding: '12px 14px', color: 'var(--text-dim)', fontSize: 12 }}>
                                  {inv.attempt}/3
                                </td>
                                <td style={{ padding: '12px 14px', textAlign: 'right' }}>
                                  {!isJoined && (
                                    <button
                                      onClick={() => handleResolveOrder(inv.order_code)}
                                      style={{
                                        background: 'var(--color-success-light)',
                                        color: 'var(--color-success)',
                                        border: '1px solid rgba(16, 185, 129, 0.3)',
                                        padding: '4px 10px',
                                        borderRadius: 'var(--radius-sm)',
                                        fontSize: 11,
                                        fontWeight: 600,
                                        cursor: 'pointer',
                                        marginRight: 6
                                      }}
                                    >
                                      ✓ Xác nhận Đã vào
                                    </button>
                                  )}
                                  <button
                                    onClick={() => handleReinvite(inv.order_code)}
                                    style={{
                                      background: 'var(--bg-surface-elevated)',
                                      color: 'var(--text-muted)',
                                      border: '1px solid var(--color-border)',
                                      padding: '4px 10px',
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

              </div>
            )}

            {/* TAB 2: QUẢN LÝ CÁC TEAM CANVA (TEAMS HUB) */}
            {currentTab === 'teams' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                  <div>
                    <h2 style={{ fontSize: 18, fontWeight: 700, color: '#fff', margin: 0 }}>Danh Sách Các Team Đang Chạy</h2>
                    <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '4px 0 0' }}>Theo dõi sức chứa, tỷ lệ lấp đầy ghế và quản lý thành viên từng team</p>
                  </div>

                  <button
                    onClick={() => setCurrentTab('ops')}
                    style={{
                      background: 'var(--color-primary)',
                      color: '#fff',
                      border: 'none',
                      padding: '8px 16px',
                      borderRadius: 'var(--radius-sm)',
                      fontSize: 12,
                      fontWeight: 600,
                      cursor: 'pointer'
                    }}
                  >
                    + Nạp thêm Team mới
                  </button>
                </div>

                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(340px, 1fr))', gap: 16 }}>
                  {teams.map(t => {
                    const used = (t.capacity_detected || 0) - (t.free_seats || 0);
                    const pct = t.capacity_detected > 0 ? Math.round((used / t.capacity_detected) * 100) : 0;
                    return (
                      <div
                        key={t.id}
                        style={{
                          background: 'var(--bg-surface)',
                          border: t.ops_paused ? '1px solid var(--color-danger)' : '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-lg)',
                          padding: 18,
                          display: 'flex',
                          flexDirection: 'column',
                          justifyContent: 'space-between',
                          gap: 14,
                          boxShadow: 'var(--shadow-md)'
                        }}
                      >
                        <div>
                          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
                            <div>
                              <h3 style={{ fontSize: 15, fontWeight: 700, color: '#fff', margin: 0 }}>{t.team_name}</h3>
                              <div style={{ fontSize: 11, color: 'var(--text-dim)', fontFamily: 'JetBrains Mono', marginTop: 2 }}>
                                Brand: {t.external_team_id || 'Chưa nhận diện'}
                              </div>
                            </div>
                            <span style={{
                              fontSize: 10,
                              fontWeight: 700,
                              padding: '2px 8px',
                              borderRadius: 12,
                              background: t.ops_paused ? 'var(--color-danger-light)' : 'var(--color-success-light)',
                              color: t.ops_paused ? 'var(--color-danger)' : 'var(--color-success)'
                            }}>
                              {t.ops_paused ? 'ĐANG TẠM DỪNG' : 'ĐANG HOẠT ĐỘNG'}
                            </span>
                          </div>

                          {/* Progress */}
                          <div style={{ marginTop: 14 }}>
                            <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>
                              <span>Tỷ lệ lấp đầy ({pct}%)</span>
                              <span><strong>{used}</strong> / {t.capacity_detected} ghế</span>
                            </div>
                            <div style={{ width: '100%', height: 6, background: 'rgba(255,255,255,0.08)', borderRadius: 3, overflow: 'hidden' }}>
                              <div style={{ width: `${pct}%`, height: '100%', background: pct > 85 ? 'var(--color-danger)' : 'var(--color-success)' }}></div>
                            </div>
                          </div>

                          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12, marginTop: 12 }}>
                            <span style={{ color: 'var(--text-dim)' }}>Pool: {t.pool}</span>
                            <span style={{ color: 'var(--color-success)', fontWeight: 700 }}>Còn trống {t.free_seats} ghế</span>
                          </div>
                        </div>

                        {/* Actions */}
                        <div style={{ display: 'flex', gap: 8, paddingTop: 12, borderTop: '1px solid var(--color-border)' }}>
                          <button
                            onClick={() => openRoster(t)}
                            style={{
                              flex: 1,
                              background: 'var(--color-primary-light)',
                              color: '#818cf8',
                              border: '1px solid rgba(99, 102, 241, 0.3)',
                              padding: '7px 10px',
                              borderRadius: 'var(--radius-sm)',
                              fontSize: 12,
                              fontWeight: 600,
                              cursor: 'pointer'
                            }}
                          >
                            Xem Member
                          </button>

                          <button
                            onClick={async () => {
                              addToast('Đang quét lại thành viên từ Canva...', 'info');
                              const r = await fetch(`/admin/teams/${t.id}/scan`, { method: 'POST' }).then(res => res.json());
                              if (r.status === 'ok') {
                                addToast(`Quét xong! Còn trống ${r.free_seats} ghế`, 'success');
                                loadData(true);
                              }
                            }}
                            style={{
                              background: 'var(--bg-surface-elevated)',
                              color: 'var(--text-muted)',
                              border: '1px solid var(--color-border)',
                              padding: '7px 10px',
                              borderRadius: 'var(--radius-sm)',
                              fontSize: 12,
                              cursor: 'pointer'
                            }}
                          >
                            Quét lại
                          </button>

                          <button
                            onClick={async () => {
                              const next = !t.ops_paused;
                              await fetch(`/admin/teams/${t.id}/ops-pause`, {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({ ops_paused: next, reason: 'Chỉnh thủ công' })
                              });
                              addToast(next ? 'Đã tạm dừng nhận đơn cho Team này' : 'Đã mở lại Team', 'info');
                              loadData(true);
                            }}
                            style={{
                              background: t.ops_paused ? 'var(--color-success-light)' : 'var(--color-danger-light)',
                              color: t.ops_paused ? 'var(--color-success)' : 'var(--color-danger)',
                              border: 'none',
                              padding: '7px 10px',
                              borderRadius: 'var(--radius-sm)',
                              fontSize: 12,
                              cursor: 'pointer'
                            }}
                          >
                            {t.ops_paused ? 'Mở lại' : 'Tạm dừng'}
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {/* TAB 3: BOT TELEGRAM */}
            {currentTab === 'telegram' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
                <div style={{
                  background: 'var(--bg-surface)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 'var(--radius-lg)',
                  padding: 22,
                  boxShadow: 'var(--shadow-md)',
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center'
                }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
                    <div style={{ width: 44, height: 44, borderRadius: 10, background: teleStatus.running ? 'var(--color-success-light)' : 'var(--color-danger-light)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                      <Icon name="telegram" size={24} color={teleStatus.running ? 'var(--color-success)' : 'var(--color-danger)'} />
                    </div>
                    <div>
                      <h2 style={{ fontSize: 16, fontWeight: 700, color: '#fff', margin: 0 }}>
                        Trạng Thái Hoạt Động Bot Telegram
                      </h2>
                      <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                        {teleStatus.running ? `@${teleStatus.username} đang chạy • Đã xử lý: ${teleStatus.updates_processed} tin nhắn` : 'Bot hiện đang tắt. Nhập token và bấm Khởi động để kích hoạt.'}
                      </div>
                    </div>
                  </div>

                  <div style={{ display: 'flex', gap: 10 }}>
                    {teleStatus.running ? (
                      <button
                        onClick={async () => {
                          await fetch('/admin/telegram/stop', { method: 'POST' });
                          addToast('Đã dừng Bot Telegram', 'info');
                          loadTelegram();
                        }}
                        style={{
                          background: 'var(--color-danger-light)',
                          color: 'var(--color-danger)',
                          border: '1px solid var(--color-danger)',
                          padding: '8px 16px',
                          borderRadius: 'var(--radius-sm)',
                          fontSize: 13,
                          fontWeight: 600,
                          cursor: 'pointer'
                        }}
                      >
                        Dừng Bot
                      </button>
                    ) : (
                      <button
                        onClick={async () => {
                          const res = await fetch('/admin/telegram/start', { method: 'POST' }).then(r => r.json());
                          if (res.status === 'ok') {
                            addToast(`Đã khởi động Bot: @${res.bot.username}`, 'success');
                            loadTelegram();
                          } else {
                            addToast('Lỗi: ' + res.error, 'error');
                          }
                        }}
                        style={{
                          background: 'var(--color-success)',
                          color: '#fff',
                          border: 'none',
                          padding: '8px 16px',
                          borderRadius: 'var(--radius-sm)',
                          fontSize: 13,
                          fontWeight: 600,
                          cursor: 'pointer'
                        }}
                      >
                        Khởi Động Bot
                      </button>
                    )}
                  </div>
                </div>

                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(420px, 1fr))', gap: 20 }}>
                  {/* FORM CẤU HÌNH BOT */}
                  <div style={{
                    background: 'var(--bg-surface)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 'var(--radius-lg)',
                    padding: 22,
                    boxShadow: 'var(--shadow-md)',
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 14
                  }}>
                    <h3 style={{ fontSize: 15, fontWeight: 700, color: '#fff', margin: 0 }}>Cấu Hình Token & Quản Trị Viên</h3>

                    <div>
                      <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                        Bot Token (tạo từ @BotFather trên Telegram):
                      </label>
                      <div style={{ position: 'relative' }}>
                        <input
                          type={showToken ? 'text' : 'password'}
                          value={teleConfig.bot_token}
                          onChange={(e) => setTeleConfig(prev => ({ ...prev, bot_token: e.target.value }))}
                          placeholder="VD: 123456789:ABCdefGHIjkl..."
                          style={{
                            width: '100%',
                            background: 'var(--bg-surface-subtle)',
                            border: '1px solid var(--color-border)',
                            borderRadius: 'var(--radius-sm)',
                            padding: '8px 36px 8px 12px',
                            color: '#fff',
                            fontSize: 13,
                            fontFamily: 'JetBrains Mono',
                            outline: 'none'
                          }}
                        />
                        <button
                          type="button"
                          onClick={() => setShowToken(!showToken)}
                          style={{ position: 'absolute', right: 8, top: '50%', transform: 'translateY(-50%)', background: 'none', border: 'none', color: 'var(--text-dim)', cursor: 'pointer' }}
                        >
                          <Icon name={showToken ? 'eyeOff' : 'eye'} size={16} />
                        </button>
                      </div>
                    </div>

                    <div>
                      <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 4 }}>
                        Admin Telegram Chat IDs (phân cách bằng dấu phẩy):
                      </label>
                      <input
                        type="text"
                        value={teleConfig.admin_ids}
                        onChange={(e) => setTeleConfig(prev => ({ ...prev, admin_ids: e.target.value }))}
                        placeholder="VD: 123456789, 987654321"
                        style={{
                          width: '100%',
                          background: 'var(--bg-surface-subtle)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-sm)',
                          padding: '8px 12px',
                          color: '#fff',
                          fontSize: 13,
                          fontFamily: 'JetBrains Mono',
                          outline: 'none'
                        }}
                      />
                    </div>

                    <div style={{ display: 'flex', gap: 10, marginTop: 6 }}>
                      <button
                        type="button"
                        onClick={async () => {
                          if (!teleConfig.bot_token.trim()) return addToast('Vui lòng nhập Token!', 'error');
                          const res = await fetch('/admin/telegram/test', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ token: teleConfig.bot_token.trim() })
                          }).then(r => r.json());
                          if (res.success) {
                            addToast(`Kết nối OK: @${res.bot.username}`, 'success');
                          } else {
                            addToast('Lỗi: ' + res.error, 'error');
                          }
                        }}
                        style={{
                          flex: 1,
                          background: 'var(--bg-surface-elevated)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-sm)',
                          padding: '9px',
                          color: '#fff',
                          fontSize: 12,
                          fontWeight: 600,
                          cursor: 'pointer'
                        }}
                      >
                        Kiểm Tra Token (getMe)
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
                          borderRadius: 'var(--radius-sm)',
                          padding: '9px',
                          color: '#fff',
                          fontSize: 12,
                          fontWeight: 600,
                          cursor: 'pointer'
                        }}
                      >
                        Lưu Cấu Hình
                      </button>
                    </div>
                  </div>

                  {/* NHẬT KÝ BOT LIVE */}
                  <div style={{
                    background: '#04070d',
                    border: '1px solid var(--color-border)',
                    borderRadius: 'var(--radius-lg)',
                    padding: 18,
                    display: 'flex',
                    flexDirection: 'column',
                    height: 300
                  }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10, borderBottom: '1px solid rgba(255,255,255,0.06)', paddingBottom: 6 }}>
                      <span style={{ fontSize: 12, fontWeight: 700, color: 'var(--text-dim)' }}>NHẬT KÝ HOẠT ĐỘNG BOT (CONSOLE)</span>
                      <button onClick={loadTelegram} style={{ background: 'none', border: 'none', color: 'var(--text-muted)', fontSize: 11, cursor: 'pointer' }}>Làm mới</button>
                    </div>

                    <div style={{ flex: 1, overflowY: 'auto', fontFamily: 'JetBrains Mono', fontSize: 12, lineHeight: 1.6 }}>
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
              </div>
            )}

            {/* TAB 4: KẾT NỐI API */}
            {currentTab === 'api' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
                <div style={{
                  background: 'var(--bg-surface)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 'var(--radius-lg)',
                  padding: 22,
                  boxShadow: 'var(--shadow-md)',
                  display: 'grid',
                  gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))',
                  gap: 20
                }}>
                  <div>
                    <div style={{ fontSize: 11, color: 'var(--text-dim)', fontWeight: 600 }}>API BASE URL (PORT 8080)</div>
                    <div style={{ fontSize: 15, fontWeight: 700, color: '#fff', fontFamily: 'JetBrains Mono', marginTop: 4 }}>
                      {window.location.origin.replace(':8081', ':8080')}/v1
                    </div>
                  </div>

                  <div>
                    <div style={{ fontSize: 11, color: 'var(--text-dim)', fontWeight: 600 }}>SECRET KEY (HEADER X-API-Key)</div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 4 }}>
                      <span style={{ fontSize: 13, fontFamily: 'JetBrains Mono', color: '#818cf8' }}>
                        {configSummary ? configSummary.secret_key.slice(0, 20) : '6cd0cfb00a79bb6...'}...
                      </span>
                      <button
                        onClick={() => {
                          const s = configSummary ? configSummary.secret_key : '';
                          navigator.clipboard.writeText(s);
                          addToast('Đã copy API Key!', 'success');
                        }}
                        style={{
                          background: 'var(--bg-surface-elevated)',
                          border: '1px solid var(--color-border)',
                          borderRadius: 'var(--radius-sm)',
                          padding: '4px 8px',
                          color: 'var(--text-muted)',
                          cursor: 'pointer'
                        }}
                      >
                        <Icon name="copy" size={14} />
                      </button>
                    </div>
                  </div>
                </div>

                <div style={{
                  background: 'var(--bg-surface)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 'var(--radius-lg)',
                  padding: 22,
                  boxShadow: 'var(--shadow-md)'
                }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14 }}>
                    <h3 style={{ fontSize: 15, fontWeight: 700, color: '#fff', margin: 0 }}>Lệnh cURL Mẫu Để Tích Hợp Web Bán Hàng</h3>
                    <a href="/docs" target="_blank" rel="noreferrer" style={{ fontSize: 12, color: 'var(--color-primary)', fontWeight: 600 }}>
                      Mở Swagger Docs API →
                    </a>
                  </div>

                  <pre style={{
                    background: '#04070d',
                    border: '1px solid var(--color-border)',
                    borderRadius: 'var(--radius-sm)',
                    padding: 16,
                    color: '#38bdf8',
                    fontSize: 12,
                    overflowX: 'auto',
                    lineHeight: 1.6
                  }}>
{`# 1. Gửi Lời Mời Canva Cho Khách:
curl -X POST "${window.location.origin.replace(':8081', ':8080')}/v1/invites" \\
  -H "X-API-Key: ${configSummary ? configSummary.secret_key : 'YOUR_SECRET_KEY'}" \\
  -H "Content-Type: application/json" \\
  -d '{
    "order_code": "DH_1001",
    "email": "khachhang@gmail.com",
    "pool": "canva_default"
  }'

# 2. Kiểm Tra Tồn Kho Ghế:
curl -X GET "${window.location.origin.replace(':8081', ':8080')}/v1/stock/canva_default" \\
  -H "X-API-Key: ${configSummary ? configSummary.secret_key : 'YOUR_SECRET_KEY'}"`}
                  </pre>
                </div>
              </div>
            )}

          </main>

          {/* MODAL XEM ROSTER THÀNH VIÊN */}
          {rosterModal.open && (
            <div
              style={{
                position: 'fixed',
                inset: 0,
                background: 'rgba(0,0,0,0.75)',
                backdropFilter: 'blur(6px)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                zIndex: 1000,
                padding: 20
              }}
              onClick={() => setRosterModal(prev => ({ ...prev, open: false }))}
            >
              <div
                style={{
                  width: '100%',
                  maxWidth: 780,
                  background: 'var(--bg-surface)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 'var(--radius-lg)',
                  boxShadow: 'var(--shadow-lg)',
                  display: 'flex',
                  flexDirection: 'column',
                  maxHeight: '80vh',
                  overflow: 'hidden'
                }}
                onClick={(e) => e.stopPropagation()}
              >
                <div style={{
                  padding: '16px 20px',
                  borderBottom: '1px solid var(--color-border)',
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center'
                }}>
                  <div>
                    <h3 style={{ fontSize: 16, fontWeight: 700, margin: 0, color: '#fff' }}>
                      Danh Sách Thành Viên — {rosterModal.team ? rosterModal.team.team_name : 'Canva Team'}
                    </h3>
                    <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                      Tổng: {rosterModal.members.length} người • Còn trống: {rosterModal.team ? rosterModal.team.free_seats : 0} ghế
                    </div>
                  </div>

                  <button
                    onClick={() => setRosterModal(prev => ({ ...prev, open: false }))}
                    style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer' }}
                  >
                    <Icon name="x" size={20} />
                  </button>
                </div>

                <div style={{ flex: 1, overflowY: 'auto', padding: '12px 20px' }}>
                  {rosterModal.loading ? (
                    <div style={{ padding: 32, textAlign: 'center', color: 'var(--text-dim)' }}>Đang tải danh sách...</div>
                  ) : rosterModal.members.length === 0 ? (
                    <div style={{ padding: 32, textAlign: 'center', color: 'var(--text-dim)' }}>Team chưa có thành viên nào.</div>
                  ) : (
                    <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 13 }}>
                      <thead>
                        <tr style={{ borderBottom: '1px solid var(--color-border)', color: 'var(--text-dim)', fontSize: 11 }}>
                          <th style={{ padding: '8px' }}>TÊN</th>
                          <th style={{ padding: '8px' }}>EMAIL</th>
                          <th style={{ padding: '8px' }}>VAI TRÒ</th>
                          <th style={{ padding: '8px', textAlign: 'right' }}>THAO TÁC</th>
                        </tr>
                      </thead>
                      <tbody>
                        {rosterModal.members.map((m, idx) => {
                          const isOwner = m.role === 'OWNER' || m.role === 'ADMIN';
                          return (
                            <tr key={idx} style={{ borderBottom: '1px solid rgba(255,255,255,0.04)' }}>
                              <td style={{ padding: '10px 8px', fontWeight: 600, color: '#fff' }}>{m.display_name || m.user_id || 'Member'}</td>
                              <td style={{ padding: '10px 8px', color: 'var(--text-muted)', fontFamily: 'JetBrains Mono', fontSize: 12 }}>{m.email}</td>
                              <td style={{ padding: '10px 8px' }}>
                                <span style={{
                                  fontSize: 10,
                                  fontWeight: 700,
                                  padding: '2px 6px',
                                  borderRadius: 4,
                                  background: isOwner ? 'var(--color-primary-light)' : 'rgba(255,255,255,0.06)',
                                  color: isOwner ? '#818cf8' : 'var(--text-dim)'
                                }}>
                                  {m.role || 'MEMBER'}
                                </span>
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
                                      cursor: 'pointer',
                                      fontWeight: 600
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

    const container = document.getElementById('root');
    const root = ReactDOM.createRoot(container);
    root.render(<CanvaAdminApp />);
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
