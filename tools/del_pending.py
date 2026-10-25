"""Delete a pending brand invitation over plain HTTP (no browser needed).

    uv run python tools/del_pending.py <brand> <email>
"""
import json
import sys
from pathlib import Path

from curl_cffi import requests as cffi

ROOT = Path(__file__).resolve().parent.parent
DEL_URL = "https://www.canva.com/_ajax/invitation/brand/invitations/delete"


def main():
    brand, email = sys.argv[1], sys.argv[2]
    state = json.loads((ROOT / "secrets" / "storage_state_acc2.json").read_text())
    cookies = {c["name"]: c["value"] for c in state["cookies"] if "canva.com" in c["domain"]}
    caz = cookies.get("CAZ", "")
    body = json.dumps({"K": brand, "A?": "A", "A": [email]})
    r = cffi.post(
        DEL_URL,
        data=body,
        headers={
            "content-type": "application/json;charset=UTF-8",
            "x-canva-brand": brand,
            "x-canva-authz": caz,
            "x-canva-request": "deletebrandinvitations",
        },
        cookies=cookies,
        impersonate="chrome",
        timeout=30,
    )
    print(r.status_code, r.text[:200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
