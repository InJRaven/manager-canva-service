"""Canva HTTP client abstraction + stateful FakeCanvaClient for testing (plan v7 §13.2, v9 §4).

Production path (`HttpCanvaClient`):
  - Uses `tools/invite_lib.py` (`create_headless`, `pending`, `delete`, `update_role`)
    which mints Castle (`B`) and Fingerprint (`F`) tokens purely in Python
    (`tools/castle_codec.py`) and sends requests via `curl_cffi`.

Test path (`FakeCanvaClient`):
  - Stateful in-memory simulation of Canva Teams (`members`, `pending`, `capacity`)
    supporting invite -> pending, join -> members, delete -> pending removed,
    external member changes, and simulated failures.
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import invite_lib  # noqa: E402

_log = logging.getLogger(__name__)


@dataclass
class TeamSnapshot:
    members: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    capacity_detected: int | None = None
    team_name: str | None = None
    health: str = "ok"
    member_join_dates: dict[str, str] = field(default_factory=dict)
    member_details: list[dict[str, Any]] = field(default_factory=list)
    brand_creation_date: str | None = None


@dataclass
class InviteResult:
    accepted: bool
    status_code: int
    invite_token: str | None = None
    error: str | None = None
    # False when trying again cannot help and would only add to Canva's suspicion.
    retryable: bool = True


class CanvaClientProtocol(Protocol):
    def scan_team(self, brand: str, cookies: dict[str, str]) -> TeamSnapshot: ...

    def create_invite(
        self, brand: str, email: str, cookies: dict[str, str], *, role: str = "B"
    ) -> InviteResult: ...

    def delete_invite(self, brand: str, email: str, cookies: dict[str, str]) -> bool: ...

    def remove_member(
        self,
        brand: str,
        cookies: dict[str, str],
        *,
        user_id: str | None = None,
        email: str | None = None,
    ) -> bool: ...


class HttpCanvaClient:
    """Production pure-HTTP Canva client backed by `tools/invite_lib.py`."""

    def scan_team(self, brand: str, cookies: dict[str, str]) -> TeamSnapshot:
        info = invite_lib.brand_info(brand, cookies)
        member_items = invite_lib.members(brand, cookies)
        brand_created = info.get("creation_date")

        member_emails: list[str] = []
        member_join_dates: dict[str, str] = {}
        for item in member_items:
            raw_email = (item.get("email") or "").strip().lower()
            if not raw_email:
                continue
            member_emails.append(raw_email)
            j_at = item.get("joined_at")
            if not j_at and brand_created:
                role_upper = str(item.get("role") or "").upper()
                if role_upper in ("A", "ADMIN", "OWNER"):
                    j_at = brand_created
                    item["joined_at"] = j_at
            if j_at:
                member_join_dates[raw_email] = str(j_at)

        pending_items = invite_lib.pending(brand, cookies)
        pending_emails = [
            (item.get("email") or "").strip().lower()
            for item in pending_items
            if item.get("email")
        ]
        cap = info.get("max_capacity")
        return TeamSnapshot(
            members=member_emails,
            pending=pending_emails,
            capacity_detected=int(cap) if isinstance(cap, int) and cap > 0 else None,
            team_name=info.get("display_name"),
            health="ok",
            member_join_dates=member_join_dates,
            member_details=member_items,
            brand_creation_date=brand_created,
        )

    def create_invite(
        self, brand: str, email: str, cookies: dict[str, str], *, role: str = "B"
    ) -> InviteResult:
        status, body = invite_lib.create_headless(brand, email, cookies, role=role)
        if status == 200 and isinstance(body, dict) and "error" not in body:
            inv_list = body.get("A") or []
            tok = inv_list[0].get("F") if inv_list and isinstance(inv_list[0], dict) else None
            return InviteResult(accepted=True, status_code=status, invite_token=tok)
        err = body.get("error") if isinstance(body, dict) else f"http_{status}"
        if err == "assess_rejected" and isinstance(body, dict):
            # Keep Canva's answer to the risk check: HTTP status and verdict.
            resp = body.get("assess_response")
            verdict = resp.get("A") if isinstance(resp, dict) else None
            _log.warning("canva assess rejected brand=%s status=%s response=%s",
                         brand, body.get("assess_status"), str(resp)[:300])
            if verdict == invite_lib.ASSESS_BLOCKED:
                msg = str(resp.get("H") or "").strip()[:200]
                return InviteResult(
                    accepted=False,
                    status_code=status,
                    error=f"canva_security_block: {msg}" if msg else "canva_security_block",
                    retryable=False,
                )
            err = f"assess_rejected:http_{body.get('assess_status')}:verdict_{verdict}"
        return InviteResult(accepted=False, status_code=status, error=str(err))

    def delete_invite(self, brand: str, email: str, cookies: dict[str, str]) -> bool:
        status = invite_lib.delete(brand, email, cookies)
        return status == 200

    def remove_member(
        self,
        brand: str,
        cookies: dict[str, str],
        *,
        user_id: str | None = None,
        email: str | None = None,
    ) -> bool:
        status, body = invite_lib.remove_member(
            brand, cookies, user_id=user_id, email=email
        )
        return status == 200 and (not isinstance(body, dict) or body.get("type") != "ERROR")


class FakeCanvaClient:
    """Stateful fake Canva backend for unit, integration, and chaos tests (plan v7 §13.2)."""

    def __init__(self) -> None:
        self.teams: dict[str, TeamSnapshot] = {}
        self.fail_next_create: str | None = None
        self.create_calls: list[tuple[str, str, str]] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.remove_member_calls: list[tuple[str, str | None, str | None]] = []

    def ensure_team(
        self,
        brand: str,
        *,
        members: list[str] | None = None,
        pending: list[str] | None = None,
        capacity: int = 5,
        member_join_dates: dict[str, str] | None = None,
    ) -> TeamSnapshot:
        if brand not in self.teams:
            self.teams[brand] = TeamSnapshot(
                members=[m.strip().lower() for m in (members or [])],
                pending=[p.strip().lower() for p in (pending or [])],
                capacity_detected=capacity,
                health="ok",
                member_join_dates={
                    k.strip().lower(): v for k, v in (member_join_dates or {}).items()
                },
            )
        return self.teams[brand]

    def scan_team(self, brand: str, cookies: dict[str, str]) -> TeamSnapshot:
        snap = self.ensure_team(brand)
        return TeamSnapshot(
            members=list(snap.members),
            pending=list(snap.pending),
            capacity_detected=snap.capacity_detected,
            team_name=snap.team_name,
            health=snap.health,
            member_join_dates=dict(snap.member_join_dates),
            member_details=list(snap.member_details),
            brand_creation_date=snap.brand_creation_date,
        )

    def create_invite(
        self, brand: str, email: str, cookies: dict[str, str], *, role: str = "B"
    ) -> InviteResult:
        norm = email.strip().lower()
        self.create_calls.append((brand, norm, role))
        if self.fail_next_create:
            err = self.fail_next_create
            self.fail_next_create = None
            return InviteResult(
                accepted=False,
                status_code=500,
                error=err,
                retryable=not err.startswith("canva_security_block"),
            )

        snap = self.ensure_team(brand)
        if norm not in snap.pending and norm not in snap.members:
            snap.pending.append(norm)
        return InviteResult(accepted=True, status_code=200, invite_token=f"tok_{brand}_{norm}")

    def delete_invite(self, brand: str, email: str, cookies: dict[str, str]) -> bool:
        norm = email.strip().lower()
        self.delete_calls.append((brand, norm))
        snap = self.ensure_team(brand)
        if norm in snap.pending:
            snap.pending.remove(norm)
        return True

    def remove_member(
        self,
        brand: str,
        cookies: dict[str, str],
        *,
        user_id: str | None = None,
        email: str | None = None,
    ) -> bool:
        norm_email = email.strip().lower() if email else None
        self.remove_member_calls.append((brand, user_id, norm_email))
        snap = self.ensure_team(brand)
        if norm_email and norm_email in snap.members:
            snap.members.remove(norm_email)
            snap.member_join_dates.pop(norm_email, None)
            snap.member_details = [
                d
                for d in snap.member_details
                if (d.get("email") or "").strip().lower() != norm_email
            ]
            return True
        if user_id:
            for d in list(snap.member_details):
                if d.get("user_id") == user_id:
                    em = (d.get("email") or "").strip().lower()
                    if em in snap.members:
                        snap.members.remove(em)
                    snap.member_join_dates.pop(em, None)
                    snap.member_details.remove(d)
                    return True
        return False

    def simulate_join(self, brand: str, email: str, *, joined_at: str | None = None) -> None:
        """Simulate a customer accepting the Canva invitation."""
        norm = email.strip().lower()
        snap = self.ensure_team(brand)
        if norm in snap.pending:
            snap.pending.remove(norm)
        if norm not in snap.members:
            snap.members.append(norm)
        if joined_at:
            snap.member_join_dates[norm] = joined_at

    def simulate_external_member_add(
        self, brand: str, email: str, *, joined_at: str | None = None
    ) -> None:
        norm = email.strip().lower()
        snap = self.ensure_team(brand)
        if norm not in snap.members:
            snap.members.append(norm)
        if joined_at:
            snap.member_join_dates[norm] = joined_at

    def simulate_external_member_remove(self, brand: str, email: str) -> None:
        norm = email.strip().lower()
        snap = self.ensure_team(brand)
        if norm in snap.members:
            snap.members.remove(norm)

    def simulate_manual_pending_cancel(self, brand: str, email: str) -> None:
        norm = email.strip().lower()
        snap = self.ensure_team(brand)
        if norm in snap.pending:
            snap.pending.remove(norm)
