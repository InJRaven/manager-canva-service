"""Recon: how far can a fully-headless assess->create go?

Mint B fresh in Node (Castle VM). Reuse F (and I) from a real captured assess.
POST assess with plain HTTP (curl_cffi). Read what the server says:
  - returns assessId  -> I/F replay accepted; try create next
  - "missing tool"    -> which provider token is mandatory
  - RRS / risk denied -> tokens must be fresh/real

This tells us whether the grecaptcha "I" token is the wall for no-browser.

    run from tools/:  uv run python p0_headless_assess.py
"""
import json
import subprocess
import sys
from pathlib import Path

from curl_cffi import requests as cffi

ROOT = Path(__file__).resolve().parent.parent
VM_DIR = ROOT.parent / "vm_port"
BRAND = "BAG6XrpQdbQ"
EMAIL = "datpham03.work@gmail.com"
ROLE = "C"
BASE = "https://www.canva.com/_ajax"


def mint_b():
    r = subprocess.run(["node", "mint_b.js"], cwd=str(VM_DIR),
                        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("node mint_b failed: " + r.stderr[:300])
    return r.stdout.strip()


def mint_f():
    r = subprocess.run(["node", "mint_f.js"], cwd=str(VM_DIR),
                        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("node mint_f failed: " + r.stderr[:300])
    return r.stdout.strip()


def load_capture():
    d = json.loads((ROOT / "secrets" / "p0_net" / "acc2_invite.json").read_text())
    assess = next(e for e in d if "requestriskscoring/assess" in e["url"])
    body = json.loads(assess["post_data"])
    blk = body.get("G") or body.get("D")
    toks = {t["A"]: t["B"] for t in blk["B"]}
    return toks, assess["req_headers"]


def cookies():
    st = json.loads((ROOT / "secrets" / "storage_state_acc2.json").read_text())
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
    I = cap["I"]

    results = {}

    # --- assess with B + F both freshly Node-minted (no browser) ---
    Bf, Ff = mint_b(), mint_f()
    assess_body = {
        "C": {"A?": "W", "B2": BRAND, "B3": [{"B8": {"B": EMAIL}, "B9": ROLE}], "B4": True},
        "G": {"B": [{"A": "B", "B": Bf}, {"A": "F", "B": Ff}],
              "F": "https://www.canva.com/settings/people"},
    }
    r = post("requestriskscoring/assess", "assess", assess_body, ck)
    results["assess_BF_fresh"] = {"status": r.status_code, "resp": r.text[:260]}

    # --- same but add fresh B + F + replayed I (in case grecaptcha required) ---
    Bf2, Ff2 = mint_b(), mint_f()
    assess_I = json.loads(json.dumps(assess_body))
    assess_I["G"]["B"] = [{"A": "B", "B": Bf2}, {"A": "F", "B": Ff2}, {"A": "I", "B": I}]
    r2 = post("requestriskscoring/assess", "assess", assess_I, ck)
    results["assess_BFI_fresh"] = {"status": r2.status_code, "resp": r2.text[:260]}

    print(json.dumps(results, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
