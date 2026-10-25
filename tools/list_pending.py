"""List pending brand invitations over plain HTTP.

    uv run python tools/list_pending.py <brand>
"""
import json
import sys
from pathlib import Path

from curl_cffi import requests as cffi

ROOT = Path(__file__).resolve().parent.parent
URL = "https://www.canva.com/_ajax/invitation/v2/brand/invitations"


def cookies_for(brand):
    state = json.loads((ROOT / "secrets" / "storage_state_acc2.json").read_text())
    return {c["name"]: c["value"] for c in state["cookies"] if "canva.com" in c["domain"]}


def main():
    brand = sys.argv[1]
    cookies = cookies_for(brand)
    r = cffi.get(
        URL,
        params={"mode": "BY_BRAND", "projection": "C", "limit": "100", "brand": brand, "type": "B"},
        headers={"x-canva-brand": brand, "x-canva-request": "findbrandinvitationsv2"},
        cookies=cookies,
        impersonate="chrome",
        timeout=30,
    )
    txt = r.text.lstrip(")]}',\n")  # Canva anti-JSON-hijack prefix varies
    # Canva wraps JSON oddly; just show raw rows for emails + role field "B".
    print(r.status_code)
    print(r.text[:800])


if __name__ == "__main__":
    main()
