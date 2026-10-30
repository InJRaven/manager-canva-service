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
  <title>VHPS Canva Multi-Team — Quản Trị Hệ Thống Pro Max</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  
  <!-- React 18 & Babel Standalone -->
  <script src="https://unpkg.com/react@18/umd/react.production.min.js" crossorigin></script>
  <script src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js" crossorigin></script>
  <script src="https://unpkg.com/@babel/standalone/babel.min.js"></script>

  <style>
    :root {
      --bg-space: #070b14;
      --bg-gradient: radial-gradient(circle at 15% 15%, rgba(99, 102, 241, 0.12) 0%, transparent 40%),
                     radial-gradient(circle at 85% 10%, rgba(56, 189, 248, 0.10) 0%, transparent 40%),
                     radial-gradient(circle at 50% 90%, rgba(16, 185, 129, 0.08) 0%, transparent 50%),
                     #070b14;
      
      --color-primary: #6366f1;
      --color-primary-hover: #4f46e5;
      --color-secondary: #818cf8;
      --color-accent: #10b981;
      --color-accent-hover: #059669;
      --color-destructive: #ef4444;
      --color-destructive-hover: #dc2626;
      --color-warning: #f59e0b;
      
      --color-card: rgba(17, 24, 39, 0.75);
      --color-card-subtle: rgba(15, 23, 42, 0.55);
      --color-border: rgba(255, 255, 255, 0.08);
      --color-border-bright: rgba(255, 255, 255, 0.16);
      --color-border-active: rgba(99, 102, 241, 0.5);
      
      --text-main: #f8fafc;
      --text-muted: #94a3b8;
      --text-dim: #64748b;
      
      --space-xs: 4px;
      --space-sm: 8px;
      --space-md: 12px;
      --space-lg: 16px;
      --space-xl: 24px;
      --space-2xl: 32px;
      
      --shadow-sm: 0 2px 8px rgba(0, 0, 0, 0.4);
      --shadow-md: 0 12px 28px -8px rgba(0, 0, 0, 0.6), 0 0 16px rgba(99, 102, 241, 0.06);
      --shadow-lg: 0 20px 40px -10px rgba(0, 0, 0, 0.75), 0 0 24px rgba(99, 102, 241, 0.15);
      --shadow-modal: 0 32px 64px -12px rgba(0, 0, 0, 0.85), 0 0 40px rgba(99, 102, 241, 0.2);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    
    body {
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      background: var(--bg-space);
      background-image: var(--bg-gradient);
      background-attachment: fixed;
      color: var(--text-main);
      min-height: 100vh;
      display: flex;
      font-size: 14px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }

    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        animation-duration: 0.01ms !important;
        animation-iteration-count: 1 !important;
        transition-duration: 0.01ms !important;
        scroll-behavior: auto !important;
      }
    }

    a { color: var(--color-secondary); text-decoration: none; cursor: pointer; }
    a:hover { text-decoration: underline; }
    
    code, pre {
      font-family: 'JetBrains Mono', Consolas, monospace;
    }

    /* Scrollbar */
    ::-webkit-scrollbar { width: 7px; height: 7px; }
    ::-webkit-scrollbar-track { background: rgba(0, 0, 0, 0.2); }
    ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.15); border-radius: 4px; }
    ::-webkit-scrollbar-thumb:hover { background: rgba(255, 255, 255, 0.28); }

    /* Accessibility focus ring */
    :focus-visible {
      outline: 2px solid var(--color-primary);
      outline-offset: 2px;
    }
  </style>
</head>
<body>
  <div id="root" style="width: 100%; display: flex; min-height: 100vh;"></div>

  <script type="text/babel">
    const { useState, useEffect, useMemo, useCallback, useRef } = React;

    // --- Lucide/Heroicon Style SVG Icons ---
    const Icon = ({ name, size = 18, color = "currentColor", className = "" }) => {
      const icons = {
        dashboard: <path d="M3 3h7v9H3V3zm11 0h7v5h-7V3zm0 9h7v9h-7v-9zM3 16h7v5H3v-5z" />,
        teams: <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zm14 10v-2a4 4 0 0 0-3-3.87m-4-12a4 4 0 0 1 0 7.75" />,
        import: <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4m4-5l5 5l5-5m-5 5V3" />,
        invites: <path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z M22 6l-10 7L2 6" />,
        telegram: <path d="M22 2L11 13M22 2l-7 20-4-9-9-4 20-7z" />,
        api: <path d="M16 18l6-6-6-6M8 6l-6 6 6 6" />,
        refresh: <path d="M23 4v6h-6M1 20v-6h6M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15" />,
        check: <path d="M20 6L9 17l-5-5" />,
        alert: <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0zM12 9v4M12 17h.01" />,
        x: <path d="M18 6L6 18M6 6l12 12" />,
        search: <circle cx="11" cy="11" r="8" /><path d="M21 21l-4.35-4.35" />,
        users: <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2M9 7a4 4 0 1 0 0-8 4 4 0 0 0 0 8z" />,
        userMinus: <path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM23 11h-6" />,
        pause: <rect x="6" y="4" width="4" height="16" /><rect x="14" y="4" width="4" height="16" />,
        play: <polygon points="5 3 19 12 5 21 5 3" />,
        copy: <rect x="9" y="9" width="13" height="13" rx="2" ry="2" /><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />,
        external: <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6M15 3h6v6M10 14L21 3" />,
        eye: <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" />,
        eyeOff: <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24" /><line x1="1" y1="1" x2="23" y2="23" />,
        shield: <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />,
        database: <ellipse cx="12" cy="5" rx="9" ry="3" /><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3" /><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5" />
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
          {icons[name] || <circle cx="12" cy="12" r="10" />}
        </svg>
      );
    };

    // --- Toast Notifications ---
    const Toast = ({ toasts, onDismiss }) => (
      <div style={{
        position: 'fixed',
        bottom: 24,
        right: 24,
        zIndex: 9999,
        display: 'flex',
        flexDirection: 'column',
        gap: 10,
        maxWidth: 420
      }}>
        {toasts.map(t => {
          const bg = t.type === 'error' ? 'rgba(239, 68, 68, 0.95)' : 
                     t.type === 'success' ? 'rgba(16, 185, 129, 0.95)' : 
                     'rgba(99, 102, 241, 0.95)';
          const icon = t.type === 'error' ? 'alert' : t.type === 'success' ? 'check' : 'shield';
          return (
            <div 
              key={t.id} 
              style={{
                background: bg,
                color: '#fff',
                padding: '12px 16px',
                borderRadius: 10,
                boxShadow: 'var(--shadow-lg)',
                display: 'flex',
                alignItems: 'center',
                gap: 12,
                fontSize: 13,
                fontWeight: 500,
                backdropFilter: 'blur(8px)',
                cursor: 'pointer',
                transition: 'transform 0.2s ease'
              }}
              onClick={() => onDismiss(t.id)}
            >
              <Icon name={icon} size={18} color="#fff" />
              <div style={{ flex: 1 }}>{t.message}</div>
              <button 
                onClick={(e) => { e.stopPropagation(); onDismiss(t.id); }}
                style={{ background: 'none', border: 'none', color: '#fff', cursor: 'pointer', opacity: 0.8 }}
                aria-label="Đóng"
              >
                <Icon name="x" size={14} color="#fff" />
              </button>
            </div>
          );
        })}
      </div>
    );

    // --- Main Dashboard App Component ---
    function AdminDashboardApp() {
      const [activeTab, setActiveTab] = useState('dashboard');
      const [loading, setLoading] = useState(false);
      const [toasts, setToasts] = useState([]);
      
      // Data States
      const [teams, setTeams] = useState([]);
      const [invites, setInvites] = useState([]);
      const [configSummary, setConfigSummary] = useState(null);
      
      // Filter & UI States
      const [teamSearch, setTeamSearch] = useState('');
      const [teamStatusFilter, setTeamStatusFilter] = useState('ALL');
      const [teamViewMode, setTeamViewMode] = useState('grid');
      const [orderSearch, setOrderSearch] = useState('');
      const [orderStatusFilter, setOrderStatusFilter] = useState('ALL');
      
      // Modal Roster State
      const [rosterModal, setRosterModal] = useState({ open: false, team: null, members: [], loading: false, search: '' });

      // Telegram State
      const [botConfig, setBotConfig] = useState({ token: '', admin_ids: '', auto_start: true });
      const [botStatus, setBotStatus] = useState({ running: false, username: '', total_admins: 0, updates_processed: 0 });
      const [botLogs, setBotLogs] = useState([]);
      const [showBotToken, setShowBotToken] = useState(false);

      // Toast Handler
      const addToast = useCallback((message, type = 'info') => {
        const id = Date.now() + Math.random();
        setToasts(prev => [...prev, { id, message, type }]);
        setTimeout(() => {
          setToasts(prev => prev.filter(t => t.id !== id));
        }, 4500);
      }, []);

      const removeToast = useCallback((id) => {
        setToasts(prev => prev.filter(t => t.id !== id));
      }, []);

      // Fetch Data
      const loadAllData = useCallback(async (isSilent = false) => {
        if (!isSilent) setLoading(true);
        try {
          const [teamsRes, invitesRes, cfgRes] = await Promise.all([
            fetch('/admin/teams').then(r => r.json()),
            fetch('/admin/invites').then(r => r.json()),
            fetch('/admin/config-summary').then(r => r.json()).catch(() => null)
          ]);

          if (teamsRes && teamsRes.teams) setTeams(teamsRes.teams);
          if (invitesRes && invitesRes.invites) setInvites(invitesRes.invites);
          if (cfgRes) setConfigSummary(cfgRes);
        } catch (err) {
          if (!isSilent) addToast('Lỗi tải dữ liệu máy chủ: ' + err.message, 'error');
        } finally {
          if (!isSilent) setLoading(false);
        }
      }, [addToast]);

      // Telegram Fetch
      const loadTelegramData = useCallback(async () => {
        try {
          const [cfgRes, logsRes] = await Promise.all([
            fetch('/admin/telegram/config').then(r => r.json()),
            fetch('/admin/telegram/logs').then(r => r.json())
          ]);
          if (cfgRes) {
            setBotConfig({
              token: cfgRes.bot_token || '',
              admin_ids: cfgRes.admin_ids || '',
              auto_start: !!cfgRes.auto_start
            });
            setBotStatus({
              running: !!cfgRes.running,
              username: cfgRes.bot_username || '',
              total_admins: cfgRes.total_admins || 0,
              updates_processed: cfgRes.updates_processed || 0
            });
          }
          if (logsRes && logsRes.logs) setBotLogs(logsRes.logs);
        } catch (err) {}
      }, []);

      // Initial Mount & Auto Sync
      useEffect(() => {
        loadAllData();
        loadTelegramData();
        const interval = setInterval(() => {
          loadAllData(true);
          if (activeTab === 'telegram') loadTelegramData();
        }, 12000);
        return () => clearInterval(interval);
      }, [loadAllData, loadTelegramData, activeTab]);

      // Handle ESC key for modal
      useEffect(() => {
        const handleKeyDown = (e) => {
          if (e.key === 'Escape' && rosterModal.open) {
            setRosterModal(prev => ({ ...prev, open: false }));
          }
        };
        window.addEventListener('keydown', handleKeyDown);
        return () => window.removeEventListener('keydown', handleKeyDown);
      }, [rosterModal.open]);

      // KPI Aggregations
      const stats = useMemo(() => {
        const totalTeams = teams.length;
        const activeTeams = teams.filter(t => !t.ops_paused && (t.health === 'ok' || !t.health)).length;
        const totalCapacity = teams.reduce((acc, t) => acc + (t.capacity_detected || 0), 0);
        const freeSeats = teams.reduce((acc, t) => acc + (t.free_seats || 0), 0);
        const usedSeats = Math.max(0, totalCapacity - freeSeats);
        const percentUsed = totalCapacity > 0 ? Math.round((usedSeats / totalCapacity) * 100) : 0;
        return { totalTeams, activeTeams, totalCapacity, freeSeats, usedSeats, percentUsed };
      }, [teams]);

      // Open Roster Modal
      const openRoster = async (team) => {
        setRosterModal({ open: true, team, members: [], loading: true, search: '' });
        try {
          const res = await fetch(`/admin/teams/${team.id}/roster`).then(r => r.json());
          setRosterModal(prev => ({ ...prev, members: res.members || [], loading: false }));
        } catch (err) {
          addToast('Không thể tải danh sách thành viên: ' + err.message, 'error');
          setRosterModal(prev => ({ ...prev, loading: false }));
        }
      };

      // Remove Member
      const handleRemoveMember = async (email) => {
        if (!confirm(`Bạn có chắc muốn xóa thành viên ${email} khỏi Team? Hành động này sẽ thu hồi ghế trên Canva!`)) return;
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
            loadAllData(true);
          } else {
            addToast('Lỗi: ' + (res.error || 'Không thể xóa'), 'error');
          }
        } catch (err) {
          addToast('Lỗi gọi API: ' + err.message, 'error');
        }
      };

      // Toggle Pause/Resume Team
      const handleTogglePause = async (team) => {
        const nextState = !team.ops_paused;
        try {
          const res = await fetch(`/admin/teams/${team.id}/ops-pause`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ops_paused: nextState, reason: nextState ? 'Tạm dừng thủ công' : 'Mở lại' })
          }).then(r => r.json());
          if (res.status === 'ok') {
            addToast(nextState ? `Đã tạm dừng nhận đơn cho ${team.team_name}` : `Đã mở lại ${team.team_name}`, 'success');
            loadAllData(true);
          } else {
            addToast('Lỗi cập nhật trạng thái', 'error');
          }
        } catch (err) {
          addToast('Lỗi kết nối máy chủ', 'error');
        }
      };

      // Trigger Team Scan
      const handleScanTeam = async (teamId) => {
        addToast('Đang quét và đồng bộ lại danh sách thành viên Canva...', 'info');
        try {
          const res = await fetch(`/admin/teams/${teamId}/scan`, { method: 'POST' }).then(r => r.json());
          if (res.status === 'ok') {
            addToast(`Quét thành công! Tổng: ${res.capacity} ghế, Còn trống: ${res.free_seats}`, 'success');
            loadAllData(true);
          } else {
            addToast('Lỗi quét: ' + (res.error || 'Thất bại'), 'error');
          }
        } catch (err) {
          addToast('Lỗi kết nối: ' + err.message, 'error');
        }
      };

      // Manual Resolve Order
      const handleResolveOrder = async (orderCode) => {
        try {
          const res = await fetch(`/admin/invites/${orderCode}/resolve`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ resolution: 'joined', note: 'Xác nhận thủ công từ Admin UI' })
          }).then(r => r.json());
          if (res.status === 'ok' || res.status === 'joined') {
            addToast(`Đơn ${orderCode} đã được đánh dấu HOÀN THÀNH (joined)!`, 'success');
            loadAllData(true);
          } else {
            addToast('Lỗi xử lý đơn', 'error');
          }
        } catch (err) {
          addToast('Lỗi gọi API: ' + err.message, 'error');
        }
      };

      // Reinvite Order
      const handleReinviteOrder = async (orderCode) => {
        try {
          const res = await fetch(`/admin/invites/${orderCode}/reinvite`, { method: 'POST' }).then(r => r.json());
          if (res.status === 'ok') {
            addToast(`Đã xếp hàng gửi lại lời mời cho đơn ${orderCode}!`, 'success');
            loadAllData(true);
          } else {
            addToast('Lỗi: ' + (res.error || 'Không thể gửi lại'), 'error');
          }
        } catch (err) {
          addToast('Lỗi kết nối: ' + err.message, 'error');
        }
      };

      // Filtered Teams
      const filteredTeams = useMemo(() => {
        return teams.filter(t => {
          const matchSearch = (t.team_name || '').toLowerCase().includes(teamSearch.toLowerCase()) ||
                              (t.external_team_id || '').toLowerCase().includes(teamSearch.toLowerCase()) ||
                              (t.owner_email || '').toLowerCase().includes(teamSearch.toLowerCase());
          if (!matchSearch) return false;
          if (teamStatusFilter === 'ACTIVE') return !t.ops_paused;
          if (teamStatusFilter === 'PAUSED') return t.ops_paused;
          if (teamStatusFilter === 'FULL') return (t.free_seats || 0) <= 0;
          return true;
        });
      }, [teams, teamSearch, teamStatusFilter]);

      // Filtered Invites
      const filteredInvites = useMemo(() => {
        return invites.filter(inv => {
          const matchSearch = (inv.order_code || '').toLowerCase().includes(orderSearch.toLowerCase()) ||
                              (inv.email_masked || '').toLowerCase().includes(orderSearch.toLowerCase());
          if (!matchSearch) return false;
          if (orderStatusFilter !== 'ALL' && inv.status !== orderStatusFilter) return false;
          return true;
        });
      }, [invites, orderSearch, orderStatusFilter]);

      return (
        <div style={{ display: 'flex', width: '100%', minHeight: '100vh' }}>
          {/* Toast Notification Stack */}
          <Toast toasts={toasts} onDismiss={removeToast} />

          {/* SIDEBAR */}
          <aside style={{
            width: 260,
            background: 'rgba(11, 15, 25, 0.85)',
            backdropFilter: 'blur(20px)',
            borderRight: '1px solid var(--color-border)',
            padding: '24px 16px',
            display: 'flex',
            flexDirection: 'column',
            justifyContent: 'space-between',
            position: 'sticky',
            top: 0,
            height: '100vh',
            flexShrink: 0
          }}>
            <div>
              {/* Brand Title */}
              <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '0 8px 24px', borderBottom: '1px solid var(--color-border)' }}>
                <div style={{
                  width: 38,
                  height: 38,
                  borderRadius: 10,
                  background: 'linear-gradient(135deg, #6366f1 0%, #38bdf8 100%)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  boxShadow: '0 4px 12px rgba(99, 102, 241, 0.4)'
                }}>
                  <Icon name="shield" size={20} color="#fff" />
                </div>
                <div>
                  <div style={{ fontWeight: 800, fontSize: 16, letterSpacing: '-0.3px', background: 'linear-gradient(90deg, #fff, #818cf8)', WebkitBackgroundClip: 'text', WebkitTextFillColor: 'transparent' }}>
                    VHPS CANVA
                  </div>
                  <div style={{ fontSize: 11, color: 'var(--text-muted)', display: 'flex', alignItems: 'center', gap: 6 }}>
                    <span style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--color-accent)', display: 'inline-block' }}></span>
                    React 18 Architecture
                  </div>
                </div>
              </div>

              {/* Navigation Menu */}
              <nav style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 20 }}>
                {[
                  { id: 'dashboard', label: 'Tổng Quan', icon: 'dashboard' },
                  { id: 'teams', label: 'Quản Lý Team', icon: 'teams', badge: teams.length },
                  { id: 'import', label: 'Nạp Cookie Canva', icon: 'import' },
                  { id: 'invites', label: 'Đơn Hàng & Mời', icon: 'invites', badge: invites.length },
                  { id: 'telegram', label: 'Bot Telegram', icon: 'telegram', live: botStatus.running },
                  { id: 'api', label: 'Kết Nối API', icon: 'api' },
                ].map(item => {
                  const active = activeTab === item.id;
                  return (
                    <button
                      key={item.id}
                      onClick={() => setActiveTab(item.id)}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        padding: '10px 14px',
                        borderRadius: 8,
                        background: active ? 'linear-gradient(90deg, rgba(99, 102, 241, 0.2) 0%, rgba(99, 102, 241, 0.05) 100%)' : 'transparent',
                        color: active ? '#fff' : 'var(--text-muted)',
                        border: active ? '1px solid var(--color-border-active)' : '1px solid transparent',
                        cursor: 'pointer',
                        fontSize: 13,
                        fontWeight: active ? 600 : 500,
                        transition: 'all 160ms ease',
                        textAlign: 'left'
                      }}
                      onMouseEnter={(e) => {
                        if (!active) e.currentTarget.style.background = 'rgba(255, 255, 255, 0.04)';
                      }}
                      onMouseLeave={(e) => {
                        if (!active) e.currentTarget.style.background = 'transparent';
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                        <Icon name={item.icon} size={17} color={active ? 'var(--color-primary)' : 'currentColor'} />
                        <span>{item.label}</span>
                      </div>
                      {item.badge !== undefined && (
                        <span style={{
                          fontSize: 11,
                          padding: '1px 7px',
                          borderRadius: 12,
                          background: active ? 'var(--color-primary)' : 'rgba(255, 255, 255, 0.08)',
                          color: '#fff',
                          fontWeight: 600
                        }}>
                          {item.badge}
                        </span>
                      )}
                      {item.live && (
                        <span style={{ width: 8, height: 8, borderRadius: '50%', background: 'var(--color-accent)', boxShadow: '0 0 8px var(--color-accent)' }}></span>
                      )}
                    </button>
                  );
                })}
              </nav>
            </div>

            {/* Bottom Status Card */}
            <div style={{
              background: 'var(--color-card-subtle)',
              border: '1px solid var(--color-border)',
              borderRadius: 10,
              padding: '12px 14px',
              fontSize: 11
            }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', color: 'var(--text-dim)', marginBottom: 6 }}>
                <span>Dung lượng kho</span>
                <span style={{ color: 'var(--text-main)', fontWeight: 600 }}>{stats.usedSeats}/{stats.totalCapacity}</span>
              </div>
              <div style={{ width: '100%', height: 4, background: 'rgba(255, 255, 255, 0.1)', borderRadius: 2, overflow: 'hidden' }}>
                <div style={{
                  width: `${stats.percentUsed}%`,
                  height: '100%',
                  background: stats.percentUsed > 85 ? 'var(--color-destructive)' : 'var(--color-accent)',
                  transition: 'width 0.4s ease'
                }}></div>
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 8, color: 'var(--text-muted)' }}>
                <span>Ghế trống còn lại:</span>
                <span style={{ color: 'var(--color-accent)', fontWeight: 700 }}>{stats.freeSeats} ghế</span>
              </div>
            </div>
          </aside>

          {/* MAIN CONTENT AREA */}
          <main style={{ flex: 1, display: 'flex', flexDirection: 'column', minWidth: 0, overflowY: 'auto' }}>
            {/* Top Bar Header */}
            <header style={{
              height: 64,
              borderBottom: '1px solid var(--color-border)',
              background: 'rgba(7, 11, 20, 0.75)',
              backdropFilter: 'blur(16px)',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              padding: '0 28px',
              position: 'sticky',
              top: 0,
              zIndex: 50
            }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
                <h1 style={{ fontSize: 17, fontWeight: 700, color: 'var(--text-main)', margin: 0 }}>
                  {activeTab === 'dashboard' && 'Bảng Điều Khiển Tổng Quan'}
                  {activeTab === 'teams' && 'Quản Lý Danh Sách Team Canva'}
                  {activeTab === 'import' && 'Nạp Cookie & Nhận Diện Team'}
                  {activeTab === 'invites' && 'Đơn Hàng & Trạng Thái Lời Mời'}
                  {activeTab === 'telegram' && 'Trung Tâm Điều Khiển Telegram Bot'}
                  {activeTab === 'api' && 'Tích Hợp API Ngoài (OpenAPI)'}
                </h1>
                <span style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 5,
                  padding: '3px 9px',
                  borderRadius: 20,
                  fontSize: 11,
                  fontWeight: 600,
                  background: 'rgba(16, 185, 129, 0.12)',
                  color: 'var(--color-accent)',
                  border: '1px solid rgba(16, 185, 129, 0.25)'
                }}>
                  <span style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--color-accent)' }}></span>
                  Hệ thống Sẵn sàng
                </span>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                <a
                  href="/docs"
                  target="_blank"
                  rel="noreferrer"
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    fontSize: 12,
                    fontWeight: 600,
                    color: 'var(--text-muted)',
                    padding: '6px 12px',
                    borderRadius: 6,
                    border: '1px solid var(--color-border)',
                    background: 'var(--color-card-subtle)',
                    transition: 'all 150ms ease'
                  }}
                  onMouseEnter={(e) => e.currentTarget.style.color = '#fff'}
                  onMouseLeave={(e) => e.currentTarget.style.color = 'var(--text-muted)'}
                >
                  <Icon name="external" size={14} />
                  <span>Swagger API Docs</span>
                </a>

                <button
                  onClick={() => { loadAllData(); if (activeTab === 'telegram') loadTelegramData(); addToast('Đã làm mới dữ liệu!', 'info'); }}
                  disabled={loading}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 6,
                    background: 'var(--color-primary)',
                    color: '#fff',
                    border: 'none',
                    padding: '7px 14px',
                    borderRadius: 6,
                    fontSize: 12,
                    fontWeight: 600,
                    cursor: loading ? 'not-allowed' : 'pointer',
                    boxShadow: 'var(--shadow-sm)',
                    transition: 'all 180ms ease'
                  }}
                  onMouseEnter={(e) => !loading && (e.currentTarget.style.background = 'var(--color-primary-hover)')}
                  onMouseLeave={(e) => !loading && (e.currentTarget.style.background = 'var(--color-primary)')}
                >
                  <Icon name="refresh" size={14} color="#fff" className={loading ? 'spin' : ''} />
                  <span>{loading ? 'Đang đồng bộ...' : 'Làm mới'}</span>
                </button>
              </div>
            </header>

            {/* TAB CONTENTS */}
            <div style={{ padding: '24px 28px', maxWidth: 1400, width: '100%', margin: '0 auto' }}>
              {activeTab === 'dashboard' && (
                <TabDashboard 
                  stats={stats} 
                  teams={teams} 
                  invites={invites} 
                  onSwitchTab={setActiveTab}
                  onOpenRoster={openRoster}
                />
              )}

              {activeTab === 'teams' && (
                <TabTeams
                  teams={filteredTeams}
                  search={teamSearch}
                  setSearch={setTeamSearch}
                  statusFilter={teamStatusFilter}
                  setStatusFilter={setTeamStatusFilter}
                  viewMode={teamViewMode}
                  setViewMode={setTeamViewMode}
                  onOpenRoster={openRoster}
                  onTogglePause={handleTogglePause}
                  onScan={handleScanTeam}
                  onRefresh={() => loadAllData()}
                />
              )}

              {activeTab === 'import' && (
                <TabImport 
                  onSuccess={(info) => {
                    addToast(`Nạp thành công! Đội: ${info.team_name} (Sức chứa: ${info.capacity})`, 'success');
                    loadAllData();
                    setActiveTab('teams');
                  }} 
                  onError={(err) => addToast('Lỗi nạp Cookie: ' + err, 'error')}
                />
              )}

              {activeTab === 'invites' && (
                <TabInvites
                  invites={filteredInvites}
                  search={orderSearch}
                  setSearch={setOrderSearch}
                  statusFilter={orderStatusFilter}
                  setStatusFilter={setOrderStatusFilter}
                  onResolve={handleResolveOrder}
                  onReinvite={handleReinviteOrder}
                  onRefresh={() => loadAllData()}
                />
              )}

              {activeTab === 'telegram' && (
                <TabTelegram
                  config={botConfig}
                  setConfig={setBotConfig}
                  status={botStatus}
                  logs={botLogs}
                  showToken={showBotToken}
                  setShowToken={setShowBotToken}
                  onRefreshLogs={loadTelegramData}
                  addToast={addToast}
                />
              )}

              {activeTab === 'api' && (
                <TabApiHub configSummary={configSummary} addToast={addToast} />
              )}
            </div>
          </main>

          {/* MEMBER ROSTER MODAL */}
          {rosterModal.open && (
            <RosterModal
              modalState={rosterModal}
              onClose={() => setRosterModal(prev => ({ ...prev, open: false }))}
              onRemove={handleRemoveMember}
            />
          )}
        </div>
      );
    }

    // ==========================================
    // SUB-COMPONENTS (TABS & MODALS)
    // ==========================================

    // --- 1. Tab Dashboard ---
    function TabDashboard({ stats, teams, invites, onSwitchTab, onOpenRoster }) {
      const sortedTeams = useMemo(() => {
        return [...teams].sort((a, b) => (b.free_seats || 0) - (a.free_seats || 0)).slice(0, 5);
      }, [teams]);

      const recentOrders = useMemo(() => {
        return [...invites].slice(0, 6);
      }, [invites]);

      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
          {/* 5 KPI Stat Cards */}
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: 16 }}>
            {[
              { label: 'Tổng Số Team', val: stats.totalTeams, sub: 'Đã liên kết', icon: 'teams', color: '#6366f1' },
              { label: 'Đang Hoạt Động', val: stats.activeTeams, sub: 'Sẵn sàng nhận khách', icon: 'check', color: '#10b981' },
              { label: 'Tổng Ghế (Capacity)', val: stats.totalCapacity, sub: 'Quy mô toàn hệ thống', icon: 'database', color: '#38bdf8' },
              { label: 'Ghế Đã Dùng', val: stats.usedSeats, sub: `${stats.percentUsed}% công suất`, icon: 'users', color: '#f59e0b' },
              { label: 'Ghế Còn Trống', val: stats.freeSeats, sub: 'Có thể gán ngay', icon: 'shield', color: '#10b981', highlight: true }
            ].map((kpi, idx) => (
              <div
                key={idx}
                style={{
                  background: 'var(--color-card)',
                  backdropFilter: 'blur(16px)',
                  border: kpi.highlight ? '1px solid rgba(16, 185, 129, 0.4)' : '1px solid var(--color-border)',
                  borderRadius: 12,
                  padding: '20px 18px',
                  boxShadow: 'var(--shadow-md)',
                  position: 'relative',
                  overflow: 'hidden',
                  transition: 'transform 200ms ease, box-shadow 200ms ease'
                }}
                onMouseEnter={(e) => { e.currentTarget.style.transform = 'translateY(-3px)'; e.currentTarget.style.boxShadow = 'var(--shadow-lg)'; }}
                onMouseLeave={(e) => { e.currentTarget.style.transform = 'translateY(0)'; e.currentTarget.style.boxShadow = 'var(--shadow-md)'; }}
              >
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
                  <div style={{ color: 'var(--text-muted)', fontSize: 12, fontWeight: 500 }}>{kpi.label}</div>
                  <div style={{
                    width: 32,
                    height: 32,
                    borderRadius: 8,
                    background: `${kpi.color}15`,
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center'
                  }}>
                    <Icon name={kpi.icon} size={16} color={kpi.color} />
                  </div>
                </div>
                <div style={{ fontSize: 28, fontWeight: 800, color: '#fff', marginTop: 10, letterSpacing: '-0.5px' }}>
                  {kpi.val}
                </div>
                <div style={{ fontSize: 11, color: kpi.highlight ? 'var(--color-accent)' : 'var(--text-dim)', marginTop: 4 }}>
                  {kpi.sub}
                </div>
              </div>
            ))}
          </div>

          {/* Overall Capacity Bar */}
          <div style={{
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            padding: '20px 24px',
            boxShadow: 'var(--shadow-md)'
          }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
              <div>
                <h3 style={{ fontSize: 15, fontWeight: 700, margin: 0 }}>Công Suất Kho Ghế Canva Toàn Hệ Thống</h3>
                <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '2px 0 0' }}>Tổng hợp tất cả pool và phân bổ tự động cho đơn hàng</p>
              </div>
              <div style={{ textAlign: 'right' }}>
                <span style={{ fontSize: 20, fontWeight: 800, color: 'var(--text-main)' }}>{stats.usedSeats}</span>
                <span style={{ fontSize: 13, color: 'var(--text-dim)' }}> / {stats.totalCapacity} ghế ({stats.percentUsed}%)</span>
              </div>
            </div>
            <div style={{ width: '100%', height: 10, background: 'rgba(255, 255, 255, 0.08)', borderRadius: 6, overflow: 'hidden' }}>
              <div style={{
                width: `${stats.percentUsed}%`,
                height: '100%',
                background: 'linear-gradient(90deg, #6366f1, #10b981)',
                borderRadius: 6,
                transition: 'width 0.5s ease'
              }}></div>
            </div>
          </div>

          {/* 2-Column Split: Top Teams & Recent Invites */}
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(400px, 1fr))', gap: 20 }}>
            {/* Top Teams By Availability */}
            <div style={{
              background: 'var(--color-card)',
              backdropFilter: 'blur(16px)',
              border: '1px solid var(--color-border)',
              borderRadius: 12,
              padding: '20px',
              boxShadow: 'var(--shadow-md)'
            }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
                <h3 style={{ fontSize: 14, fontWeight: 700, margin: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Icon name="teams" size={16} color="var(--color-primary)" />
                  Team Còn Nhiều Ghế Trống Nhất
                </h3>
                <button
                  onClick={() => onSwitchTab('teams')}
                  style={{ background: 'none', border: 'none', color: 'var(--color-secondary)', fontSize: 12, cursor: 'pointer', fontWeight: 600 }}
                >
                  Xem tất cả →
                </button>
              </div>

              {sortedTeams.length === 0 ? (
                <div style={{ padding: 24, textAlign: 'center', color: 'var(--text-dim)', fontSize: 13 }}>
                  Chưa có team nào được nạp vào hệ thống.
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                  {sortedTeams.map(t => (
                    <div
                      key={t.id}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        padding: '10px 14px',
                        background: 'var(--color-card-subtle)',
                        borderRadius: 8,
                        border: '1px solid var(--color-border)'
                      }}
                    >
                      <div>
                        <div style={{ fontWeight: 600, fontSize: 13, color: '#fff' }}>{t.team_name}</div>
                        <div style={{ fontSize: 11, color: 'var(--text-dim)', fontFamily: 'JetBrains Mono' }}>
                          Brand: {t.external_team_id || 'N/A'} • Pool: {t.pool}
                        </div>
                      </div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
                        <div style={{ textAlign: 'right' }}>
                          <span style={{ fontSize: 14, fontWeight: 700, color: 'var(--color-accent)' }}>{t.free_seats}</span>
                          <span style={{ fontSize: 11, color: 'var(--text-dim)' }}>/{t.capacity_detected} trống</span>
                        </div>
                        <button
                          onClick={() => onOpenRoster(t)}
                          style={{
                            background: 'rgba(99, 102, 241, 0.15)',
                            color: 'var(--color-secondary)',
                            border: '1px solid rgba(99, 102, 241, 0.3)',
                            padding: '4px 8px',
                            borderRadius: 6,
                            fontSize: 11,
                            cursor: 'pointer',
                            fontWeight: 600
                          }}
                        >
                          Roster
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Recent Orders List */}
            <div style={{
              background: 'var(--color-card)',
              backdropFilter: 'blur(16px)',
              border: '1px solid var(--color-border)',
              borderRadius: 12,
              padding: '20px',
              boxShadow: 'var(--shadow-md)'
            }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
                <h3 style={{ fontSize: 14, fontWeight: 700, margin: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                  <Icon name="invites" size={16} color="var(--color-accent)" />
                  Đơn Hàng Gần Đây
                </h3>
                <button
                  onClick={() => onSwitchTab('invites')}
                  style={{ background: 'none', border: 'none', color: 'var(--color-secondary)', fontSize: 12, cursor: 'pointer', fontWeight: 600 }}
                >
                  Xem đơn hàng →
                </button>
              </div>

              {recentOrders.length === 0 ? (
                <div style={{ padding: 24, textAlign: 'center', color: 'var(--text-dim)', fontSize: 13 }}>
                  Chưa có đơn hàng nào được tạo.
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                  {recentOrders.map(inv => {
                    const statusColor = inv.status === 'joined' ? 'var(--color-accent)' : 
                                        inv.status === 'invited' ? 'var(--color-primary)' : 
                                        'var(--color-warning)';
                    return (
                      <div
                        key={inv.id}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          padding: '10px 14px',
                          background: 'var(--color-card-subtle)',
                          borderRadius: 8,
                          border: '1px solid var(--color-border)'
                        }}
                      >
                        <div>
                          <div style={{ fontWeight: 600, fontSize: 13, color: '#fff', fontFamily: 'JetBrains Mono' }}>
                            {inv.order_code}
                          </div>
                          <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                            {inv.email_masked} • Team #{inv.team_id || 'Auto'}
                          </div>
                        </div>
                        <span style={{
                          fontSize: 11,
                          fontWeight: 600,
                          padding: '3px 8px',
                          borderRadius: 12,
                          background: `${statusColor}18`,
                          color: statusColor,
                          border: `1px solid ${statusColor}40`
                        }}>
                          {inv.status}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        </div>
      );
    }

    // --- 2. Tab Teams ---
    function TabTeams({ teams, search, setSearch, statusFilter, setStatusFilter, viewMode, setViewMode, onOpenRoster, onTogglePause, onScan, onRefresh }) {
      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
          {/* Action & Filter Bar */}
          <div style={{
            display: 'flex',
            flexWrap: 'wrap',
            justifyContent: 'space-between',
            alignItems: 'center',
            gap: 12,
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            padding: '14px 18px'
          }}>
            {/* Search Input */}
            <div style={{ position: 'relative', width: 320, maxWidth: '100%' }}>
              <span style={{ position: 'absolute', left: 12, top: '50%', transform: 'translateY(-50%)', color: 'var(--text-dim)' }}>
                <Icon name="search" size={16} />
              </span>
              <input
                type="text"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Tìm team theo tên, Brand ID, email..."
                style={{
                  width: '100%',
                  background: 'rgba(0, 0, 0, 0.25)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 8,
                  padding: '8px 12px 8px 36px',
                  color: '#fff',
                  fontSize: 13,
                  outline: 'none'
                }}
              />
            </div>

            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              {/* Filter Select */}
              <select
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
                style={{
                  background: 'rgba(0, 0, 0, 0.25)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 8,
                  padding: '8px 12px',
                  color: '#fff',
                  fontSize: 13,
                  outline: 'none',
                  cursor: 'pointer'
                }}
              >
                <option value="ALL">Tất cả trạng thái</option>
                <option value="ACTIVE">Đang hoạt động</option>
                <option value="PAUSED">Đang tạm dừng</option>
                <option value="FULL">Đã đầy ghế</option>
              </select>

              {/* View Switcher */}
              <div style={{ display: 'flex', background: 'rgba(0, 0, 0, 0.25)', borderRadius: 8, border: '1px solid var(--color-border)', padding: 2 }}>
                <button
                  onClick={() => setViewMode('grid')}
                  style={{
                    background: viewMode === 'grid' ? 'var(--color-primary)' : 'transparent',
                    border: 'none',
                    borderRadius: 6,
                    padding: '6px 10px',
                    color: '#fff',
                    cursor: 'pointer',
                    fontSize: 12,
                    fontWeight: 600
                  }}
                >
                  Lưới
                </button>
                <button
                  onClick={() => setViewMode('table')}
                  style={{
                    background: viewMode === 'table' ? 'var(--color-primary)' : 'transparent',
                    border: 'none',
                    borderRadius: 6,
                    padding: '6px 10px',
                    color: '#fff',
                    cursor: 'pointer',
                    fontSize: 12,
                    fontWeight: 600
                  }}
                >
                  Bảng
                </button>
              </div>
            </div>
          </div>

          {/* Teams Content */}
          {teams.length === 0 ? (
            <div style={{
              background: 'var(--color-card)',
              borderRadius: 12,
              padding: 40,
              textAlign: 'center',
              border: '1px solid var(--color-border)',
              color: 'var(--text-dim)'
            }}>
              Không tìm thấy team nào khớp với tiêu chí tìm kiếm.
            </div>
          ) : viewMode === 'grid' ? (
            /* GRID VIEW */
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))', gap: 16 }}>
              {teams.map(t => {
                const isPaused = t.ops_paused;
                const percent = t.capacity_detected > 0 ? Math.round(((t.capacity_detected - t.free_seats) / t.capacity_detected) * 100) : 0;
                return (
                  <div
                    key={t.id}
                    style={{
                      background: 'var(--color-card)',
                      backdropFilter: 'blur(16px)',
                      border: isPaused ? '1px solid rgba(239, 68, 68, 0.3)' : '1px solid var(--color-border)',
                      borderRadius: 12,
                      padding: 18,
                      boxShadow: 'var(--shadow-md)',
                      display: 'flex',
                      flexDirection: 'column',
                      justifyContent: 'space-between',
                      gap: 14,
                      opacity: isPaused ? 0.8 : 1,
                      transition: 'all 200ms ease'
                    }}
                  >
                    <div>
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start' }}>
                        <div>
                          <h4 style={{ fontSize: 15, fontWeight: 700, color: '#fff', margin: 0 }}>{t.team_name}</h4>
                          <div style={{ fontSize: 11, color: 'var(--text-dim)', fontFamily: 'JetBrains Mono', marginTop: 2 }}>
                            Brand ID: {t.external_team_id || 'N/A'}
                          </div>
                        </div>
                        <span style={{
                          fontSize: 10,
                          fontWeight: 700,
                          padding: '3px 8px',
                          borderRadius: 12,
                          background: isPaused ? 'rgba(239, 68, 68, 0.15)' : 'rgba(16, 185, 129, 0.15)',
                          color: isPaused ? 'var(--color-destructive)' : 'var(--color-accent)',
                          border: isPaused ? '1px solid rgba(239, 68, 68, 0.3)' : '1px solid rgba(16, 185, 129, 0.3)'
                        }}>
                          {isPaused ? 'TẠM DỪNG' : 'HOẠT ĐỘNG'}
                        </span>
                      </div>

                      {/* Capacity Progress Bar */}
                      <div style={{ marginTop: 14 }}>
                        <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>
                          <span>Công suất</span>
                          <span><strong>{t.capacity_detected - t.free_seats}</strong>/{t.capacity_detected} ({percent}%)</span>
                        </div>
                        <div style={{ width: '100%', height: 6, background: 'rgba(255, 255, 255, 0.08)', borderRadius: 3, overflow: 'hidden' }}>
                          <div style={{
                            width: `${percent}%`,
                            height: '100%',
                            background: percent > 85 ? 'var(--color-destructive)' : 'var(--color-accent)'
                          }}></div>
                        </div>
                      </div>

                      <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--text-dim)', marginTop: 12 }}>
                        <span>Pool: <strong style={{ color: 'var(--text-muted)' }}>{t.pool}</strong></span>
                        <span>Còn trống: <strong style={{ color: 'var(--color-accent)' }}>{t.free_seats} ghế</strong></span>
                      </div>
                    </div>

                    {/* Actions */}
                    <div style={{ display: 'flex', gap: 8, paddingTop: 12, borderTop: '1px solid var(--color-border)' }}>
                      <button
                        onClick={() => onOpenRoster(t)}
                        style={{
                          flex: 1,
                          background: 'rgba(99, 102, 241, 0.12)',
                          color: 'var(--color-secondary)',
                          border: '1px solid rgba(99, 102, 241, 0.25)',
                          padding: '7px 10px',
                          borderRadius: 6,
                          fontSize: 12,
                          fontWeight: 600,
                          cursor: 'pointer'
                        }}
                      >
                        DS Member
                      </button>

                      <button
                        onClick={() => onScan(t.id)}
                        title="Quét đồng bộ lại thành viên từ Canva"
                        style={{
                          background: 'var(--color-card-subtle)',
                          color: 'var(--text-muted)',
                          border: '1px solid var(--color-border)',
                          padding: '7px 10px',
                          borderRadius: 6,
                          fontSize: 12,
                          cursor: 'pointer'
                        }}
                      >
                        Quét
                      </button>

                      <button
                        onClick={() => onTogglePause(t)}
                        style={{
                          background: isPaused ? 'rgba(16, 185, 129, 0.12)' : 'rgba(239, 68, 68, 0.12)',
                          color: isPaused ? 'var(--color-accent)' : 'var(--color-destructive)',
                          border: isPaused ? '1px solid rgba(16, 185, 129, 0.25)' : '1px solid rgba(239, 68, 68, 0.25)',
                          padding: '7px 10px',
                          borderRadius: 6,
                          fontSize: 12,
                          cursor: 'pointer',
                          fontWeight: 600
                        }}
                      >
                        {isPaused ? 'Mở lại' : 'Dừng'}
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          ) : (
            /* TABLE VIEW */
            <div style={{
              background: 'var(--color-card)',
              backdropFilter: 'blur(16px)',
              border: '1px solid var(--color-border)',
              borderRadius: 12,
              overflow: 'hidden',
              boxShadow: 'var(--shadow-md)'
            }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 13 }}>
                <thead>
                  <tr style={{ background: 'rgba(0, 0, 0, 0.25)', borderBottom: '1px solid var(--color-border)', color: 'var(--text-dim)', fontSize: 11 }}>
                    <th style={{ padding: '12px 16px' }}>TÊN TEAM</th>
                    <th style={{ padding: '12px 16px' }}>BRAND ID</th>
                    <th style={{ padding: '12px 16px' }}>POOL</th>
                    <th style={{ padding: '12px 16px' }}>SỨC CHỨA</th>
                    <th style={{ padding: '12px 16px' }}>CÒN TRỐNG</th>
                    <th style={{ padding: '12px 16px' }}>TRẠNG THÁI</th>
                    <th style={{ padding: '12px 16px', textAlign: 'right' }}>THAO TÁC</th>
                  </tr>
                </thead>
                <tbody>
                  {teams.map(t => (
                    <tr key={t.id} style={{ borderBottom: '1px solid var(--color-border)' }}>
                      <td style={{ padding: '14px 16px', fontWeight: 600, color: '#fff' }}>{t.team_name}</td>
                      <td style={{ padding: '14px 16px', fontFamily: 'JetBrains Mono', color: 'var(--text-muted)' }}>{t.external_team_id || '-'}</td>
                      <td style={{ padding: '14px 16px', color: 'var(--text-muted)' }}>{t.pool}</td>
                      <td style={{ padding: '14px 16px', fontWeight: 600 }}>{t.capacity_detected}</td>
                      <td style={{ padding: '14px 16px', fontWeight: 700, color: 'var(--color-accent)' }}>{t.free_seats}</td>
                      <td style={{ padding: '14px 16px' }}>
                        <span style={{
                          fontSize: 11,
                          fontWeight: 700,
                          padding: '2px 8px',
                          borderRadius: 12,
                          background: t.ops_paused ? 'rgba(239, 68, 68, 0.15)' : 'rgba(16, 185, 129, 0.15)',
                          color: t.ops_paused ? 'var(--color-destructive)' : 'var(--color-accent)'
                        }}>
                          {t.ops_paused ? 'Tạm dừng' : 'Hoạt động'}
                        </span>
                      </td>
                      <td style={{ padding: '14px 16px', textAlign: 'right' }}>
                        <button
                          onClick={() => onOpenRoster(t)}
                          style={{
                            background: 'rgba(99, 102, 241, 0.15)',
                            color: 'var(--color-secondary)',
                            border: '1px solid rgba(99, 102, 241, 0.3)',
                            padding: '4px 10px',
                            borderRadius: 6,
                            fontSize: 12,
                            fontWeight: 600,
                            cursor: 'pointer',
                            marginRight: 6
                          }}
                        >
                          Roster
                        </button>
                        <button
                          onClick={() => onTogglePause(t)}
                          style={{
                            background: t.ops_paused ? 'rgba(16, 185, 129, 0.15)' : 'rgba(239, 68, 68, 0.15)',
                            color: t.ops_paused ? 'var(--color-accent)' : 'var(--color-destructive)',
                            border: 'none',
                            padding: '4px 10px',
                            borderRadius: 6,
                            fontSize: 12,
                            cursor: 'pointer'
                          }}
                        >
                          {t.ops_paused ? 'Mở lại' : 'Dừng'}
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      );
    }

    // --- 3. Tab Import ---
    function TabImport({ onSuccess, onError }) {
      const [brandId, setBrandId] = useState('');
      const [rawCookie, setRawCookie] = useState('');
      const [submitting, setSubmitting] = useState(false);

      const handleSubmit = async (e) => {
        e.preventDefault();
        if (!rawCookie.trim()) {
          onError('Vui lòng dán chuỗi Raw Cookie Canva!');
          return;
        }
        setSubmitting(true);
        try {
          const formBody = new URLSearchParams();
          if (brandId.trim()) formBody.append('external_team_id', brandId.trim());
          formBody.append('raw_cookie', rawCookie.trim());

          const res = await fetch('/admin/sessions/import-form', {
            method: 'POST',
            headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
            body: formBody.toString()
          }).then(r => r.json());

          if (res.status === 'ok') {
            onSuccess({
              team_name: res.team_name || 'Canva Team',
              capacity: res.capacity_detected || 0
            });
            setBrandId('');
            setRawCookie('');
          } else {
            onError(res.error || 'Nạp cookie thất bại');
          }
        } catch (err) {
          onError(err.message);
        } finally {
          setSubmitting(false);
        }
      };

      return (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(420px, 1fr))', gap: 24 }}>
          {/* Form */}
          <div style={{
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            padding: 24,
            boxShadow: 'var(--shadow-md)'
          }}>
            <h3 style={{ fontSize: 16, fontWeight: 700, margin: '0 0 6px', display: 'flex', alignItems: 'center', gap: 8 }}>
              <Icon name="import" size={18} color="var(--color-primary)" />
              Nạp Cookie Canva & Tự Động Quét Team
            </h3>
            <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '0 0 20px' }}>
              Chỉ cần dán Brand ID (tùy chọn) và Raw Cookie từ F12. Hệ thống sẽ tự động quét thông tin team, sức chứa và danh sách thành viên hiện có.
            </p>

            <form onSubmit={handleSubmit} style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
              <div>
                <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 6 }}>
                  Mã Brand ID (Để trống sẽ tự động trích xuất từ Cookie):
                </label>
                <input
                  type="text"
                  value={brandId}
                  onChange={(e) => setBrandId(e.target.value)}
                  placeholder="VD: BAHYANr--xI hoặc để trống"
                  style={{
                    width: '100%',
                    background: 'rgba(0, 0, 0, 0.25)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 8,
                    padding: '10px 14px',
                    color: '#fff',
                    fontSize: 13,
                    fontFamily: 'JetBrains Mono',
                    outline: 'none'
                  }}
                />
              </div>

              <div>
                <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 6 }}>
                  Raw Cookie (Dán nguyên chuỗi Cookie từ Network):
                </label>
                <textarea
                  rows="8"
                  value={rawCookie}
                  onChange={(e) => setRawCookie(e.target.value)}
                  placeholder="CAZ=...; __cuid=...; CB=...; hoặc c_user=..."
                  style={{
                    width: '100%',
                    background: 'rgba(0, 0, 0, 0.25)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 8,
                    padding: '12px 14px',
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
                disabled={submitting}
                style={{
                  background: 'linear-gradient(90deg, #6366f1, #38bdf8)',
                  color: '#fff',
                  border: 'none',
                  borderRadius: 8,
                  padding: '12px 20px',
                  fontSize: 14,
                  fontWeight: 700,
                  cursor: submitting ? 'not-allowed' : 'pointer',
                  boxShadow: 'var(--shadow-md)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 8,
                  marginTop: 6
                }}
              >
                <Icon name="import" size={16} color="#fff" />
                <span>{submitting ? 'Đang phân tích Cookie & Quét Canva...' : 'Nạp Cookie & Nhận Diện Team'}</span>
              </button>
            </form>
          </div>

          {/* Quick Guide */}
          <div style={{
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            padding: 24,
            boxShadow: 'var(--shadow-md)'
          }}>
            <h3 style={{ fontSize: 15, fontWeight: 700, margin: '0 0 16px', display: 'flex', alignItems: 'center', gap: 8 }}>
              <Icon name="shield" size={16} color="var(--color-accent)" />
              Hướng Dẫn Lấy Cookie Canva (3 Bước)
            </h3>

            <div style={{ display: 'flex', flexDirection: 'column', gap: 14, fontSize: 13, color: 'var(--text-muted)' }}>
              <div style={{ display: 'flex', gap: 12, alignItems: 'flex-start' }}>
                <span style={{
                  width: 24,
                  height: 24,
                  borderRadius: '50%',
                  background: 'rgba(99, 102, 241, 0.2)',
                  color: 'var(--color-primary)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  fontWeight: 700,
                  fontSize: 12,
                  flexShrink: 0
                }}>1</span>
                <div>
                  <strong style={{ color: '#fff' }}>Đăng nhập Canva bằng trình duyệt:</strong> Truy cập vào tài khoản chủ sở hữu (Owner) hoặc Admin của Team Canva cần quản lý.
                </div>
              </div>

              <div style={{ display: 'flex', gap: 12, alignItems: 'flex-start' }}>
                <span style={{
                  width: 24,
                  height: 24,
                  borderRadius: '50%',
                  background: 'rgba(99, 102, 241, 0.2)',
                  color: 'var(--color-primary)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  fontWeight: 700,
                  fontSize: 12,
                  flexShrink: 0
                }}>2</span>
                <div>
                  <strong style={{ color: '#fff' }}>Bật F12 và sao chép Cookie:</strong> Bấm F12 → sang tab <code style={{ color: 'var(--color-secondary)' }}>Network (Mạng)</code> → bấm F5 lại trang → bấm vào một request bất kỳ của canva.com → sao chép toàn bộ giá trị trong <code style={{ color: 'var(--color-secondary)' }}>Cookie</code> thuộc Request Headers.
                </div>
              </div>

              <div style={{ display: 'flex', gap: 12, alignItems: 'flex-start' }}>
                <span style={{
                  width: 24,
                  height: 24,
                  borderRadius: '50%',
                  background: 'rgba(99, 102, 241, 0.2)',
                  color: 'var(--color-primary)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  fontWeight: 700,
                  fontSize: 12,
                  flexShrink: 0
                }}>3</span>
                <div>
                  <strong style={{ color: '#fff' }}>Dán vào form và bấm Nạp:</strong> Hệ thống tự động trích xuất Brand ID và cập nhật kho ghế ngay lập tức.
                </div>
              </div>
            </div>
          </div>
        </div>
      );
    }

    // --- 4. Tab Invites ---
    function TabInvites({ invites, search, setSearch, statusFilter, setStatusFilter, onResolve, onReinvite, onRefresh }) {
      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
          {/* Filter Bar */}
          <div style={{
            display: 'flex',
            flexWrap: 'wrap',
            justifyContent: 'space-between',
            alignItems: 'center',
            gap: 12,
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            padding: '14px 18px'
          }}>
            <div style={{ position: 'relative', width: 320, maxWidth: '100%' }}>
              <span style={{ position: 'absolute', left: 12, top: '50%', transform: 'translateY(-50%)', color: 'var(--text-dim)' }}>
                <Icon name="search" size={16} />
              </span>
              <input
                type="text"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Tìm mã đơn hàng hoặc email..."
                style={{
                  width: '100%',
                  background: 'rgba(0, 0, 0, 0.25)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 8,
                  padding: '8px 12px 8px 36px',
                  color: '#fff',
                  fontSize: 13,
                  outline: 'none'
                }}
              />
            </div>

            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              style={{
                background: 'rgba(0, 0, 0, 0.25)',
                border: '1px solid var(--color-border)',
                borderRadius: 8,
                padding: '8px 12px',
                color: '#fff',
                fontSize: 13,
                outline: 'none',
                cursor: 'pointer'
              }}
            >
              <option value="ALL">Tất cả trạng thái</option>
              <option value="invited">Đã gửi thư (invited)</option>
              <option value="joined">Đã tham gia (joined)</option>
              <option value="failed">Lỗi (failed)</option>
              <option value="held">Đang giữ chỗ (held)</option>
            </select>
          </div>

          {/* Invites Table */}
          <div style={{
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            overflow: 'hidden',
            boxShadow: 'var(--shadow-md)'
          }}>
            {invites.length === 0 ? (
              <div style={{ padding: 40, textAlign: 'center', color: 'var(--text-dim)', fontSize: 13 }}>
                Không tìm thấy đơn hàng nào.
              </div>
            ) : (
              <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 13 }}>
                <thead>
                  <tr style={{ background: 'rgba(0, 0, 0, 0.25)', borderBottom: '1px solid var(--color-border)', color: 'var(--text-dim)', fontSize: 11 }}>
                    <th style={{ padding: '12px 16px' }}>MÃ ĐƠN HÀNG</th>
                    <th style={{ padding: '12px 16px' }}>EMAIL KHÁCH</th>
                    <th style={{ padding: '12px 16px' }}>TEAM / POOL</th>
                    <th style={{ padding: '12px 16px' }}>TRẠNG THÁI</th>
                    <th style={{ padding: '12px 16px' }}>LẦN THỬ</th>
                    <th style={{ padding: '12px 16px', textAlign: 'right' }}>THAO TÁC</th>
                  </tr>
                </thead>
                <tbody>
                  {invites.map(inv => {
                    const isJoined = inv.status === 'joined';
                    const statusColor = isJoined ? 'var(--color-accent)' : 
                                        inv.status === 'invited' ? 'var(--color-primary)' : 
                                        inv.status === 'failed' ? 'var(--color-destructive)' : 'var(--color-warning)';
                    return (
                      <tr key={inv.id} style={{ borderBottom: '1px solid var(--color-border)' }}>
                        <td style={{ padding: '14px 16px', fontWeight: 600, fontFamily: 'JetBrains Mono', color: '#fff' }}>
                          {inv.order_code}
                        </td>
                        <td style={{ padding: '14px 16px', color: 'var(--text-muted)' }}>
                          {inv.email_masked}
                        </td>
                        <td style={{ padding: '14px 16px', color: 'var(--text-dim)' }}>
                          Team #{inv.team_id || 'Auto'} ({inv.pool})
                        </td>
                        <td style={{ padding: '14px 16px' }}>
                          <span style={{
                            fontSize: 11,
                            fontWeight: 700,
                            padding: '3px 8px',
                            borderRadius: 12,
                            background: `${statusColor}18`,
                            color: statusColor,
                            border: `1px solid ${statusColor}40`
                          }}>
                            {inv.status}
                          </span>
                        </td>
                        <td style={{ padding: '14px 16px', color: 'var(--text-dim)' }}>
                          {inv.attempt}/3
                        </td>
                        <td style={{ padding: '14px 16px', textAlign: 'right' }}>
                          {!isJoined && (
                            <button
                              onClick={() => onResolve(inv.order_code)}
                              style={{
                                background: 'rgba(16, 185, 129, 0.15)',
                                color: 'var(--color-accent)',
                                border: '1px solid rgba(16, 185, 129, 0.3)',
                                padding: '4px 10px',
                                borderRadius: 6,
                                fontSize: 11,
                                fontWeight: 600,
                                cursor: 'pointer',
                                marginRight: 6
                              }}
                            >
                              Đã vào (Resolve)
                            </button>
                          )}
                          <button
                            onClick={() => onReinvite(inv.order_code)}
                            style={{
                              background: 'rgba(99, 102, 241, 0.15)',
                              color: 'var(--color-secondary)',
                              border: '1px solid rgba(99, 102, 241, 0.3)',
                              padding: '4px 10px',
                              borderRadius: 6,
                              fontSize: 11,
                              cursor: 'pointer'
                            }}
                          >
                            Gửi lại
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </div>
        </div>
      );
    }

    // --- 5. Tab Telegram ---
    function TabTelegram({ config, setConfig, status, logs, showToken, setShowToken, onRefreshLogs, addToast }) {
      const [testing, setTesting] = useState(false);
      const [saving, setSaving] = useState(false);

      const handleTest = async () => {
        if (!config.token.trim()) {
          addToast('Vui lòng nhập Bot Token!', 'error');
          return;
        }
        setTesting(true);
        try {
          const res = await fetch('/admin/telegram/test', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token: config.token.trim() })
          }).then(r => r.json());

          if (res.success) {
            addToast(`Kết nối thành công tới Bot: @${res.bot.username} (${res.bot.first_name})`, 'success');
          } else {
            addToast('Lỗi xác thực Bot: ' + (res.error || 'Token không hợp lệ'), 'error');
          }
        } catch (err) {
          addToast('Lỗi kết nối máy chủ Telegram: ' + err.message, 'error');
        } finally {
          setTesting(false);
        }
      };

      const handleSave = async () => {
        setSaving(true);
        try {
          const res = await fetch('/admin/telegram/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              bot_token: config.token.trim(),
              admin_ids: config.admin_ids.trim(),
              auto_start: config.auto_start ? 1 : 0
            })
          }).then(r => r.json());
          if (res.status === 'ok') {
            addToast('Đã lưu cấu hình Bot Telegram!', 'success');
            onRefreshLogs();
          } else {
            addToast('Lỗi lưu cấu hình', 'error');
          }
        } catch (err) {
          addToast('Lỗi gọi API: ' + err.message, 'error');
        } finally {
          setSaving(false);
        }
      };

      const handleStartBot = async () => {
        try {
          const res = await fetch('/admin/telegram/start', { method: 'POST' }).then(r => r.json());
          if (res.status === 'ok') {
            addToast(`Khởi động Bot Telegram thành công: @${res.bot.username}`, 'success');
            onRefreshLogs();
          } else {
            addToast('Lỗi khởi động Bot: ' + res.error, 'error');
          }
        } catch (err) {
          addToast('Lỗi kết nối: ' + err.message, 'error');
        }
      };

      const handleStopBot = async () => {
        try {
          const res = await fetch('/admin/telegram/stop', { method: 'POST' }).then(r => r.json());
          if (res.status === 'ok') {
            addToast('Đã dừng Bot Telegram!', 'info');
            onRefreshLogs();
          }
        } catch (err) {
          addToast('Lỗi: ' + err.message, 'error');
        }
      };

      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
          {/* Bot Status Card */}
          <div style={{
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            padding: 20,
            boxShadow: 'var(--shadow-md)',
            display: 'flex',
            flexWrap: 'wrap',
            justifyContent: 'space-between',
            alignItems: 'center',
            gap: 16
          }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
              <div style={{
                width: 44,
                height: 44,
                borderRadius: 10,
                background: status.running ? 'rgba(16, 185, 129, 0.15)' : 'rgba(239, 68, 68, 0.15)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center'
              }}>
                <Icon name="telegram" size={24} color={status.running ? 'var(--color-accent)' : 'var(--color-destructive)'} />
              </div>
              <div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <h3 style={{ fontSize: 16, fontWeight: 700, margin: 0, color: '#fff' }}>
                    Telegram Bot Manager
                  </h3>
                  <span style={{
                    fontSize: 11,
                    fontWeight: 700,
                    padding: '2px 8px',
                    borderRadius: 12,
                    background: status.running ? 'rgba(16, 185, 129, 0.15)' : 'rgba(239, 68, 68, 0.15)',
                    color: status.running ? 'var(--color-accent)' : 'var(--color-destructive)'
                  }}>
                    {status.running ? 'ĐANG CHẠY' : 'ĐÃ DỪNG'}
                  </span>
                </div>
                <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                  {status.running ? `@${status.username} • Đã xử lý: ${status.updates_processed} tin nhắn` : 'Bot chưa được kích hoạt hoặc chưa lưu token.'}
                </div>
              </div>
            </div>

            <div style={{ display: 'flex', gap: 10 }}>
              {status.running ? (
                <button
                  onClick={handleStopBot}
                  style={{
                    background: 'rgba(239, 68, 68, 0.2)',
                    color: 'var(--color-destructive)',
                    border: '1px solid rgba(239, 68, 68, 0.4)',
                    padding: '8px 16px',
                    borderRadius: 8,
                    fontSize: 13,
                    fontWeight: 600,
                    cursor: 'pointer'
                  }}
                >
                  Dừng Bot
                </button>
              ) : (
                <button
                  onClick={handleStartBot}
                  style={{
                    background: 'var(--color-accent)',
                    color: '#fff',
                    border: 'none',
                    padding: '8px 16px',
                    borderRadius: 8,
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

          {/* Config & Console Grid */}
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(420px, 1fr))', gap: 24 }}>
            {/* Config Form */}
            <div style={{
              background: 'var(--color-card)',
              backdropFilter: 'blur(16px)',
              border: '1px solid var(--color-border)',
              borderRadius: 12,
              padding: 20,
              boxShadow: 'var(--shadow-md)',
              display: 'flex',
              flexDirection: 'column',
              gap: 16
            }}>
              <h4 style={{ fontSize: 14, fontWeight: 700, margin: 0, color: '#fff' }}>Cài Đặt Kết Nối</h4>

              <div>
                <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 6 }}>
                  Telegram Bot Token (từ @BotFather):
                </label>
                <div style={{ position: 'relative' }}>
                  <input
                    type={showToken ? 'text' : 'password'}
                    value={config.token}
                    onChange={(e) => setConfig(prev => ({ ...prev, token: e.target.value }))}
                    placeholder="VD: 7891234567:AAFlbW_..."
                    style={{
                      width: '100%',
                      background: 'rgba(0, 0, 0, 0.25)',
                      border: '1px solid var(--color-border)',
                      borderRadius: 8,
                      padding: '10px 40px 10px 14px',
                      color: '#fff',
                      fontSize: 13,
                      fontFamily: 'JetBrains Mono',
                      outline: 'none'
                    }}
                  />
                  <button
                    type="button"
                    onClick={() => setShowToken(!showToken)}
                    style={{
                      position: 'absolute',
                      right: 10,
                      top: '50%',
                      transform: 'translateY(-50%)',
                      background: 'none',
                      border: 'none',
                      color: 'var(--text-dim)',
                      cursor: 'pointer'
                    }}
                  >
                    <Icon name={showToken ? 'eyeOff' : 'eye'} size={16} />
                  </button>
                </div>
              </div>

              <div>
                <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-muted)', marginBottom: 6 }}>
                  Admin Telegram Chat IDs (phân cách bằng dấu phẩy):
                </label>
                <input
                  type="text"
                  value={config.admin_ids}
                  onChange={(e) => setConfig(prev => ({ ...prev, admin_ids: e.target.value }))}
                  placeholder="VD: 123456789, 987654321"
                  style={{
                    width: '100%',
                    background: 'rgba(0, 0, 0, 0.25)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 8,
                    padding: '10px 14px',
                    color: '#fff',
                    fontSize: 13,
                    fontFamily: 'JetBrains Mono',
                    outline: 'none'
                  }}
                />
              </div>

              <div style={{ display: 'flex', gap: 10, marginTop: 4 }}>
                <button
                  type="button"
                  onClick={handleTest}
                  disabled={testing}
                  style={{
                    flex: 1,
                    background: 'var(--color-card-subtle)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 8,
                    padding: '10px',
                    color: '#fff',
                    fontSize: 13,
                    fontWeight: 600,
                    cursor: 'pointer'
                  }}
                >
                  {testing ? 'Đang kiểm tra...' : 'Kiểm tra Token'}
                </button>
                <button
                  type="button"
                  onClick={handleSave}
                  disabled={saving}
                  style={{
                    flex: 1,
                    background: 'var(--color-primary)',
                    border: 'none',
                    borderRadius: 8,
                    padding: '10px',
                    color: '#fff',
                    fontSize: 13,
                    fontWeight: 600,
                    cursor: 'pointer'
                  }}
                >
                  {saving ? 'Đang lưu...' : 'Lưu cấu hình'}
                </button>
              </div>
            </div>

            {/* Live Logs Terminal */}
            <div style={{
              background: '#04070d',
              border: '1px solid var(--color-border)',
              borderRadius: 12,
              padding: 16,
              boxShadow: 'var(--shadow-md)',
              display: 'flex',
              flexDirection: 'column',
              height: 320
            }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12, borderBottom: '1px solid rgba(255, 255, 255, 0.06)', paddingBottom: 8 }}>
                <span style={{ fontSize: 12, fontWeight: 700, color: 'var(--text-dim)', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
                  Live Bot Console Output
                </span>
                <button
                  onClick={onRefreshLogs}
                  style={{ background: 'none', border: 'none', color: 'var(--text-muted)', fontSize: 11, cursor: 'pointer' }}
                >
                  Làm mới Log
                </button>
              </div>

              <div style={{ flex: 1, overflowY: 'auto', fontFamily: 'JetBrains Mono', fontSize: 12, lineHeight: 1.6 }}>
                {logs.length === 0 ? (
                  <div style={{ color: 'var(--text-dim)', fontStyle: 'italic' }}>Chưa có nhật ký hoạt động nào...</div>
                ) : (
                  logs.map((log, idx) => {
                    const color = log.type === 'error' ? 'var(--color-destructive)' : 
                                  log.type === 'success' ? 'var(--color-accent)' : 'var(--text-muted)';
                    return (
                      <div key={idx} style={{ display: 'flex', gap: 10 }}>
                        <span style={{ color: 'var(--text-dim)' }}>[{log.time}]</span>
                        <span style={{ color }}>{log.text}</span>
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          </div>
        </div>
      );
    }

    // --- 6. Tab API Hub ---
    function TabApiHub({ configSummary, addToast }) {
      const [curlTab, setCurlTab] = useState('stock');
      const secret = configSummary ? configSummary.secret_key : '6cd0cfb00a79bb63af6cc9d2a0e5e3b4908eab31064158c751c03b3a39451d72';
      const baseUrl = window.location.origin.replace(':8081', ':8080');

      const snippets = {
        stock: `curl -X GET "${baseUrl}/v1/stock/canva_default" \\\n  -H "X-API-Key: ${secret}"`,
        invite: `curl -X POST "${baseUrl}/v1/invites" \\\n  -H "X-API-Key: ${secret}" \\\n  -H "Content-Type: application/json" \\\n  -d '{\n    "order_code": "DH_1001",\n    "email": "customer@gmail.com",\n    "pool": "canva_default"\n  }'`,
        teams: `curl -X GET "${baseUrl}/v1/teams" \\\n  -H "X-API-Key: ${secret}"`,
        cancel: `curl -X POST "${baseUrl}/v1/invites/DH_1001/cancel" \\\n  -H "X-API-Key: ${secret}"`,
        reinvite: `curl -X POST "${baseUrl}/v1/invites/DH_1001/reinvite" \\\n  -H "X-API-Key: ${secret}"`
      };

      const copyToClipboard = (text) => {
        navigator.clipboard.writeText(text);
        addToast('Đã sao chép vào bộ nhớ tạm!', 'success');
      };

      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
          {/* Credentials Card */}
          <div style={{
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            padding: 20,
            boxShadow: 'var(--shadow-md)',
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))',
            gap: 20
          }}>
            <div>
              <div style={{ fontSize: 11, color: 'var(--text-dim)', fontWeight: 600 }}>API BASE URL (PORT 8080)</div>
              <div style={{ fontSize: 15, fontWeight: 700, color: '#fff', fontFamily: 'JetBrains Mono', marginTop: 4 }}>
                {baseUrl}/v1
              </div>
            </div>

            <div>
              <div style={{ fontSize: 11, color: 'var(--text-dim)', fontWeight: 600 }}>SECRET KEY (HEADER X-API-Key)</div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 4 }}>
                <span style={{ fontSize: 13, fontFamily: 'JetBrains Mono', color: 'var(--color-secondary)' }}>
                  {secret.slice(0, 18)}...{secret.slice(-8)}
                </span>
                <button
                  onClick={() => copyToClipboard(secret)}
                  style={{
                    background: 'var(--color-card-subtle)',
                    border: '1px solid var(--color-border)',
                    borderRadius: 6,
                    padding: '4px 8px',
                    color: 'var(--text-muted)',
                    cursor: 'pointer'
                  }}
                  title="Sao chép toàn bộ Key"
                >
                  <Icon name="copy" size={14} />
                </button>
              </div>
            </div>
          </div>

          {/* Interactive cURL Snippets */}
          <div style={{
            background: 'var(--color-card)',
            backdropFilter: 'blur(16px)',
            border: '1px solid var(--color-border)',
            borderRadius: 12,
            padding: 20,
            boxShadow: 'var(--shadow-md)'
          }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
              <div style={{ display: 'flex', gap: 8 }}>
                {[
                  { id: 'stock', label: '1. Kiểm tra tồn kho' },
                  { id: 'invite', label: '2. Gửi lời mời' },
                  { id: 'teams', label: '3. Danh sách team' },
                  { id: 'cancel', label: '4. Hủy ghế' },
                  { id: 'reinvite', label: '5. Gửi lại lời mời' }
                ].map(tab => (
                  <button
                    key={tab.id}
                    onClick={() => setCurlTab(tab.id)}
                    style={{
                      background: curlTab === tab.id ? 'var(--color-primary)' : 'rgba(255, 255, 255, 0.05)',
                      border: 'none',
                      borderRadius: 6,
                      padding: '6px 12px',
                      color: '#fff',
                      fontSize: 12,
                      fontWeight: 600,
                      cursor: 'pointer'
                    }}
                  >
                    {tab.label}
                  </button>
                ))}
              </div>

              <button
                onClick={() => copyToClipboard(snippets[curlTab])}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  background: 'var(--color-card-subtle)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 6,
                  padding: '6px 12px',
                  color: '#fff',
                  fontSize: 12,
                  cursor: 'pointer'
                }}
              >
                <Icon name="copy" size={14} />
                <span>Sao chép cURL</span>
              </button>
            </div>

            <pre style={{
              background: '#04070d',
              border: '1px solid var(--color-border)',
              borderRadius: 8,
              padding: 16,
              color: '#38bdf8',
              fontSize: 13,
              overflowX: 'auto',
              lineHeight: 1.6
            }}>
              {snippets[curlTab]}
            </pre>
          </div>
        </div>
      );
    }

    // --- 7. Modal Member Roster ---
    function RosterModal({ modalState, onClose, onRemove }) {
      const { team, members, loading, search } = modalState;
      const [filter, setFilter] = useState('');

      const filteredMembers = useMemo(() => {
        return members.filter(m => {
          return (m.email || '').toLowerCase().includes(filter.toLowerCase()) ||
                 (m.display_name || '').toLowerCase().includes(filter.toLowerCase()) ||
                 (m.user_id || '').toLowerCase().includes(filter.toLowerCase());
        });
      }, [members, filter]);

      return (
        <div 
          role="dialog"
          aria-modal="true"
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0, 0, 0, 0.75)',
            backdropFilter: 'blur(8px)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            zIndex: 1000,
            padding: 20
          }}
          onClick={onClose}
        >
          <div
            style={{
              width: '100%',
              maxWidth: 820,
              background: '#0c1220',
              border: '1px solid var(--color-border)',
              borderRadius: 14,
              boxShadow: 'var(--shadow-modal)',
              display: 'flex',
              flexDirection: 'column',
              maxHeight: '85vh',
              overflow: 'hidden'
            }}
            onClick={(e) => e.stopPropagation()}
          >
            {/* Modal Header */}
            <div style={{
              padding: '18px 24px',
              borderBottom: '1px solid var(--color-border)',
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center'
            }}>
              <div>
                <h3 style={{ fontSize: 16, fontWeight: 700, margin: 0, color: '#fff' }}>
                  Danh Sách Thành Viên — {team ? team.team_name : 'Canva Team'}
                </h3>
                <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                  Tổng số: {members.length} thành viên • Còn trống: {team ? team.free_seats : 0} ghế
                </div>
              </div>

              <button
                onClick={onClose}
                style={{
                  background: 'none',
                  border: 'none',
                  color: 'var(--text-muted)',
                  cursor: 'pointer'
                }}
                aria-label="Đóng"
              >
                <Icon name="x" size={20} />
              </button>
            </div>

            {/* Modal Filter */}
            <div style={{ padding: '12px 24px', borderBottom: '1px solid var(--color-border)', background: 'rgba(0, 0, 0, 0.2)' }}>
              <input
                type="text"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Lọc thành viên theo email, tên hoặc User ID..."
                style={{
                  width: '100%',
                  background: 'rgba(255, 255, 255, 0.05)',
                  border: '1px solid var(--color-border)',
                  borderRadius: 8,
                  padding: '8px 12px',
                  color: '#fff',
                  fontSize: 13,
                  outline: 'none'
                }}
              />
            </div>

            {/* Modal Body Table */}
            <div style={{ flex: 1, overflowY: 'auto', padding: '12px 24px' }}>
              {loading ? (
                <div style={{ padding: 40, textAlign: 'center', color: 'var(--text-dim)' }}>
                  Đang tải danh sách thành viên từ máy chủ...
                </div>
              ) : filteredMembers.length === 0 ? (
                <div style={{ padding: 40, textAlign: 'center', color: 'var(--text-dim)' }}>
                  Không tìm thấy thành viên nào.
                </div>
              ) : (
                <table style={{ width: '100%', borderCollapse: 'collapse', textAlign: 'left', fontSize: 13 }}>
                  <thead>
                    <tr style={{ borderBottom: '1px solid var(--color-border)', color: 'var(--text-dim)', fontSize: 11 }}>
                      <th style={{ padding: '10px 8px' }}>THÀNH VIÊN</th>
                      <th style={{ padding: '10px 8px' }}>EMAIL</th>
                      <th style={{ padding: '10px 8px' }}>VAI TRÒ</th>
                      <th style={{ padding: '10px 8px' }}>NGÀY THAM GIA</th>
                      <th style={{ padding: '10px 8px', textAlign: 'right' }}>THAO TÁC</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredMembers.map((m, idx) => {
                      const isOwner = m.role === 'OWNER' || m.role === 'ADMIN';
                      return (
                        <tr key={idx} style={{ borderBottom: '1px solid rgba(255, 255, 255, 0.04)' }}>
                          <td style={{ padding: '10px 8px', fontWeight: 600, color: '#fff' }}>
                            {m.display_name || m.user_id || 'Thành viên'}
                          </td>
                          <td style={{ padding: '10px 8px', color: 'var(--text-muted)', fontFamily: 'JetBrains Mono', fontSize: 12 }}>
                            {m.email}
                          </td>
                          <td style={{ padding: '10px 8px' }}>
                            <span style={{
                              fontSize: 10,
                              fontWeight: 700,
                              padding: '2px 6px',
                              borderRadius: 4,
                              background: isOwner ? 'rgba(99, 102, 241, 0.2)' : 'rgba(255, 255, 255, 0.08)',
                              color: isOwner ? 'var(--color-secondary)' : 'var(--text-muted)'
                            }}>
                              {m.role || 'MEMBER'}
                            </span>
                          </td>
                          <td style={{ padding: '10px 8px', color: 'var(--text-dim)', fontSize: 12 }}>
                            {m.joined_at ? m.joined_at.slice(0, 10) : 'Trước đó'}
                          </td>
                          <td style={{ padding: '10px 8px', textAlign: 'right' }}>
                            {!isOwner && (
                              <button
                                onClick={() => onRemove(m.email)}
                                style={{
                                  background: 'rgba(239, 68, 68, 0.15)',
                                  color: 'var(--color-destructive)',
                                  border: '1px solid rgba(239, 68, 68, 0.3)',
                                  padding: '4px 8px',
                                  borderRadius: 6,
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
      );
    }

    // Render React Application
    const container = document.getElementById('root');
    const root = ReactDOM.createRoot(container);
    root.render(<AdminDashboardApp />);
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
