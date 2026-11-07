"""Read-only probe: which date fields does Canva return for a team's members?

Usage (inside the canva-api container):
    python tools/probe_member_dates.py <team_id>

Only GET requests. Prints field names and any value that looks like a date
(epoch ms), with emails masked; never prints cookies or tokens.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import invite_lib  # noqa: E402

from app.db.connection import connect  # noqa: E402
from worker.reconcile import _load_account_cookies  # noqa: E402

LO, HI = 1_400_000_000_000, 2_100_000_000_000  # 2014 .. 2036 in epoch ms


def _mask(v: str) -> str:
    if "@" not in v:
        return v
    name, dom = v.split("@", 1)
    return f"{name[:2]}***@{dom}"


def _dates(obj, prefix=""):
    """Yield (path, iso) for every epoch-ms-looking value in a nested dict/list."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _dates(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:3]):
            yield from _dates(v, f"{prefix}[{i}]")
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool) and LO <= obj <= HI:
        yield prefix, datetime.fromtimestamp(obj / 1000, UTC).strftime("%Y-%m-%d %H:%M")
    elif isinstance(obj, str) and obj.isdigit() and LO <= int(obj) <= HI:
        yield prefix, datetime.fromtimestamp(int(obj) / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def _keys(obj, prefix=""):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            out.append(p)
            if isinstance(v, dict):
                out.extend(_keys(v, p))
    return out


def _email_of(m: dict) -> str:
    user = m.get("user") or m.get("A") or {}
    e = m.get("email") or m.get("B") or (user.get("email") if isinstance(user, dict) else None) or ""
    return _mask(str(e))


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    team_id = int(sys.argv[1])
    conn = connect(os.environ.get("CANVA_DB_PATH", "/app/data/canva_service.db"))
    team = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if not team:
        print("team not found")
        return 1
    brand = team["external_team_id"]
    cookies = _load_account_cookies(conn, int(team["account_id"]))
    print(f"team {team_id} = {team['team_name']}")

    # 1) Member list: every field, and every date-looking value.
    r = invite_lib._http(
        "GET", f"profile/v2/brands/{brand}/members", brand, cookies,
        canva_request="findbrandmembersv2",
        params={"type": "ALL", "includeEmails": "true", "limit": "100"},
    )
    print(f"\n[members] HTTP {r.status_code}")
    data = invite_lib._unwrap(r.text) or {}
    rows = data.get("members") if isinstance(data.get("members"), list) else data.get("A") or []
    if rows:
        print("  fields:", ", ".join(_keys(rows[0])))
    for m in rows[:8]:
        print(f"  {_email_of(m)}: " + (", ".join(f"{p}={d}" for p, d in _dates(m)) or "(no dates)"))

    # 2) Brand-wide membership events (real join dates when allowed).
    r = invite_lib._http(
        "GET", "profile/memberships/events", brand, cookies,
        canva_request="findbrandmembershipevents", params={"brand": brand, "limit": "5"},
    )
    print(f"\n[events brand] HTTP {r.status_code}")

    # 3) Same, filtered to one member.
    uid = None
    for m in rows:
        u = m.get("user") or m.get("A") or {}
        if isinstance(u, dict) and str(m.get("role") or m.get("D") or "").upper() not in ("A", "OWNER"):
            uid = u.get("id") or u.get("A")
            break
    if uid:
        r = invite_lib._http(
            "GET", "profile/memberships/events", brand, cookies,
            canva_request="findbrandmembershipevents",
            params={"brand": brand, "user": uid, "limit": "5"},
        )
        print(f"[events brand+user] HTTP {r.status_code}")

    # 4) Activity report: every field, and every date-looking value.
    end_ms = (int(datetime.now(UTC).timestamp()) // 86400) * 86400000
    r = invite_lib._http(
        "GET", "brandreport/v2/branduserreport", brand, cookies,
        canva_request="getuserreportv2",
        params={"brandId": brand, "startTimestamp": str(end_ms - 365 * 86400000),
                "endTimestamp": str(end_ms), "orderDirection": "B", "orderBy": "B", "limit": "100"},
    )
    print(f"\n[report] HTTP {r.status_code}")
    data = invite_lib._unwrap(r.text) or {}
    rows = data.get("A") if isinstance(data.get("A"), list) else data.get("X5r") or []
    if rows:
        print("  fields:", ", ".join(_keys(rows[0])))
    for row in rows[:8]:
        print("  " + (", ".join(f"{p}={d}" for p, d in _dates(row)) or "(no dates)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
