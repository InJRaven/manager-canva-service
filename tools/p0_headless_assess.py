"""Recon: how far can a fully-headless assess->create go?

Mint B and F fresh in pure Python (`castle_codec.py`).
POST assess with plain HTTP (curl_cffi). Read what the server says:
  - returns assessId  -> B/F accepted; try create next
  - "missing tool"    -> which provider token is mandatory
  - RRS / risk denied -> tokens rejected

    run from tools/:  uv run python p0_headless_assess.py
"""
import json
from pathlib import Path

from castle_codec import mint_castle_token, mint_f_token
from curl_cffi import requests as cffi

ROOT = Path(__file__).resolve().parent.parent
BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
ROLE = "C"
BASE = "https://www.canva.com/_ajax"


def mint_b(ck=None):
    cid = (ck or {}).get("__cuid")
    return mint_castle_token(cid=cid, warm=True)


def mint_f(ck=None):
    cid = (ck or {}).get("__cuid")
    return mint_f_token(cid=cid)


def load_capture():
    p = ROOT / "secrets" / "p0_net" / "acc2_invite.json"
    if not p.exists():
        return {}, {}
    d = json.loads(p.read_text(encoding="utf-8"))
    assess = next(e for e in d if "requestriskscoring/assess" in e["url"])
    body = json.loads(assess["post_data"])
    blk = body.get("G") or body.get("D")
    toks = {t["A"]: t["B"] for t in blk["B"]}
    return toks, assess["req_headers"]


def cookies():
    st = json.loads((ROOT / "secrets" / "storage_state_acc2.json").read_text(encoding="utf-8"))
    return {c["name"]: c["value"] for c in st["cookies"] if "canva.com" in c["domain"]}


def post(path, canva_request, body, ck):
    hdr = {
        "content-type": "application/json;charset=UTF-8",
        "x-canva-brand": BRAND,
        "x-canva-request": canva_request,
        "x-canva-authz": ck.get("CAZ", ""),
        "x-canva-app": "home",
        "x-canva-locale": "en",
    }
    r = cffi.post(f"{BASE}/{path}", data=json.dumps(body), headers=hdr,
                  cookies=ck, impersonate="chrome", timeout=30)
    return r


def main():
    ck = cookies()
    cap, _ = load_capture()
    I = cap.get("I")

    results = {}

    # --- assess with B + F both freshly Python-minted (no browser) ---
    Bf, Ff = mint_b(ck), mint_f(ck)
    assess_body = {
        "C": {"A?": "W", "B2": BRAND, "B3": [{"B8": {"B": EMAIL}, "B9": ROLE}], "B4": True},
        "G": {"B": [{"A": "B", "B": Bf}, {"A": "F", "B": Ff}],
              "F": "https://www.canva.com/settings/people"},
    }
    r = post("requestriskscoring/assess", "assess", assess_body, ck)
    results["assess_BF_fresh_python"] = {"status": r.status_code, "resp": r.text[:260]}

    # --- same but add fresh B + F + replayed I (if capture exists) ---
    if I:
        Bf2, Ff2 = mint_b(ck), mint_f(ck)
        assess_I = json.loads(json.dumps(assess_body))
        assess_I["G"]["B"] = [{"A": "B", "B": Bf2}, {"A": "F", "B": Ff2}, {"A": "I", "B": I}]
        r2 = post("requestriskscoring/assess", "assess", assess_I, ck)
        results["assess_BFI_fresh_python"] = {"status": r2.status_code, "resp": r2.text[:260]}

    print(json.dumps(results, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
