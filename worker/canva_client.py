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

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import invite_lib  # noqa: E402


@dataclass
class TeamSnapshot:
    members: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    capacity_detected: int | None = None
    team_name: str | None = None
    health: str = "ok"


@dataclass
class InviteResult:
    accepted: bool
    status_code: int
    invite_token: str | None = None
    error: str | None = None


class CanvaClientProtocol(Protocol):
    def scan_team(self, brand: str, cookies: dict[str, str]) -> TeamSnapshot: ...

    def create_invite(
        self, brand: str, email: str, cookies: dict[str, str], *, role: str = "B"
    ) -> InviteResult: ...

    def delete_invite(self, brand: str, email: str, cookies: dict[str, str]) -> bool: ...


class HttpCanvaClient:
    """Production pure-HTTP Canva client backed by `tools/invite_lib.py`."""

    def scan_team(self, brand: str, cookies: dict[str, str]) -> TeamSnapshot:
        info = invite_lib.brand_info(brand, cookies)
        member_items = invite_lib.members(brand, cookies)
        member_emails = [
            (item.get("email") or "").strip().lower()
            for item in member_items
            if item.get("email")
        ]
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
        return InviteResult(accepted=False, status_code=status, error=str(err))

    def delete_invite(self, brand: str, email: str, cookies: dict[str, str]) -> bool:
        status = invite_lib.delete(brand, email, cookies)
        return status == 200


class FakeCanvaClient:
    """Stateful fake Canva backend for unit, integration, and chaos tests (plan v7 §13.2)."""

    def __init__(self) -> None:
        self.teams: dict[str, TeamSnapshot] = {}
        self.fail_next_create: str | None = None
        self.create_calls: list[tuple[str, str, str]] = []
        self.delete_calls: list[tuple[str, str]] = []

    def ensure_team(
        self,
        brand: str,
        *,
        members: list[str] | None = None,
        pending: list[str] | None = None,
        capacity: int = 5,
    ) -> TeamSnapshot:
        if brand not in self.teams:
            self.teams[brand] = TeamSnapshot(
                members=[m.strip().lower() for m in (members or [])],
                pending=[p.strip().lower() for p in (pending or [])],
                capacity_detected=capacity,
                health="ok",
            )
        return self.teams[brand]

    def scan_team(self, brand: str, cookies: dict[str, str]) -> TeamSnapshot:
        snap = self.ensure_team(brand)
        return TeamSnapshot(
            members=list(snap.members),
            pending=list(snap.pending),
            capacity_detected=snap.capacity_detected,
            health=snap.health,
        )

    def create_invite(
        self, brand: str, email: str, cookies: dict[str, str], *, role: str = "B"
    ) -> InviteResult:
        norm = email.strip().lower()
        self.create_calls.append((brand, norm, role))
        if self.fail_next_create:
            err = self.fail_next_create
            self.fail_next_create = None
            return InviteResult(accepted=False, status_code=500, error=err)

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

    def simulate_join(self, brand: str, email: str) -> None:
        """Simulate a customer accepting the Canva invitation."""
        norm = email.strip().lower()
        snap = self.ensure_team(brand)
        if norm in snap.pending:
            snap.pending.remove(norm)
        if norm not in snap.members:
            snap.members.append(norm)

    def simulate_external_member_add(self, brand: str, email: str) -> None:
        norm = email.strip().lower()
        snap = self.ensure_team(brand)
        if norm not in snap.members:
            snap.members.append(norm)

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

