"""Pure-Python Canva brand invite CLI.

Mints Castle.io (`B`, module 236954) and Canva Fingerprint (`F`, module 421141)
tokens purely in Python (`castle_codec.py`), acquires a fresh reCAPTCHA Enterprise
(`I`) token (from a remote HTTP I-Token Microservice `--i-token-url` / `CANVA_I_TOKEN_URL`
so worker machines need zero browser installed, or via local background CDP),
and executes the 2-step flow:
  1. POST /_ajax/requestriskscoring/assess -> assessId
  2. POST /_ajax/invitation/brand/invitations/create -> invitation issued

Accepts cookies from:
  - Playwright storage_state JSON (`{"cookies": [...]}`)
  - Cookie-Editor JSON (`[{"name": ..., "value": ...}]`)
  - Raw Cookie header string (`"CAZ=...; __cuid=...; cf_clearance=..."`)

Usage:
  uv run python tools/pure_http_invite.py --brand BAG6XrpQdbQ --email user@example.com --cookies secrets/storage_state_acc2.json
  uv run python tools/pure_http_invite.py --brand BAG6XrpQdbQ --email user@example.com --cookies secrets/storage_state_acc2.json --i-token-url http://127.0.0.1:8787/mint-i
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import invite_lib as L  # noqa: E402


def parse_cookies_input(raw_or_path: str) -> dict[str, str]:
    """Parse cookies from a file path or raw Cookie header / JSON string."""
    p = Path(raw_or_path)
    text = p.read_text(encoding="utf-8").strip() if p.exists() else raw_or_path.strip()

    if text.startswith("{") or text.startswith("["):
        data: Any = json.loads(text)
        if isinstance(data, dict) and "cookies" in data:
            return {
                c["name"]: c["value"]
                for c in data["cookies"]
                if "canva.com" in c.get("domain", "canva.com")
            }
        if isinstance(data, list):
            return {c["name"]: c["value"] for c in data if "name" in c and "value" in c}
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}

    # Netscape cookies.txt or raw Cookie header ("k1=v1; k2=v2")
    cookies: dict[str, str] = {}
    if "\t" in text:
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and "canva.com" in parts[0]:
                cookies[parts[5]] = parts[6]
        return cookies

    for part in text.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Pure-Python Canva invite CLI (Castle B + Fingerprint F + Remote/Local I)"
    )
    parser.add_argument("--brand", required=True, help="Canva Brand ID (e.g. BAG6XrpQdbQ)")
    parser.add_argument("--email", required=True, help="Target email to invite")
    parser.add_argument("--role", default="C", choices=["B", "C"], help="Role: C=Designer, B=Member")
    parser.add_argument(
        "--cookies",
        required=True,
        help="Path to storage_state.json / cookies JSON, or raw 'Cookie:' header string",
    )
    parser.add_argument("--i-token", help="Optional explicit reCAPTCHA Enterprise 'I' token")
    parser.add_argument(
        "--i-token-url",
        help="Optional URL of the I-Token HTTP Microservice (e.g. http://127.0.0.1:8787/mint-i or env CANVA_I_TOKEN_URL)",
    )
    parser.add_argument(
        "--assess-only",
        action="store_true",
        help="Only run Step 1 (requestriskscoring/assess) and print the result",
    )
    args = parser.parse_args()

    ck = parse_cookies_input(args.cookies)
    if args.assess_only:
        status, parsed, assess_id, _ = L.assess_headless(
            args.brand,
            args.email,
            ck,
            role=args.role,
            i_token=args.i_token,
            i_token_url=args.i_token_url,
        )
        print(
            json.dumps(
                {
                    "status": status,
                    "assess_A": parsed.get("A"),
                    "assessId": assess_id,
                    "response": parsed,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    status, resp = L.create_headless(
        args.brand,
        args.email,
        ck,
        role=args.role,
        i_token=args.i_token,
        i_token_url=args.i_token_url,
    )
    print(
        json.dumps(
            {
                "status": status,
                "accepted": status == 200
                and isinstance(resp, dict)
                and "error" not in resp
                and resp.get("A?") == "A",
                "response": resp,
            },
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
