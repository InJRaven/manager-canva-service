"""P0 full cycle on acc2: invite as brand designer (C), cancel, re-invite (C).

Proves the service's create/update/delete loop works end to end, and that a
cancelled email can be re-invited cleanly.

    uv run python tools/p0_cycle_test.py
"""
import json
import time

import invite_lib as L

BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
ROLE = "C"  # Team brand designer


def role_of(brand, email, cookies):
    for inv in L.pending(brand, cookies):
        if inv["email"] == email:
            return inv["role"]
    return None


def main():
    steps = []
    p, ctx, page = L.connect()
    try:
        ck = L._cookies(ctx)

        # 0) clean slate
        if role_of(BRAND, EMAIL, ck) is not None:
            L.delete(BRAND, EMAIL, ck)
            time.sleep(1)
        steps.append(["clean", role_of(BRAND, EMAIL, L._cookies(ctx))])

        # 1) invite (dialog defaults to member "B")
        sc, body = L.create(page, ctx, BRAND, EMAIL)
        time.sleep(1)
        steps.append(["create", sc, role_of(BRAND, EMAIL, L._cookies(ctx))])

        # 2) promote to brand designer "C"
        up = L.update_role(BRAND, EMAIL, ROLE, L._cookies(ctx))
        time.sleep(1)
        steps.append(["update->C", up, role_of(BRAND, EMAIL, L._cookies(ctx))])

        # 3) cancel
        dl = L.delete(BRAND, EMAIL, L._cookies(ctx))
        time.sleep(1)
        steps.append(["cancel", dl, role_of(BRAND, EMAIL, L._cookies(ctx))])

        # 4) re-invite + promote again
        sc2, _ = L.create(page, ctx, BRAND, EMAIL)
        time.sleep(1)
        L.update_role(BRAND, EMAIL, ROLE, L._cookies(ctx))
        time.sleep(1)
        steps.append(["re-invite->C", sc2, role_of(BRAND, EMAIL, L._cookies(ctx))])
    finally:
        p.stop()

    print(json.dumps(steps, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
