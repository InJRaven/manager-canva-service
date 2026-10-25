"""Verify invite_lib.create(role="C") invites straight as brand designer.

    run from tools/:  uv run python p0_lib_directc.py
"""
import json
import time

import invite_lib as L

BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"


def role_of(cookies):
    for inv in L.pending(BRAND, cookies):
        if inv["email"] == EMAIL:
            return inv["role"]
    return None


def main():
    p, ctx, page = L.connect()
    try:
        for _ in range(5):
            if role_of(L._cookies(ctx)) is None:
                break
            L.delete(BRAND, EMAIL, L._cookies(ctx))
            time.sleep(2)

        status, body = L.create(page, ctx, BRAND, EMAIL, role="C")
        time.sleep(1)
        after = role_of(L._cookies(ctx))

        # clean up test invite
        L.delete(BRAND, EMAIL, L._cookies(ctx))

        out = {
            "create_status": status,
            "pending_role_after_create": after,
            "verdict": "OK: one-request C" if (status == 200 and after == "C") else "FAIL",
        }
        print(json.dumps(out, indent=1, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
