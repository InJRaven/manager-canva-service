"""Unit tests for the Castle.io (`B` token) dissector, decoder, and pure-Python minter."""

from __future__ import annotations

import datetime
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import castle_codec as cc  # noqa: E402


def test_xxtea_and_xu_timestamp_roundtrip() -> None:
    payload = b"castle-xxtea-test-payload-1234567"
    enc = cc.xxtea_encrypt(payload, cc.OUTER_XXTEA_KEY)
    dec = cc.xxtea_decrypt(enc, cc.OUTER_XXTEA_KEY)
    assert dec[: len(payload)] == payload

    for ts_ms in (1761700000123, 1793237728688, 1800000000999):
        for nibble in range(16):
            enc_ts = cc.encode_xu_timestamp(ts_ms, nibble)
            assert len(enc_ts) == 12
            dec_ts, key_hex = cc.decode_xu_timestamp(enc_ts)
            assert dec_ts == ts_ms
            assert int(key_hex, 16) == nibble


def test_string_co_and_ro_encryption_roundtrip() -> None:
    init_ts_ms = 1793237728688
    field_id = 1
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    co_hex = cc.encrypt_castle_string_co(ua, field_id, init_ts_ms)
    slen = int(co_hex[:2], 16)
    enc_bytes = bytes.fromhex(co_hex[2 : 2 + slen * 2])
    assert cc.decrypt_castle_string(enc_bytes, field_id, init_ts_ms) == ua

    ro_text = "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero)))"
    ro_hex = cc.encrypt_castle_string_ro(ro_text, 4, init_ts_ms, max_len=256)
    u = int(ro_hex[:2], 16)
    assert u == 1
    rlen = int(ro_hex[2:4], 16)
    ro_bytes = bytes.fromhex(ro_hex[4 : 4 + rlen * 2])
    assert cc.decrypt_castle_string(ro_bytes, 4, init_ts_ms) == ro_text


def test_golden_chrome_tokens_bit_exact_roundtrip() -> None:
    profile = cc.load_golden_profile()
    t_cold = profile["token_cold"]
    t_warm = profile["token_warm"]

    dec_cold = cc.decode_castle_token(t_cold)
    dec_warm = cc.decode_castle_token(t_warm)

    assert len(t_cold) == 1990
    assert len(t_warm) == 2022

    # 1. Exact round-trip
    assert cc.encode_castle_token(dec_cold, sync_utc_minute=False) == t_cold
    assert cc.encode_castle_token(dec_warm, sync_utc_minute=False) == t_warm

    # 2. Full structural re-encode of DOM event structs and all 224 xv minifloats
    dec_warm["events"].pop("raw_hex", None)
    dec_warm["events"]["reencode_items"] = True
    dec_warm["behavior"].pop("xv_raw_hex", None)
    dec_warm["behavior"].pop("xv_bytes", None)
    dec_warm["behavior"]["reencode_xv"] = True
    assert cc.encode_castle_token(dec_warm, sync_utc_minute=False) == t_warm


def test_mint_castle_token_invariants() -> None:
    rng = random.Random(42)
    custom_cid = "a1b2c3d4e5f64789890123456789abcd"
    mint_ts = 1793240005123  # fixed timestamp
    page_age = 8450

    token = cc.mint_castle_token(
        cid=custom_cid,
        mint_ts_ms=mint_ts,
        page_age_ms=page_age,
        hostname="www.canva.com",
        warm=True,
        rng=rng,
    )
    assert len(token) >= 2000

    dec = cc.decode_castle_token(token)
    assert dec["pk"] == cc.DEFAULT_CANVA_PK
    assert dec["cid"] == custom_cid
    assert dec["mint_ts_ms"] == mint_ts
    assert dec["init_ts_ms"] == mint_ts - page_age
    assert dec["delta_ms"] == page_age

    # Verify all 5 buckets exist with tags [0, 4, 7, 8, 9]
    for b_idx, expected_tag in enumerate(cc.BUCKET_TAGS):
        assert dec["buckets"][b_idx]["tag"] == expected_tag

    # Cross-field invariant 1: sL[2][4] (gm_initUtcMinutes) matches init_ts_ms UTC minute
    b2_entries = {e["field_id"]: e["value"] for e in dec["buckets"][2]["entries"]}
    expected_utc_min = datetime.datetime.fromtimestamp(
        dec["init_ts_ms"] / 1000.0, tz=datetime.timezone.utc
    ).minute
    assert b2_entries[4] == expected_utc_min
    assert b2_entries[5] == "www.canva.com"

    # Cross-field invariant 2: sL[1][24] == [outerW - innerW, outerH - innerH] from sL[2][18]
    b1_entries = {e["field_id"]: e["value"] for e in dec["buckets"][1]["entries"]}
    inner_w, outer_w, inner_h, outer_h = b2_entries[18]
    assert b1_entries[24] == [outer_w - inner_w, outer_h - inner_h]

    # Cross-field invariant 3: strings in sL[0..4] decrypted cleanly with new init_ts_ms
    b0_entries = {e["field_id"]: e["value"] for e in dec["buckets"][0]["entries"]}
    b4_entries = {e["field_id"]: e["value"] for e in dec["buckets"][4]["entries"]}
    assert "Mozilla/5.0" in b0_entries[12]
    assert b0_entries[12] == b4_entries[9]
    assert b1_entries[1] == "Asia/Saigon"
    assert b2_entries[1] == "19.0.0"
    assert b4_entries[12] == "Windows"

    # Cross-field invariant 4: DOM events and behavioral timestamps scaled to delta_ms
    assert dec["events"]["count"] == 7
    xv = dec["behavior"]["xv_decoded"]
    assert len(xv) == 224
    first_ev = xv[6]
    kl_bn = xv[53]
    kl_wn = xv[54]
    assert first_ev is not None and kl_bn is not None and kl_wn is not None
    assert 0 < first_ev < kl_bn < kl_wn <= page_age


def test_f_token_bit_exact_roundtrip_and_cross_consistency() -> None:
    import json

    profile = cc.load_golden_profile()
    f_sample = profile["f_token_sample"]
    dec_f = cc.decode_f_token(f_sample)

    assert len(dec_f["raw_strings"]) == 33
    assert dec_f["version"] == 3
    reencoded = cc.encode_f_token(
        dec_f["raw_strings"],
        c=dec_f["c"],
        permutation=dec_f["permutation"],
        version=dec_f["version"],
    )
    assert reencoded == f_sample

    # Mint both B and F for the same session __cuid and verify cross-token consistency
    cid = "a1b2c3d4e5f64789890123456789abcd"
    ts_ms = 1793240500123
    b_tok = cc.mint_castle_token(cid=cid, mint_ts_ms=ts_ms, page_age_ms=7200)
    f_tok1 = cc.mint_f_token(cid=cid, ts_ms=ts_ms)
    f_tok2 = cc.mint_f_token(cid=cid, ts_ms=ts_ms + 350)

    dec_b = cc.decode_castle_token(b_tok)
    dec_f1 = cc.decode_f_token(f_tok1)
    dec_f2 = cc.decode_f_token(f_tok2)

    # Persistent IndexedDB rrs and localStorage rrsid across calls for same cid
    assert dec_f1["raw_strings"][13] == dec_f2["raw_strings"][13]
    assert dec_f1["raw_strings"][15] == dec_f2["raw_strings"][15]
    assert dec_f1["ts_ms"] == ts_ms
    assert dec_f2["ts_ms"] == ts_ms + 350

    b0 = {e["field_id"]: e["value"] for e in dec_b["buckets"][0]["entries"]}
    b1 = {e["field_id"]: e["value"] for e in dec_b["buckets"][1]["entries"]}
    assert json.loads(dec_f1["raw_strings"][22]) == b0[12]  # userAgent
    assert json.loads(dec_f1["raw_strings"][8]) == b0[6]    # hardwareConcurrency (12)
    assert json.loads(dec_f1["raw_strings"][9]) == b0[3]    # deviceMemory (16)
    assert json.loads(dec_f1["raw_strings"][31]) == b1[1]   # timeZone ("Asia/Saigon")
    assert json.loads(dec_f1["raw_strings"][24])[1] == b0[19]  # webglUnmaskedRenderer


def test_headless_payload_builders_and_cookie_parser() -> None:
    import invite_lib as L
    import pure_http_invite as phi

    assess_body = L.build_assess_body(
        "BAG6XrpQdbQ",
        "test@example.com",
        "C",
        b_token="B_TOK",
        f_token="F_TOK",
    )
    assert assess_body["C"] == {
        "A?": "W",
        "B2": "BAG6XrpQdbQ",
        "B3": [{"B8": {"B": "test@example.com"}, "B9": "C"}],
        "B4": True,
    }
    assert assess_body["G"]["B"] == [{"A": "B", "B": "B_TOK"}, {"A": "F", "B": "F_TOK"}]

    create_body = L.build_create_body(
        "BAG6XrpQdbQ",
        "test@example.com",
        "C",
        assess_id="ASSESS_123",
        b_token="B_TOK_2",
        f_token="F_TOK_2",
    )
    assert create_body == {
        "K": "BAG6XrpQdbQ",
        "A?": "A",
        "A": [{"A": "test@example.com", "B": "C"}],
        "B": True,
        "D": {
            "B": [{"A": "B", "B": "B_TOK_2"}, {"A": "F", "B": "F_TOK_2"}],
            "F": "https://www.canva.com/settings/people",
            "G": "ASSESS_123",
        },
    }

    ck = phi.parse_cookies_input("CAZ=auth123; __cuid=0123456789abcdef0123456789abcdef; cf_clearance=cf1")
    assert ck["CAZ"] == "auth123"
    assert ck["__cuid"] == "0123456789abcdef0123456789abcdef"


def test_per_account_persona_and_per_request_behavioral_jitter() -> None:
    import json

    cid_a = "11111111222243338444555566667777"
    cid_b = "99999999888847778666555544443333"
    ts_ms = 1793250000123

    # 1. Same account (cid_a) across 2 requests:
    #    - Identical hardware persona in both B and F
    #    - Different behavioral trajectory (xv_raw_hex & Ws) per request
    b_a1 = cc.mint_castle_token(cid=cid_a, mint_ts_ms=ts_ms, page_age_ms=8200, rng=random.Random(101))
    b_a2 = cc.mint_castle_token(cid=cid_a, mint_ts_ms=ts_ms + 400, page_age_ms=8600, rng=random.Random(202))
    f_a1 = cc.mint_f_token(cid=cid_a, ts_ms=ts_ms, rng=random.Random(101))

    dec_ba1 = cc.decode_castle_token(b_a1)
    dec_ba2 = cc.decode_castle_token(b_a2)
    dec_fa1 = cc.decode_f_token(f_a1)

    b0_a1 = {e["field_id"]: e["value"] for e in dec_ba1["buckets"][0]["entries"]}
    b0_a2 = {e["field_id"]: e["value"] for e in dec_ba2["buckets"][0]["entries"]}
    b2_a1 = {e["field_id"]: e["value"] for e in dec_ba1["buckets"][2]["entries"]}
    b2_a2 = {e["field_id"]: e["value"] for e in dec_ba2["buckets"][2]["entries"]}

    # Hardware persists across requests for the same account
    assert b0_a1[19] == b0_a2[19]  # GPU renderer
    assert b0_a1[6] == b0_a2[6]    # CPU cores
    assert b0_a1[3] == b0_a2[3]    # RAM GB
    assert b0_a1[13] == b0_a2[13]  # Canvas text hash
    assert b0_a1[18] == b0_a2[18]  # Canvas circles hash
    assert b0_a1[4] == b0_a2[4]    # Screen dims
    assert b2_a1[18] == b2_a2[18]  # Window inner/outer dims
    # Synchronized between B and F
    assert json.loads(dec_fa1["raw_strings"][24])[1] == b0_a1[19]
    assert json.loads(dec_fa1["raw_strings"][8]) == b0_a1[6]
    assert json.loads(dec_fa1["raw_strings"][9]) == b0_a1[3]

    # Behavior xv() differs per request while respecting quantile ordering
    assert dec_ba1["behavior"]["xv_raw_hex"] != dec_ba2["behavior"]["xv_raw_hex"]
    xv_a1 = dec_ba1["behavior"]["xv_decoded"]
    assert 0 < xv_a1[6] < xv_a1[53] < xv_a1[54] <= 8200

    # 2. Different accounts (cid_a vs cid_b) get distinct hardware fingerprints
    b_b1 = cc.mint_castle_token(cid=cid_b, mint_ts_ms=ts_ms, page_age_ms=8200, rng=random.Random(303))
    f_b1 = cc.mint_f_token(cid=cid_b, ts_ms=ts_ms, rng=random.Random(303))
    dec_bb1 = cc.decode_castle_token(b_b1)
    dec_fb1 = cc.decode_f_token(f_b1)
    b0_b1 = {e["field_id"]: e["value"] for e in dec_bb1["buckets"][0]["entries"]}
    b2_b1 = {e["field_id"]: e["value"] for e in dec_bb1["buckets"][2]["entries"]}

    assert b0_a1[13] != b0_b1[13]  # Distinct Canvas text hash
    assert b0_a1[18] != b0_b1[18]  # Distinct Canvas circles hash
    assert dec_fa1["raw_strings"][25] != dec_fb1["raw_strings"][25]  # Distinct F Canvas SHA-256
    assert dec_fa1["raw_strings"][1] != dec_fb1["raw_strings"][1]    # Distinct Audio triangle sum

    # Engine-level V8 constants remain untouched
    assert b0_b1[22] == 33    # Cp_evalToStringLen
    assert b2_b1[23] == 58.0  # Fm_mathTrigFingerprint_RL


