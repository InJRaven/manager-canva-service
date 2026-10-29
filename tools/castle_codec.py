"""Castle.io (Canva webpack module 236954) token dissector, decoder, and pure-Python minter.

Reverses and reproduces the exact binary protocol of Castle.io browser request tokens (`B`):
- Outer Base64URL + 1-byte nibble XOR (`Qx`) + length checksum byte
- Outer `0x0d` header + padding byte + XXTEA (`bi`) encryption
- Inner header: `init_ts` (`xu`), version `0x2901`, `pk` ASCII bytes, `__cid` UUIDv4
- Two-stage nibble-XOR (`di`) with rotated `__cid` and `mint_ts` keys
- 5 TLV signal buckets (`sL[0..4]` with headers `Bj = [0, 4, 7, 8, 9]`)
- Inner XXTEA string encryption (`Co` / `Ro`) keyed by `[field_id, init_ts >>> 0, ...]`
- DOM event log (`qj(Fj())`)
- Behavioral telemetry block (`Uj(n, Ov(), xv(), Ws())`) + `0xff` trailer
"""

from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import json
import math
import random
import struct
import time
import uuid
from pathlib import Path
from typing import Any

# Castle XXTEA constants
EPOCH_OFFSET_SEC = 1535000000  # yt = 1535e6
XXTEA_DELTA = (2650800128 + 3633152 + 2489) & 0xFFFFFFFF  # 0x9E3779B9
OUTER_XXTEA_KEY = [1164413191, 3891440048, 218959117, 2746598870]  # [xt, Lt, Jj, Tt]
STRING_XXTEA_CON = [4028559294, 2654884654, 1471862509, 3511572919]  # St
BUCKET_TAGS = [0, 4, 7, 8, 9]  # Bj
DEFAULT_CANVA_PK = "pk_pxSwi3mzvEdESPPN5zA5Qb9QhsJsY14e"

# Wire types in ip(field_id, wire_type, val, key)
WT_FALSE = 1    # Vd
WT_TRUE = 2     # _d
WT_ENUM = 3     # $d (1 byte enum index)
WT_STR = 4      # np (Co: 1 byte len + XXTEA encrypted UTF-8)
WT_VARINT = 5   # tp (1 byte if <=127 else 2 bytes with 0x8000 bit set)
WT_FLOAT10 = 6  # rp (1 byte round(val * 10))
WT_RAW = 7      # ep (custom raw hex per bucket/field_id)

# Tag & Input type dictionaries for DOM events (Pj and Hj in mod_236954)
DOM_TAGS = (
    "div,span,p,a,img,button,input,form,label,select,textarea,ul,ol,li,h1,h2,h3,"
    "table,tr,td,th,header,footer,nav,main,section,article,aside,canvas,video,audio,iframe,script,style"
).split(",")
DOM_TAG_TO_IDX = {name: i for i, name in enumerate(DOM_TAGS)}

INPUT_TYPES = (
    "text,password,email,number,tel,url,search,date,time,datetime-local,month,week,"
    "color,file,range,checkbox,radio,submit,reset,button,hidden,select-one,select-multiple,multiple,textarea,select"
).split(",")
INPUT_TYPE_TO_IDX = {name: i for i, name in enumerate(INPUT_TYPES)}

EVENT_TYPE_NAMES = {
    0: "click",
    1: "copy",
    2: "cut",
    3: "paste",
    4: "compositionend",
    5: "focus",
    6: "blur",
    7: "focusin",
    8: "fullscreenchange",
    9: "select",
    10: "play",
    11: "seeked",
    12: "volumechange",
    13: "contextmenu",
    14: "dblclick",
    15: "offline",
    16: "online",
    17: "afterprint",
    18: "autofill_input",
    19: "keydown_char",
    20: "touch_sample",
    21: "mousemove_sample",
    22: "pause",
    23: "keydown_nav",
    24: "visibility_hidden",
    25: "mouseleave_html",
    26: "mouseenter_html",
    27: "resize",
}

# Field names per bucket from mod_236954
FIELD_NAMES: dict[int, dict[int, str]] = {
    0: {
        0: "op_platform",
        1: "cp_vendor",
        2: "fp_language",
        3: "ap_deviceMemory",
        4: "lp_screenDims",
        5: "vp_colorDepth",
        6: "sp_hardwareConcurrency",
        7: "hp_devicePixelRatio",
        8: "gp_timezoneOffsets",
        9: "dp_mimeTypesHash",
        10: "pp_pluginsHash",
        11: "mp_envFeaturesBitmask",
        12: "yp_userAgent_Ro",
        13: "bp_canvasTextHash",
        14: "wp_mediaDevicesBitmask",
        15: "Op_doNotTrack",
        16: "Sp_javaEnabled",
        17: "xp_productSub",
        18: "Lp_canvasCirclesHash",
        19: "Tp_webglUnmaskedRenderer",
        20: "jp_epochLocaleString",
        21: "kp_automationGlobalsBitmask",
        22: "Cp_evalToStringLen",
        23: "Rp_buildID",
        24: "Mp_recursionDepth",
        25: "Xp_recursionMsg",
        26: "Dp_recursionErrorName",
        27: "Fp_recursionStackLen",
        28: "Ep_touchSupport",
        29: "Wp_undefPropErrorMsg",
        30: "zp_navigatorProtoHash",
        31: "Hp_mediaCanPlayBitmask",
    },
    1: {
        0: "Pp_zeroEnum",
        1: "Ip_timeZone",
        2: "Np_languages",
        5: "Ap_antiFpExtensionOrBrave",
        6: "qp_protoTamperTotal",
        10: "Bp_configStorageBitmask",
        11: "Zp_isBrave",
        12: "Up_engineErrorSignature",
        13: "Yp_tamperAndMediaChecksBitmask",
        14: "Jp_uaDataPlatformEmpty",
        15: "Kp_notificationPromptDeniedMismatch",
        16: "Gp_workerChecksBitmask",
        17: "Qp_browserIntegrityBitmask",
        18: "Vp_isIncognitoStorageQuota",
        19: "_p_adblockSelectorsHash",
        20: "$p_autofillBitmask",
        21: "nm_protoGroupTamperNibbles",
        22: "tm_intlLocale",
        23: "rm_workerErrorBitmask",
        24: "em_outerMinusInnerDims",
        25: "um_dwUrlLatency",
        26: "im_workerUaHighEntropyEmpty",
        27: "om_workerBitnessMobileBitmask",
        28: "cm_workerArchitecture",
        29: "fm_workerModel",
        30: "am_workerUaFullVersion",
    },
    2: {
        0: "lm_workerPlatform",
        1: "vm_workerPlatformVersion",
        2: "sm_workerBrand",
        3: "hm_perfTimeDriftSec",
        4: "gm_initUtcMinutes",
        5: "dm_locationHostname",
        6: "pm_hLJson_Ro",
        7: "mm_modernApisBitmask",
        8: "ym_audioSampleRate",
        9: "bm_audioMaxChannelCount",
        10: "wm_audioOutputLatency",
        11: "Om_audioBaseLatency",
        12: "Sm_audioBiquadSamples_ML",
        13: "xm_fontWidthSpoofed",
        14: "Lm_canvasGetImageDataChecksBitmask",
        15: "Tm_canvasGetImageDataErrorMsg",
        16: "jm_textMetricsSamples_ML",
        17: "km_cssMediaQueriesBitmask",
        18: "Cm_windowInnerOuterDims",
        19: "Rm_screenAvailLeftTop",
        20: "Mm_screenOrientationType",
        21: "Xm_screenOrientationAngle",
        22: "Dm_scrollbarWidthHeight",
        23: "Fm_mathTrigFingerprint_RL",
        24: "Em_speechDefaultVoiceHash",
        25: "Wm_speechVoicesTotal",
        26: "zm_speechLocalVoicesCount",
        27: "Hm_speechRemoteVoicesCount",
        28: "Pm_speechSynthHash",
        29: "Im_rafFrameTime",
        30: "Nm_keyboardLayoutHash",
    },
    3: {
        0: "Am_keyboardLayoutSize",
        1: "qm_webgpuVendor",
        2: "Bm_webgpuArchitecture",
        3: "Zm_webgpuMaxBufferHigh16",
        4: "Um_webgpuIsFallbackAdapter",
        5: "Ym_webgpuFeatures",
        6: "Jm_webgpuComputeHash_RL",
        7: "Km_systemFontsBitmask",
        8: "Gm_systemFontsCount",
        9: "Qm_systemFontsIframeError",
        10: "Vm_jsHeapSizeLimit",
        11: "_m_canvasSolidColorUnmodified",
        12: "$m_offscreenCanvasMatches",
        13: "ny_svgEmojiDiff",
        14: "ty_canvasImgEmojiDiff",
        15: "ry_domRectEmojiDiff",
        16: "ey_webglParamsBitmask",
        17: "uy_webglHashList",
        18: "iy_batteryCharging",
        19: "oy_batteryLevel",
        20: "cy_batteryChargingTime",
        21: "fy_batteryDischargingTime",
        23: "ay_screenWidthGetterTampered",
        24: "ly_intlSetProtoError",
        25: "vy_navScreenValuePropsJson",
        26: "sy_webglUnmaskedRendererDirect",
    },
    4: {
        0: "hy_navGetterStackUniqueCount",
        1: "gy_navGetterMismatchListJson",
        2: "dy_definePropNativeCode",
        3: "py_definePropToStringMatchesFunc",
        4: "my_definePropToStringName",
        5: "yy_definePropToStringNewThrows",
        6: "by_definePropToStringSetProtoThrows",
        7: "wy_canPlayTypeTrimCalled",
        8: "Oy_canPlayTypeSplitCalled",
        9: "Sy_swUserAgent",
        10: "xy_swBrands",
        11: "Ly_swMobile",
        12: "Ty_swPlatform",
        13: "jy_swArchitecture",
        14: "ky_swBitness",
        15: "Cy_swModel",
        16: "Ry_swPlatformVersion",
        17: "My_swUaFullVersion",
        18: "Xy_swFullVersionListHash",
        19: "Dy_swNoUaData",
    },
}

# Classification of WT_RAW (type=7) fields for deterministic parsing & encoding
RAW_SH_BITMASK_FIELDS = {
    (0, 11), (0, 14), (0, 21),
    (1, 10), (1, 13), (1, 16), (1, 17), (1, 20), (1, 23), (1, 27),
    (2, 7), (2, 14), (2, 17),
    (3, 7), (3, 16),
}
RAW_LL_PAIR_FIELDS = {(0, 4), (2, 18)}
RAW_BL_PAIR_FIELDS = {(1, 24), (2, 19), (2, 22)}
RAW_WL_HASH_FIELDS = {(0, 9), (0, 10), (0, 30), (1, 19)}
RAW_RO_STR_FIELDS = {(0, 12): 512, (2, 6): 2048}
RAW_ML_ARRAY_FIELDS = {(2, 12), (2, 16)}
RAW_RL_FLOAT_FIELDS = {(2, 23), (3, 6)}
RAW_FIXED_LEN_FIELDS = {
    (0, 8): 2,   # FL timezone offsets
    (0, 28): 1,  # DL touch info
    (0, 31): 2,  # WL media codecs
    (1, 21): 4,  # OL Ww() 8 nibbles
}


def b64url_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def b64url_encode(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def ou_xor_checksum(name: str) -> int:
    """Compute 1-byte XOR checksum of target `name` or `id` (`ou` in mod_236954)."""
    t = 0
    for ch in name:
        t ^= ord(ch)
    return t & 0xFF


def cu_xor_hex(hex_str: str, key_hex: str) -> str:
    """Nibble-by-nibble XOR of two hex strings (`cu` in mod_236954)."""
    klen = len(key_hex)
    key_ints = [int(c, 16) for c in key_hex]
    out = []
    for idx, ch in enumerate(hex_str):
        val = int(ch, 16) ^ key_ints[idx % klen]
        out.append(f"{val:x}")
    return "".join(out)


def gi_rotate(s: str, count: int) -> str:
    """Rotate string `s` left by `count % len(s)` (`gi` in mod_236954)."""
    if not s:
        return s
    n = count % len(s)
    return s[n:] + s[:n]


def di_xor_hex(hex_str: str, key_src: str, slice_len: int, rot_hex_char: str) -> str:
    """Rotated nibble-XOR (`di` in mod_236954)."""
    rot = int(rot_hex_char, 16)
    key = gi_rotate(key_src[:slice_len], rot)
    return cu_xor_hex(hex_str, key)


def bytes_to_u32_le(data: bytes | list[int]) -> list[int]:
    """Convert byte sequence to little-endian uint32 list (`iu` in mod_236954)."""
    b = bytes(data)
    rem = len(b) % 4
    if rem:
        b += b"\x00" * (4 - rem)
    count = len(b) // 4
    return list(struct.unpack(f"<{count}I", b))


def u32_le_to_bytes(words: list[int]) -> bytes:
    """Convert little-endian uint32 list to bytes (`uu` in mod_236954)."""
    return struct.pack(f"<{len(words)}I", *(w & 0xFFFFFFFF for w in words))


def xxtea_encrypt(data: bytes | list[int], key: list[int]) -> bytes:
    """Castle XXTEA encrypt (`uu(bi(n, t))` in mod_236954)."""
    if not data:
        return b""
    r = bytes_to_u32_le(data)
    e = len(r) - 1
    if e < 1:
        return u32_le_to_bytes(r)
    k = [x & 0xFFFFFFFF for x in key[:4]]
    rounds = 6 + 52 // (e + 1)
    o = 0
    c = r[e]
    for _ in range(rounds):
        o = (o + XXTEA_DELTA) & 0xFFFFFFFF
        u = (o >> 2) & 3
        for i in range(e):
            f = r[i + 1]
            mx = (
                (((c >> 5) ^ ((f << 2) & 0xFFFFFFFF)) + ((f >> 3) ^ ((c << 4) & 0xFFFFFFFF)))
                ^ ((o ^ f) + (k[(i & 3) ^ u] ^ c))
            ) & 0xFFFFFFFF
            c = r[i] = (r[i] + mx) & 0xFFFFFFFF
        f = r[0]
        mx = (
            (((c >> 5) ^ ((f << 2) & 0xFFFFFFFF)) + ((f >> 3) ^ ((c << 4) & 0xFFFFFFFF)))
            ^ ((o ^ f) + (k[(e & 3) ^ u] ^ c))
        ) & 0xFFFFFFFF
        c = r[e] = (r[e] + mx) & 0xFFFFFFFF
    return u32_le_to_bytes(r)


def xxtea_decrypt(data: bytes | list[int], key: list[int]) -> bytes:
    """Inverse of Castle XXTEA `uu(bi(n, t))`."""
    if not data:
        return b""
    r = bytes_to_u32_le(data)
    e = len(r) - 1
    if e < 1:
        return u32_le_to_bytes(r)
    k = [x & 0xFFFFFFFF for x in key[:4]]
    rounds = 6 + 52 // (e + 1)
    o = (rounds * XXTEA_DELTA) & 0xFFFFFFFF
    f = r[0]
    while o != 0:
        u = (o >> 2) & 3
        for i in range(e, 0, -1):
            c = r[i - 1]
            mx = (
                (((c >> 5) ^ ((f << 2) & 0xFFFFFFFF)) + ((f >> 3) ^ ((c << 4) & 0xFFFFFFFF)))
                ^ ((o ^ f) + (k[(i & 3) ^ u] ^ c))
            ) & 0xFFFFFFFF
            f = r[i] = (r[i] - mx) & 0xFFFFFFFF
        c = r[e]
        mx = (
            (((c >> 5) ^ ((f << 2) & 0xFFFFFFFF)) + ((f >> 3) ^ ((c << 4) & 0xFFFFFFFF)))
            ^ ((o ^ f) + (k[(0 & 3) ^ u] ^ c))
        ) & 0xFFFFFFFF
        f = r[0] = (r[0] - mx) & 0xFFFFFFFF
        o = (o - XXTEA_DELTA) & 0xFFFFFFFF
    return u32_le_to_bytes(r)


def encode_xu_timestamp(ts_ms: int, rand_nibble: int | None = None) -> str:
    """Encode ms timestamp with `xu(wu(ts), Ou(ts))` (12 hex chars / 6 bytes)."""
    sec_offset = int(ts_ms // 1000 - EPOCH_OFFSET_SEC) & 0xFFFFFFFF
    ms_rem = int(ts_ms % 1000) & 0xFFFF
    wu_hex = f"{sec_offset:08x}"
    ou_hex = f"{ms_rem:04x}"
    r_hex = f"{(rand_nibble if rand_nibble is not None else random.randint(0, 15)) & 0xF:x}"
    lu_wu = cu_xor_hex(wu_hex[1:], r_hex) + r_hex
    lu_ou = cu_xor_hex(ou_hex[1:], r_hex) + r_hex
    return lu_wu + lu_ou


def decode_xu_timestamp(enc_hex: str) -> tuple[int, str]:
    """Decode 12-hex-char timestamp produced by `xu(wu(ts), Ou(ts))`."""
    r1 = enc_hex[7]
    r2 = enc_hex[11]
    wu_hex = "0" + cu_xor_hex(enc_hex[0:7], r1)
    ou_hex = "0" + cu_xor_hex(enc_hex[8:11], r2)
    sec_offset = int(wu_hex, 16)
    ms_rem = int(ou_hex, 16)
    ts_ms = (sec_offset + EPOCH_OFFSET_SEC) * 1000 + ms_rem
    return ts_ms, r1


def decrypt_castle_string(enc_bytes: bytes, field_id: int, init_ts_ms: int) -> str:
    """Decrypt a `Co` / `Ro` XXTEA-encrypted string field."""
    if not enc_bytes:
        return ""
    key = [field_id & 0xFFFFFFFF, init_ts_ms & 0xFFFFFFFF, STRING_XXTEA_CON[0], STRING_XXTEA_CON[1]]
    dec_bytes = xxtea_decrypt(enc_bytes, key)
    return dec_bytes.rstrip(b"\x00").decode("utf-8", errors="replace")


def encrypt_castle_string_co(text: str, field_id: int, init_ts_ms: int) -> str:
    """Encrypt string using `Co(text, [field_id, init_ts >>> 0])` -> hex string."""
    raw = text.encode("utf-8")[:251]  # pt - 4 = 251
    if not raw:
        return "00"
    key = [field_id & 0xFFFFFFFF, init_ts_ms & 0xFFFFFFFF, STRING_XXTEA_CON[0], STRING_XXTEA_CON[1]]
    enc = xxtea_encrypt(raw, key)
    return f"{len(enc):02x}" + enc.hex()


def encrypt_castle_string_ro(text: str, field_id: int, init_ts_ms: int, max_len: int) -> str:
    """Encrypt string using `Ro(text, [field_id, init_ts >>> 0], max_len)` -> hex string."""
    raw = text.encode("utf-8")[: max_len - 4]
    key = [field_id & 0xFFFFFFFF, init_ts_ms & 0xFFFFFFFF, STRING_XXTEA_CON[0], STRING_XXTEA_CON[1]]
    enc = xxtea_encrypt(raw, key) if raw else b""
    elen = len(enc)
    u = 0
    tmp = elen
    while tmp != 0:
        tmp >>= 8
        u += 1
    if u > 6 or u == 0:
        return "00"
    len_hex = f"{elen:0{u * 2}x}"
    return f"{u:02x}{len_hex}{enc.hex()}"


def decode_sh_bitmask(hex_str: str, pos: int) -> tuple[list[bool], int, str]:
    """Decode `Sh(bool_array)` starting at `pos` in `hex_str`."""
    nbits = int(hex_str[pos : pos + 2], 16)
    pos += 2
    out: list[bool] = []
    rem = nbits
    raw_start = pos - 2
    while rem > 0:
        chunk_bits = min(24, rem)
        nbytes = 3 if chunk_bits == 24 else math.ceil(chunk_bits / 8)
        val = int(hex_str[pos : pos + nbytes * 2], 16)
        pos += nbytes * 2
        for b in range(chunk_bits - 1, -1, -1):
            out.append(bool((val >> b) & 1))
        rem -= chunk_bits
    return out, pos, hex_str[raw_start:pos]


def encode_sh_bitmask(bits: list[bool]) -> str:
    """Encode `Sh(bool_array)` to hex string."""
    res = [f"{len(bits) & 0xFF:02x}"]
    for u in range(0, len(bits), 24):
        chunk = bits[u : u + 24]
        val = 0
        for b in chunk:
            val = (val << 1) | (1 if b else 0)
        nbytes = 3 if len(chunk) == 24 else math.ceil(len(chunk) / 8)
        res.append(f"{val:0{nbytes * 2}x}")
    return "".join(res)


def decode_ll_pair(hex_str: str, pos: int) -> tuple[list[int], int, str]:
    """Decode two `LL(a, b)` pairs (4 integers total)."""
    raw_start = pos
    vals: list[int] = []
    for _ in range(2):
        w1 = int(hex_str[pos : pos + 4], 16)
        pos += 4
        if w1 & 0x8000:
            v = w1 & 0x7FFF
            vals.extend([v, v])
        else:
            w2 = int(hex_str[pos : pos + 4], 16)
            pos += 4
            vals.extend([w1, w2])
    return vals, pos, hex_str[raw_start:pos]


def encode_ll_pair(vals: list[int]) -> str:
    """Encode 4 integers `[a1, b1, a2, b2]` using two `LL(a, b)` pairs."""
    out: list[str] = []
    for i in range(0, 4, 2):
        r = vals[i] & 0x7FFF
        e = vals[i + 1] & 0xFFFF
        if r == e:
            out.append(f"{0x8000 | r:04x}")
        else:
            out.append(f"{r:04x}{e:04x}")
    return "".join(out)


def encode_bl_pair(vals: list[int]) -> str:
    """Encode 2 integers `[a, b]` using `bL(a, b)` (2x uint16 big-endian)."""
    return f"{vals[0] & 0xFFFF:04x}{vals[1] & 0xFFFF:04x}"


def decode_minifloat_byte(b: int) -> float | None:
    """Decode 1 byte from `bu(xv())` (`yu` in mod_236954)."""
    if b == 0:
        return None
    if b & 0x80:
        val = b & 0x7F
        exp = (val >> 3) & 0x0F
        man = val & 0x07
        return round((man / 8.0 + 1.0) * (2**exp) + 14.0, 4)
    if b & 0x40:
        val = b & 0x3F
        exp = (val >> 4) & 0x03
        man = val & 0x0F
        return round((man / 16.0 + 1.0) * (2**exp) - 1.0, 4)
    return float(b)


def encode_minifloat_byte(n: float | int | None) -> int:
    """Encode 1 float/int/None into 1 byte (`yu` in mod_236954)."""
    if n is None:
        return 0
    t = max(float(n), 0.0)

    def gu_encode(val: float, exp_bits: int, man_bits: int) -> int:
        if val == 0.0:
            s_m, s_e = 0.0, 0
        else:
            s_m = abs(val)
            s_e = 0
            while s_m >= 2.0:
                s_m /= 2.0
                s_e += 1
            while s_m < 1.0:
                s_m *= 2.0
                s_e -= 1
        r = min(max(s_e, 0), (1 << exp_bits) - 1)
        frac = s_m - int(s_m)
        e_man = 0
        if frac > 0:
            u = 1
            i = frac
            while i != 0.0 and u <= man_bits:
                i *= 2.0
                o = int(i)
                e_man |= o << (man_bits - u)
                i -= o
                u += 1
        return (r << man_bits) | e_man

    if t <= 15.0:
        return 64 | gu_encode(t + 1.0, 2, 4)
    return 128 | gu_encode(min(t, 65536.0) - 14.0, 4, 3)


def decode_dom_events(events_hex: str) -> list[dict[str, Any]]:
    """Decode `qj(Fj())` hex string into a list of structured DOM events."""
    if len(events_hex) < 6:
        return []
    count = int(events_hex[2:6], 16)
    pos = 6
    events: list[dict[str, Any]] = []
    for _ in range(count):
        if pos >= len(events_hex):
            break
        b0 = int(events_hex[pos : pos + 2], 16)
        pos += 2
        ei = b0 & 0x3F
        has_extra = bool(b0 & 0x40)
        has_target = bool(b0 & 0x80)
        ev: dict[str, Any] = {
            "ei": ei,
            "event": EVENT_TYPE_NAMES.get(ei, f"event_{ei}"),
        }
        has_id_xor = False
        if has_target:
            b1 = int(events_hex[pos : pos + 2], 16)
            pos += 2
            tag_idx = b1 & 0x3F
            has_type = bool(b1 & 0x40)
            has_id_xor = bool(b1 & 0x80)
            ev["tag"] = DOM_TAGS[tag_idx] if tag_idx < len(DOM_TAGS) else "window_or_other"
            ev["tag_idx"] = tag_idx
            if has_type:
                b2 = int(events_hex[pos : pos + 2], 16)
                pos += 2
                ev["input_type"] = INPUT_TYPES[b2] if b2 < len(INPUT_TYPES) else "other"
                ev["input_type_idx"] = b2
        if has_extra:
            if ei == 19:  # aj: keydown_char (2 bytes)
                m1 = int(events_hex[pos : pos + 2], 16)
                m2 = int(events_hex[pos + 2 : pos + 4], 16)
                pos += 4
                ev["extra"] = [m1, m2]
            else:  # 3 (paste), 22 (pause), 23 (keydown_nav): 1 byte
                m1 = int(events_hex[pos : pos + 2], 16)
                pos += 2
                ev["extra"] = [m1]
        if has_target and has_id_xor:
            uid = int(events_hex[pos : pos + 2], 16)
            pos += 2
            ev["target_id_xor"] = uid
        events.append(ev)
    return events


def encode_dom_events(events: list[dict[str, Any]]) -> str:
    """Encode a list of structured DOM events into `qj(Fj())` hex string."""
    trimmed = events[-511:]  # yj = 511
    parts = [f"00{len(trimmed):04x}"]
    for ev in trimmed:
        ei = int(ev["ei"]) & 0x3F
        extra = ev.get("extra")
        has_extra = extra is not None or ei in (3, 19, 22, 23)
        has_target = "tag" in ev or "tag_idx" in ev
        b0 = ei | (0x40 if has_extra else 0) | (0x80 if has_target else 0)
        ev_bytes = [b0]
        has_id_xor = "target_id_xor" in ev or "target_name" in ev
        if has_target:
            if "tag_idx" in ev:
                tag_idx = int(ev["tag_idx"]) & 0x3F
            else:
                tag_idx = DOM_TAG_TO_IDX.get(str(ev["tag"]).lower(), 63) & 0x3F
            has_type = "input_type" in ev or "input_type_idx" in ev
            b1 = tag_idx | (0x40 if has_type else 0) | (0x80 if has_id_xor else 0)
            ev_bytes.append(b1)
            if has_type:
                if "input_type_idx" in ev:
                    t_idx = int(ev["input_type_idx"]) & 0xFF
                else:
                    t_idx = INPUT_TYPE_TO_IDX.get(str(ev["input_type"]).lower(), 63) & 0xFF
                ev_bytes.append(t_idx)
        if has_extra:
            if extra is not None:
                for b in extra:
                    ev_bytes.append(int(b) & 0xFF)
            elif ei == 19:
                ev_bytes.extend([0, 0])
            else:
                ev_bytes.append(1)
        if has_target and has_id_xor:
            if "target_id_xor" in ev:
                uid = int(ev["target_id_xor"]) & 0xFF
            else:
                uid = ou_xor_checksum(str(ev["target_name"]))
            ev_bytes.append(uid)
        parts.append("".join(f"{b:02x}" for b in ev_bytes))
    return "".join(parts)


def parse_bucket_fields(
    bucket_idx: int,
    field_count: int,
    hex_str: str,
    pos: int,
    init_ts_ms: int,
) -> tuple[list[dict[str, Any]], int]:
    """Parse `field_count` TLV entries in bucket `bucket_idx` starting at `pos`."""
    entries: list[dict[str, Any]] = []
    for _ in range(field_count):
        entry_start = pos
        b0 = int(hex_str[pos : pos + 2], 16)
        pos += 2
        field_id = (b0 >> 3) & 0x1F
        wire_type = b0 & 0x07
        fname = FIELD_NAMES.get(bucket_idx, {}).get(field_id, f"field_{field_id}")
        key_tuple = (bucket_idx, field_id)

        if wire_type == WT_FALSE:
            val: Any = False
        elif wire_type == WT_TRUE:
            val = True
        elif wire_type == WT_ENUM:
            val = int(hex_str[pos : pos + 2], 16)
            pos += 2
        elif wire_type == WT_FLOAT10:
            val = int(hex_str[pos : pos + 2], 16) / 10.0
            pos += 2
        elif wire_type == WT_VARINT:
            v0 = int(hex_str[pos : pos + 2], 16)
            pos += 2
            if v0 & 0x80:
                v1 = int(hex_str[pos : pos + 2], 16)
                pos += 2
                val = ((v0 & 0x7F) << 8) | v1
            else:
                val = v0
        elif wire_type == WT_STR:
            slen = int(hex_str[pos : pos + 2], 16)
            pos += 2
            enc_bytes = bytes.fromhex(hex_str[pos : pos + slen * 2])
            pos += slen * 2
            val = decrypt_castle_string(enc_bytes, field_id, init_ts_ms)
        elif wire_type == WT_RAW:
            if key_tuple in RAW_SH_BITMASK_FIELDS:
                val, pos, _ = decode_sh_bitmask(hex_str, pos)
            elif key_tuple in RAW_LL_PAIR_FIELDS:
                val, pos, _ = decode_ll_pair(hex_str, pos)
            elif key_tuple in RAW_BL_PAIR_FIELDS:
                w1 = int(hex_str[pos : pos + 4], 16)
                w2 = int(hex_str[pos + 4 : pos + 8], 16)
                pos += 8
                s1 = w1 - 0x10000 if w1 & 0x8000 else w1
                s2 = w2 - 0x10000 if w2 & 0x8000 else w2
                val = [s1, s2]
            elif key_tuple in RAW_WL_HASH_FIELDS:
                cnt = int(hex_str[pos : pos + 2], 16)
                hval = hex_str[pos + 2 : pos + 10]
                pos += 10
                val = {"count": cnt, "murmur3_hex": hval}
            elif key_tuple in RAW_RO_STR_FIELDS:
                u = int(hex_str[pos : pos + 2], 16)
                pos += 2
                if u == 0:
                    val = ""
                else:
                    slen = int(hex_str[pos : pos + u * 2], 16)
                    pos += u * 2
                    enc_bytes = bytes.fromhex(hex_str[pos : pos + slen * 2])
                    pos += slen * 2
                    val = decrypt_castle_string(enc_bytes, field_id, init_ts_ms)
            elif key_tuple in RAW_ML_ARRAY_FIELDS:
                cnt = int(hex_str[pos : pos + 2], 16)
                pos += 2
                arr = []
                for _i in range(cnt):
                    iv = int(hex_str[pos : pos + 12], 16)
                    pos += 12
                    arr.append(iv / 1000.0)
                val = arr
            elif key_tuple in RAW_RL_FLOAT_FIELDS:
                iv = int(hex_str[pos : pos + 12], 16)
                pos += 12
                val = iv / 1000.0
            elif key_tuple in RAW_FIXED_LEN_FIELDS:
                nbytes = RAW_FIXED_LEN_FIELDS[key_tuple]
                val = hex_str[pos : pos + nbytes * 2]
                pos += nbytes * 2
            else:
                raise ValueError(
                    f"Unknown WT_RAW field ({bucket_idx}, {field_id}) at pos {pos}"
                )
        else:
            raise ValueError(f"Unknown wire_type {wire_type} at pos {pos}")

        entries.append(
            {
                "field_id": field_id,
                "name": fname,
                "wire_type": wire_type,
                "value": val,
                "raw_tlv_hex": hex_str[entry_start:pos],
            }
        )
    return entries, pos


def encode_tlv_entry(entry: dict[str, Any], bucket_idx: int, init_ts_ms: int) -> str:
    """Encode a single TLV entry `(field_id, wire_type, value)` into hex."""
    field_id = int(entry["field_id"]) & 0x1F
    wire_type = int(entry["wire_type"]) & 0x07
    val = entry["value"]
    hdr = f"{(field_id << 3) | wire_type:02x}"
    key_tuple = (bucket_idx, field_id)

    if wire_type in (WT_FALSE, WT_TRUE):
        return hdr
    if wire_type == WT_ENUM:
        return hdr + f"{int(val) & 0xFF:02x}"
    if wire_type == WT_FLOAT10:
        return hdr + f"{round(float(val) * 10) & 0xFF:02x}"
    if wire_type == WT_VARINT:
        r = int(val) & 0x7FFF
        if r <= 127:
            return hdr + f"{r:02x}"
        return hdr + f"{0x8000 | r:04x}"
    if wire_type == WT_STR:
        return hdr + encrypt_castle_string_co(str(val), field_id, init_ts_ms)
    if wire_type == WT_RAW:
        if key_tuple in RAW_SH_BITMASK_FIELDS:
            return hdr + encode_sh_bitmask([bool(x) for x in val])
        if key_tuple in RAW_LL_PAIR_FIELDS:
            return hdr + encode_ll_pair([int(x) for x in val])
        if key_tuple in RAW_BL_PAIR_FIELDS:
            return hdr + encode_bl_pair([int(x) for x in val])
        if key_tuple in RAW_WL_HASH_FIELDS:
            cnt = int(val["count"]) & 0xFF
            hval = str(val["murmur3_hex"]).zfill(8)[:8]
            return hdr + f"{cnt:02x}{hval}"
        if key_tuple in RAW_RO_STR_FIELDS:
            max_len = RAW_RO_STR_FIELDS[key_tuple]
            return hdr + encrypt_castle_string_ro(str(val), field_id, init_ts_ms, max_len)
        if key_tuple in RAW_ML_ARRAY_FIELDS:
            parts = [f"{len(val) & 0xFF:02x}"]
            for x in val:
                parts.append(f"{round(float(x) * 1000) & 0xFFFFFFFFFFFF:012x}")
            return hdr + "".join(parts)
        if key_tuple in RAW_RL_FLOAT_FIELDS:
            return hdr + f"{round(float(val) * 1000) & 0xFFFFFFFFFFFF:012x}"
        if key_tuple in RAW_FIXED_LEN_FIELDS:
            return hdr + str(val)
        raise ValueError(f"Unknown WT_RAW field {key_tuple}")
    raise ValueError(f"Unknown wire_type {wire_type}")


def decode_castle_token(token: str) -> dict[str, Any]:
    """Completely decrypt and dissect a Castle.io request token (`B`)."""
    raw_bytes = b64url_decode(token)
    outer_hex = raw_bytes.hex()
    qx = outer_hex[:2]
    unxored = cu_xor_hex(outer_hex[2:], qx)
    len_check = int(unxored[-2:], 16)
    t_hex = unxored[:-2]
    if (len(t_hex) & 0xFF) != len_check:
        raise ValueError(
            f"Outer length checksum mismatch: {len(t_hex) & 0xFF} != {len_check}"
        )

    gs = t_hex[:2]
    if gs != "0d":
        raise ValueError(f"Unexpected outer header Gs: {gs!r} (expected '0d')")
    pad_len = int(t_hex[2:4], 16)
    cipher_bytes = bytes.fromhex(t_hex[4:])
    dec_bytes = xxtea_decrypt(cipher_bytes, OUTER_XXTEA_KEY)
    if pad_len:
        dec_bytes = dec_bytes[:-pad_len]
    inner_hex = dec_bytes.hex()

    init_ts_enc = inner_hex[0:12]
    init_ts_ms, init_ts_key = decode_xu_timestamp(init_ts_enc)
    version_hex = inner_hex[12:16]
    pk_body = bytes.fromhex(inner_hex[16:80]).decode("ascii", errors="replace")
    pk = "pk_" + pk_body
    cid = inner_hex[80:112]

    step1_hex = di_xor_hex(inner_hex[112:], cid, 8, cid[9])
    mint_ts_enc = step1_hex[0:12]
    mint_ts_ms, mint_ts_key = decode_xu_timestamp(mint_ts_enc)
    payload_hex = di_xor_hex(step1_hex[12:], mint_ts_enc, 4, mint_ts_enc[3])

    pos = 0
    buckets: dict[int, dict[str, Any]] = {}
    for b_idx in range(5):
        hdr = int(payload_hex[pos : pos + 4], 16)
        pos += 4
        tag = (hdr >> 5) & 0x7FF
        fcount = hdr & 0x1F
        entries, pos = parse_bucket_fields(b_idx, fcount, payload_hex, pos, init_ts_ms)
        buckets[b_idx] = {
            "tag": tag,
            "field_count": fcount,
            "entries": entries,
        }

    # DOM Event stream `u = qj(Fj())`
    events_byte_len = int(payload_hex[pos : pos + 4], 16)
    pos += 4
    events_hex = payload_hex[pos : pos + events_byte_len * 2]
    pos += events_byte_len * 2

    ev_version = int(events_hex[0:2], 16) if len(events_hex) >= 6 else None
    ev_count = int(events_hex[2:6], 16) if len(events_hex) >= 6 else 0
    decoded_events = decode_dom_events(events_hex)

    # Remaining is Uj(n, Ov(), xv(), Ws()) + "ff"
    uj_and_trailer = payload_hex[pos:]
    if not uj_and_trailer.endswith("ff"):
        raise ValueError(f"Expected 0xff trailer, got {uj_and_trailer[-2:]!r}")
    uj_hex = uj_and_trailer[:-2]

    uj_hdr = int(uj_hex[0:6], 16)
    qs_val = (uj_hdr >> 20) & 0xF
    uj_ver = (uj_hdr >> 16) & 0xF
    ov_mask = uj_hdr & 0xFFFF
    ov_flags = [bool((ov_mask >> (15 - i)) & 1) for i in range(15)]

    ws_len = int(uj_hex[-2:], 16)
    ws_hex = uj_hex[-2 - ws_len * 2 : -2]
    ws_counts = list(bytes.fromhex(ws_hex))

    xv_hex = uj_hex[6 : -2 - ws_len * 2]
    xv_bytes = list(bytes.fromhex(xv_hex))
    xv_decoded = [decode_minifloat_byte(b) for b in xv_bytes]

    return {
        "token_len_chars": len(token),
        "raw_byte_len": len(raw_bytes),
        "qx": qx,
        "init_ts_key": init_ts_key,
        "mint_ts_key": mint_ts_key,
        "pad_len": pad_len,
        "init_ts_ms": init_ts_ms,
        "init_ts_enc": init_ts_enc,
        "mint_ts_ms": mint_ts_ms,
        "mint_ts_enc": mint_ts_enc,
        "delta_ms": mint_ts_ms - init_ts_ms,
        "version_hex": version_hex,
        "pk": pk,
        "cid": cid,
        "buckets": buckets,
        "events": {
            "byte_len": events_byte_len,
            "version": ev_version,
            "count": ev_count,
            "raw_hex": events_hex,
            "items": decoded_events,
        },
        "behavior": {
            "qs": qs_val,
            "version": uj_ver,
            "ov_mask_hex": f"{ov_mask:04x}",
            "ov_flags": ov_flags,
            "xv_count": len(xv_bytes),
            "xv_NonNull_count": sum(1 for x in xv_decoded if x is not None),
            "xv_raw_hex": xv_hex,
            "xv_bytes": xv_bytes,
            "xv_decoded": xv_decoded,
            "ws_counts": ws_counts,
        },
    }


def encode_castle_token(
    spec: dict[str, Any],
    *,
    init_ts_ms: int | None = None,
    mint_ts_ms: int | None = None,
    pk: str | None = None,
    cid: str | None = None,
    qx_byte: int | None = None,
    init_rand_nibble: int | None = None,
    mint_rand_nibble: int | None = None,
    sync_utc_minute: bool = True,
) -> str:
    """Encode a Castle token specification into a Base64URL request token (`B`)."""
    use_init_ts = int(init_ts_ms if init_ts_ms is not None else spec["init_ts_ms"])
    use_mint_ts = int(mint_ts_ms if mint_ts_ms is not None else spec["mint_ts_ms"])
    use_pk = str(pk if pk is not None else spec.get("pk", DEFAULT_CANVA_PK))
    if not use_pk.startswith("pk_") or len(use_pk) != 35:
        raise ValueError(f"Invalid Castle publishableKey: {use_pk!r}")
    use_cid = str(cid if cid is not None else spec["cid"]).replace("-", "").lower()
    if len(use_cid) != 32:
        raise ValueError(f"Invalid Castle __cid (must be 32 hex chars): {use_cid!r}")

    if init_rand_nibble is None and init_ts_ms is None and "init_ts_key" in spec:
        init_rand_nibble = int(spec["init_ts_key"], 16)
    if mint_rand_nibble is None and mint_ts_ms is None and "mint_ts_key" in spec:
        mint_rand_nibble = int(spec["mint_ts_key"], 16)

    init_ts_enc = encode_xu_timestamp(use_init_ts, init_rand_nibble)
    mint_ts_enc = encode_xu_timestamp(use_mint_ts, mint_rand_nibble)

    # 1. Pack Kj([xT(), LT(), TT(), jT(), kT()])
    kj_parts: list[str] = []
    buckets = spec["buckets"]
    for b_idx in range(5):
        b_data = buckets.get(b_idx) or buckets.get(str(b_idx))
        entries = b_data["entries"]
        fcount = len(entries) & 0x1F
        hdr_val = ((BUCKET_TAGS[b_idx] & 0x7FF) << 5) | fcount
        kj_parts.append(f"{hdr_val:04x}")
        for entry in entries:
            if sync_utc_minute and b_idx == 2 and int(entry["field_id"]) == 4:
                utc_min = datetime.datetime.fromtimestamp(
                    use_init_ts / 1000.0, tz=datetime.timezone.utc
                ).minute
                entry = {**entry, "value": utc_min}
            kj_parts.append(encode_tlv_entry(entry, b_idx, use_init_ts))
    kj_hex = "".join(kj_parts)

    # 2. Pack DOM events `u = qj(Fj())`
    ev_spec = spec["events"]
    if "items" in ev_spec and ev_spec.get("reencode_items"):
        u_hex = encode_dom_events(ev_spec["items"])
    elif "raw_hex" in ev_spec:
        u_hex = str(ev_spec["raw_hex"])
    else:
        u_hex = encode_dom_events(ev_spec.get("items", []))
    u_len_hex = f"{len(u_hex) // 2:04x}"

    # 3. Pack behavior `Uj(n, Ov(), xv(), Ws())` + "ff"
    beh = spec["behavior"]
    ov_flags = beh["ov_flags"]
    ov_mask = 0
    for i, flag in enumerate(ov_flags[:15]):
        if flag:
            ov_mask |= 1 << (15 - i)
    uj_hdr_int = (6 << 20) | (2 << 16) | (ov_mask & 0xFFFF)
    uj_hdr_hex = f"{uj_hdr_int:06x}"

    if "xv_raw_hex" in beh and not beh.get("reencode_xv"):
        xv_hex = str(beh["xv_raw_hex"])
    elif "xv_bytes" in beh and not beh.get("reencode_xv"):
        xv_hex = "".join(f"{b & 0xFF:02x}" for b in beh["xv_bytes"])
    else:
        xv_hex = "".join(f"{encode_minifloat_byte(v):02x}" for v in beh["xv_decoded"])

    ws_counts = [int(x) & 0xFF for x in beh["ws_counts"]]
    ws_hex = "".join(f"{x:02x}" for x in ws_counts) + f"{len(ws_counts) & 0xFF:02x}"

    payload_hex = f"{kj_hex}{u_len_hex}{u_hex}{uj_hdr_hex}{xv_hex}{ws_hex}ff"

    # 4. Double rotated nibble-XOR (`di`)
    inner_di = di_xor_hex(payload_hex, mint_ts_enc, 4, mint_ts_enc[3])
    outer_di = di_xor_hex(mint_ts_enc + inner_di, use_cid, 8, use_cid[9])

    pk_hex = use_pk[3:].encode("ascii").hex()
    full_inner_hex = f"{init_ts_enc}2901{pk_hex}{use_cid}{outer_di}"

    # 5. Outer XXTEA (`bi`) + `0d` header + padding byte
    plain_bytes = bytes.fromhex(full_inner_hex)
    cipher_bytes = xxtea_encrypt(plain_bytes, OUTER_XXTEA_KEY)
    pad_len = len(cipher_bytes) - len(plain_bytes)
    t_hex = f"0d{pad_len:02x}{cipher_bytes.hex()}"

    # 6. Outer `Qx` nibble-XOR + Base64URL
    if qx_byte is not None:
        qx_hex = f"{qx_byte & 0xFF:02x}"
    elif init_ts_ms is None and mint_ts_ms is None and "qx" in spec:
        qx_hex = str(spec["qx"])
    else:
        qx_hex = f"{random.randint(0, 255):02x}"

    len_byte_hex = f"{len(t_hex) & 0xFF:02x}"
    final_hex = qx_hex + cu_xor_hex(t_hex + len_byte_hex, qx_hex)
    return b64url_encode(bytes.fromhex(final_hex))


PROFILE_PATH = Path(__file__).resolve().parent / "castle_chrome_profile.json"
_CACHED_PROFILE: dict[str, Any] | None = None

# Indices in `xv()` (224 floats) that hold `performance.now()` timestamps in ms
# relative to `init_ts_ms`:
#   - 6: Pl($i.fn) (first interaction timestamp)
#   - 53: Kl.bn (first mousemove timestamp)
#   - 54: Kl.wn (last mousemove timestamp)
#   - 202, 203, 205..208, 210, 211: Oo.fn / So.fn interaction timestamps
XV_PERF_NOW_INDICES = {6, 53, 54, 202, 203, 205, 206, 207, 208, 210, 211}


def load_golden_profile(profile_path: Path | None = None) -> dict[str, Any]:
    """Load the captured Golden Chrome 156 Castle profile JSON."""
    global _CACHED_PROFILE
    target = profile_path or PROFILE_PATH
    if profile_path is None and _CACHED_PROFILE is not None:
        return copy.deepcopy(_CACHED_PROFILE)
    data = json.loads(target.read_text(encoding="utf-8"))
    if profile_path is None:
        _CACHED_PROFILE = data
    return copy.deepcopy(data)


def generate_castle_cid(rng: random.Random | None = None) -> str:
    """Generate a 32-hex UUIDv4 string matching Castle's `pi()` (`__cuid`)."""
    r = rng or random
    chars = []
    for ch in "xxxxxxxxxxxx4xxxyxxxxxxxxxxxxxxx":
        v = r.randint(0, 15)
        if ch == "x":
            chars.append(f"{v:x}")
        elif ch == "y":
            chars.append(f"{(v & 0x3) | 0x8:x}")
        else:
            chars.append(ch)
    return "".join(chars)


# Curated real Windows Direct3D11 ANGLE GPU strings + matching WebGPU architectures
HARDWARE_GPU_POOL: list[tuple[str, str, str]] = [
    (
        "Google Inc. (Intel)",
        "ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E92) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "gen-9",
    ),
    (
        "Google Inc. (Intel)",
        "ANGLE (Intel, Intel(R) UHD Graphics 730 (0x00004692) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "gen-12lp",
    ),
    (
        "Google Inc. (Intel)",
        "ANGLE (Intel, Intel(R) UHD Graphics 770 (0x00004680) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "gen-12lp",
    ),
    (
        "Google Inc. (Intel)",
        "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "gen-12lp",
    ),
    (
        "Google Inc. (NVIDIA)",
        "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 (0x00001F82) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "turing",
    ),
    (
        "Google Inc. (NVIDIA)",
        "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002504) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "ampere",
    ),
    (
        "Google Inc. (NVIDIA)",
        "ANGLE (NVIDIA, NVIDIA GeForce RTX 3070 (0x00002484) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "ampere",
    ),
    (
        "Google Inc. (NVIDIA)",
        "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 (0x00002882) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "ada",
    ),
    (
        "Google Inc. (AMD)",
        "ANGLE (AMD, AMD Radeon(TM) Graphics (0x00001638) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "GCN-5",
    ),
    (
        "Google Inc. (AMD)",
        "ANGLE (AMD, AMD Radeon RX 6600 (0x000073FF) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "rdna-2",
    ),
]

# Curated realistic (hardwareConcurrency, deviceMemory_GB) pairs
# Note: Chromium caps navigator.deviceMemory at 8 (or 16) GB and Castle encodes it
# as WT_FLOAT10 (1 byte = round(val * 10) & 0xFF, max 25.5).
HARDWARE_CPU_RAM_POOL: list[tuple[int, int]] = [
    (8, 8),
    (8, 16),
    (12, 8),
    (12, 16),
    (16, 16),
    (20, 16),
    (24, 16),
]

# Curated realistic Windows desktop (screen_w, screen_h, avail_h, inner_w, outer_w, inner_h, outer_h)
HARDWARE_SCREEN_POOL: list[tuple[int, int, int, int, int, int, int]] = [
    (1920, 1080, 1032, 1904, 1920, 929, 1080),
    (1920, 1080, 1040, 1904, 1920, 937, 1080),
    (2560, 1440, 1392, 2544, 2560, 1289, 1440),
    (1536, 864, 816, 1520, 1536, 713, 864),
    (1366, 768, 720, 1350, 1366, 617, 768),
]


def derive_account_persona(cid: str) -> dict[str, Any]:
    """Derive a deterministic, physically realistic hardware persona from `cid` (`__cuid`).

    Guarantees that:
      1. The same Canva account (`__cuid`) always reports the exact same GPU, CPU cores,
         RAM, screen/window dimensions, Canvas hashes, Audio sum, and storage UUIDs
         across every invite (zero intra-account device churn).
      2. Different Canva accounts (`__cuid`s) receive distinct hardware personas
         (eliminating inter-account fingerprint clustering).
      3. Both Castle (`B`) and Canva Fingerprint (`F`) stay 100% synchronized.
    """
    clean_cid = cid.replace("-", "").lower()
    seed_bytes = hashlib.sha256(f"castle-persona-v1:{clean_cid}".encode("utf-8")).digest()
    prng = random.Random(int.from_bytes(seed_bytes[:8], "big"))

    webgl_vendor, webgl_renderer, webgpu_arch = prng.choice(HARDWARE_GPU_POOL)
    cores, mem_gb = prng.choice(HARDWARE_CPU_RAM_POOL)
    sw, sh, avail_h, in_w, out_w, in_h, out_h = prng.choice(HARDWARE_SCREEN_POOL)

    canvas_text_hash = f"{prng.getrandbits(32):08x}"
    canvas_circles_hash = f"{prng.getrandbits(32):08x}"
    tm1 = round(1879048.192 + prng.randint(-1500, 1500) * 0.125, 3)
    tm2 = round(3427515.704 + prng.randint(-2500, 2500) * 0.125, 3)
    audio_base_latency = prng.randint(2550, 2950)

    offline_audio_sum = 111.12097277571843 + prng.uniform(-0.085, 0.085)
    c1_h1 = prng.randint(-2000000000, 2000000000)
    c1_h2 = prng.randint(-2000000000, 2000000000)
    c2_sha1 = hashlib.sha256(f"c2-1:{clean_cid}".encode("utf-8")).hexdigest()
    c2_sha2 = hashlib.sha256(f"c2-2:{clean_cid}".encode("utf-8")).hexdigest()

    idb_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"canva-rrs-idb-{clean_cid}"))
    ls_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"canva-rrsid-{clean_cid}"))

    return {
        "cid": clean_cid,
        "webgl_vendor": webgl_vendor,
        "webgl_renderer": webgl_renderer,
        "webgpu_arch": webgpu_arch,
        "hardware_concurrency": cores,
        "device_memory": mem_gb,
        "screen_dims_b": [sw, sw, sh, avail_h],
        "screen_dims_f": [sw, sh, sw, avail_h],
        "window_dims": [in_w, out_w, in_h, out_h],
        "outer_minus_inner": [out_w - in_w, out_h - in_h],
        "canvas_text_hash": canvas_text_hash,
        "canvas_circles_hash": canvas_circles_hash,
        "text_metrics_samples": [tm1, tm2],
        "audio_base_latency": audio_base_latency,
        "offline_audio_sum": offline_audio_sum,
        "canvas1_hashes_f": [False, c1_h1, c1_h2],
        "canvas2_sha256_f": [False, c2_sha1, c2_sha2],
        "rrs_idb_id": idb_uuid,
        "rrsid": ls_uuid,
    }


def apply_account_persona_to_castle_spec(spec: dict[str, Any], persona: dict[str, Any]) -> None:
    """Apply a deterministic hardware persona to a Castle (`B`) token specification in-place."""
    buckets = spec["buckets"]
    b0 = buckets.get(0) or buckets.get("0")
    for entry in b0["entries"]:
        fid = int(entry["field_id"])
        if fid == 3:
            entry["value"] = float(persona["device_memory"])
        elif fid == 4:
            entry["value"] = list(persona["screen_dims_b"])
        elif fid == 6:
            entry["value"] = int(persona["hardware_concurrency"])
        elif fid == 13:
            entry["value"] = str(persona["canvas_text_hash"])
        elif fid == 18:
            entry["value"] = str(persona["canvas_circles_hash"])
        elif fid == 19:
            entry["value"] = str(persona["webgl_renderer"])

    b1 = buckets.get(1) or buckets.get("1")
    for entry in b1["entries"]:
        if int(entry["field_id"]) == 24:
            entry["value"] = list(persona["outer_minus_inner"])

    b2 = buckets.get(2) or buckets.get("2")
    for entry in b2["entries"]:
        fid = int(entry["field_id"])
        if fid == 11:
            entry["value"] = int(persona["audio_base_latency"])
        elif fid == 16:
            entry["value"] = list(persona["text_metrics_samples"])
        elif fid == 18:
            entry["value"] = list(persona["window_dims"])

    b3 = buckets.get(3) or buckets.get("3")
    for entry in b3["entries"]:
        fid = int(entry["field_id"])
        if fid == 2:
            entry["value"] = str(persona["webgpu_arch"])
        elif fid == 26:
            entry["value"] = str(persona["webgl_renderer"])


def jitter_behavior_xv_ws(
    beh: dict[str, Any],
    delta_ms: int,
    rng: random.Random,
) -> None:
    """Apply organic per-request human jitter to the 224 `xv()` minifloats and 11 `Ws()` counts.

    Preserves all internal mathematical invariants:
      - `0 < first_ev_ms < Kl.bn (xv[53]) < Kl.wn (xv[54]) <= delta_ms`
      - Correlated percentile / min-mean-max groups scale together so monotonicity holds
      - `pu` ratios stay in `[0.0625, 1.0]` and `du` metrics stay `>= 1.125`
    """
    xv_dec = list(beh["xv_decoded"])

    # 1. Scale performance.now() timestamps to fit [0, delta_ms]
    first_ev_ms = max(120.0, min(delta_ms * 0.36, delta_ms - 450.0)) * rng.uniform(0.92, 1.08)
    bn_ms = max(first_ev_ms + 45.0, delta_ms * 0.46 * rng.uniform(0.93, 1.07))
    wn_ms = max(bn_ms + 90.0, min(delta_ms - 35.0, delta_ms * 0.91 * rng.uniform(0.95, 1.03)))

    # 2. Group scale factors to preserve min <= median <= p90 <= p95 <= p99 <= max
    vel_scale = rng.uniform(0.86, 1.16)
    dist_scale = rng.uniform(0.85, 1.18)
    key_scale = rng.uniform(0.88, 1.14)

    for idx, val in enumerate(xv_dec):
        if val is None or idx in XV_PERF_NOW_INDICES:
            continue
        # Clamped floor constants (0.0 or 1/16 = 0.0625 in tail 212..223) stay stable
        if val == 0.0 or idx >= 212:
            continue
        if val > 1.0:
            # du minifloat (> 1.0): scale by correlated group + subtle individual jitter
            grp = vel_scale if idx < 110 else (dist_scale if idx < 175 else key_scale)
            new_val = val * grp * rng.uniform(0.97, 1.03)
            xv_dec[idx] = max(1.125, min(65500.0, new_val))
        else:
            # pu minifloat (in (0, 1.0]): subtle jitter within [0.0625, 1.0]
            if val < 1.0:
                new_val = val * rng.uniform(0.90, 1.10)
                xv_dec[idx] = max(0.0625, min(0.9375, new_val))

    for idx in (6, 202, 203, 205, 206, 207, 208, 210, 211):
        if idx < len(xv_dec) and xv_dec[idx] is not None:
            xv_dec[idx] = first_ev_ms
    if len(xv_dec) > 54:
        xv_dec[53] = bn_ms
        xv_dec[54] = wn_ms

    beh["xv_decoded"] = xv_dec
    beh["reencode_xv"] = True

    # 3. Jitter Ws() log2 event counters (keydowns, keyups, clicks=2, mousemoves, focus)
    ws = list(beh.get("ws_counts", [20, 23, 2, 0, 23, 0, 0, 3, 0, 0, 0]))
    if len(ws) >= 8:
        kd = max(12, min(38, int(round(ws[0] * key_scale + rng.randint(-2, 3)))))
        ws[0] = kd
        ws[1] = kd + rng.randint(2, 5)
        ws[2] = 2  # 2 clicks (email input + invite button)
        ws[4] = max(15, min(45, int(round(ws[4] * dist_scale + rng.randint(-3, 4)))))
        ws[7] = rng.choice([2, 3, 3, 4])
    beh["ws_counts"] = ws


def mint_castle_token(
    *,
    pk: str = DEFAULT_CANVA_PK,
    cid: str | None = None,
    init_ts_ms: int | None = None,
    mint_ts_ms: int | None = None,
    page_age_ms: int | None = None,
    hostname: str | None = None,
    user_agent: str | None = None,
    warm: bool = True,
    persona: bool = True,
    rng: random.Random | None = None,
) -> str:
    """Mint a fresh, dynamic Castle.io request token (`B`) purely in Python.

    When `persona=True` (default), derives a deterministic per-account hardware
    profile (GPU, CPU cores, RAM, screen/window dims, Canvas/Audio hashes) from
    `cid` (`__cuid`) so each Canva account has a distinct, persistent machine
    identity synchronized with `mint_f_token()`, while `jitter_behavior_xv_ws()`
    randomizes the 224 mouse/keyboard behavioral metrics on every request.
    """
    r = rng or random
    profile = load_golden_profile()
    spec = profile["spec_warm"] if warm else profile["spec_cold"]

    now_ms = int(time.time() * 1000)
    use_mint_ts = int(mint_ts_ms if mint_ts_ms is not None else now_ms)
    if init_ts_ms is not None:
        use_init_ts = int(init_ts_ms)
    else:
        if page_age_ms is not None:
            age = int(page_age_ms)
        elif warm:
            age = r.randint(5200, 14500)
        else:
            age = r.randint(900, 2400)
        use_init_ts = use_mint_ts - age

    delta_ms = max(250, use_mint_ts - use_init_ts)
    use_cid = (cid.replace("-", "").lower() if cid else generate_castle_cid(r))

    if persona:
        acc_persona = derive_account_persona(use_cid)
        apply_account_persona_to_castle_spec(spec, acc_persona)

    # Update optional overrides in buckets (user_agent in sL[0][12] & sL[4][9], hostname in sL[2][5])
    buckets = spec["buckets"]
    if user_agent is not None:
        b0 = buckets.get(0) or buckets.get("0")
        for entry in b0["entries"]:
            if int(entry["field_id"]) == 12:
                entry["value"] = user_agent
        b4 = buckets.get(4) or buckets.get("4")
        for entry in b4["entries"]:
            if int(entry["field_id"]) == 9:
                entry["value"] = user_agent
    if hostname is not None:
        b2 = buckets.get(2) or buckets.get("2")
        for entry in b2["entries"]:
            if int(entry["field_id"]) == 5:
                entry["value"] = hostname

    if warm:
        # Jitter DOM events slightly while keeping realistic invite dialog flow
        ev_items = copy.deepcopy(spec["events"]["items"])
        for ev in ev_items:
            if ev.get("ei") == 22:  # pause
                ev["extra"] = [r.randint(1, 3)]
        spec["events"] = {
            "items": ev_items,
            "reencode_items": True,
        }
        jitter_behavior_xv_ws(spec["behavior"], delta_ms, r)

    return encode_castle_token(
        spec,
        init_ts_ms=use_init_ts,
        mint_ts_ms=use_mint_ts,
        pk=pk,
        cid=use_cid,
        qx_byte=r.randint(0, 255),
        init_rand_nibble=r.randint(0, 15),
        mint_rand_nibble=r.randint(0, 15),
        sync_utc_minute=True,
    )


# --- Canva Fingerprint Token (`F`, webpack module 421141 / chunk 23004) ------

F_ATTRIBUTE_NAMES = [
    "KHd_appVersion",
    "LHd_offlineAudioSum",
    "MHd_productSub",
    "NHd_canvas1Hashes",
    "OHd_colorPixelDepth",
    "PHd_colorGamut",
    "QHd_cookieEnabled",
    "RHd_nanFloatByte3",
    "SHd_hardwareConcurrency",
    "THd_deviceMemory",
    "UHd_devicePixelRatio",
    "VHd_doNotTrack",
    "WHd_buildID",
    "XHd_indexedDbRrsId",
    "YHd_languages",
    "ZHd_localStorageRrsId",
    "$Hd_oscpu",
    "aId_pdfViewerEnabled",
    "bId_platform",
    "cId_screenDims",
    "dId_timezoneOffset",
    "eId_touchSupport",
    "fId_userAgent",
    "gId_vendor",
    "hId_webglVendorRenderer",
    "iId_canvas2Sha256",
    "jId_mediaDevices",
    "kId_navigatorProtoKeys",
    "lId_permissionsState",
    "mId_pluginsSha256",
    "nId_storageIndexedDb",
    "oId_intlTimeZone",
    "qId_timestampMs",
]


def decode_f_token(f_token: str) -> dict[str, Any]:
    """Decode Canva's `F` fingerprint token (webpack module 421141, `qId`)."""
    outer_json = base64.b64decode(f_token.encode("ascii")).decode("utf-8")
    c, perm, b_enc, version = json.loads(outer_json)
    n = len(b_enc)
    unshuffled = [""] * n
    for shuffled_pos, orig_idx in enumerate(perm):
        unshuffled[orig_idx] = b_enc[shuffled_pos]

    raw_strings: list[str] = []
    e = int(c)
    for h, b64_item in enumerate(unshuffled):
        raw_bytes = base64.b64decode(b64_item.encode("ascii"))
        u16_tuple = struct.unpack(f"<{len(raw_bytes) // 2}H", raw_bytes)
        chars = [chr((u - h - e) % 65535) for u in reversed(u16_tuple)]
        s = "".join(chars)
        raw_strings.append(s)
        e = (e + len(s)) % 65535

    attributes = {
        F_ATTRIBUTE_NAMES[i] if i < len(F_ATTRIBUTE_NAMES) else f"attr_{i}": s
        for i, s in enumerate(raw_strings)
    }
    return {
        "c": int(c),
        "permutation": list(perm),
        "version": int(version),
        "raw_strings": raw_strings,
        "ts_ms": int(raw_strings[32]) if len(raw_strings) > 32 and raw_strings[32].isdigit() else None,
        "attributes": attributes,
    }


def encode_f_token(
    raw_strings: list[str],
    *,
    c: int | None = None,
    permutation: list[int] | None = None,
    version: int = 3,
    rng: random.Random | None = None,
) -> str:
    """Encode 33 raw attribute strings into Canva's `F` fingerprint token (`qId`)."""
    r = rng or random
    n = len(raw_strings)
    use_c = int(c if c is not None else r.randint(0, 65534 - n))

    b_enc: list[str] = []
    e = use_c
    for h, f_str in enumerate(raw_strings):
        # Reverse string and shift charCode by (h + e) % 65535
        k_vals = [(ord(f_str[m]) + h + e) % 65535 for m in range(len(f_str) - 1, -1, -1)]
        e = (e + len(f_str)) % 65535
        buf = struct.pack(f"<{len(k_vals)}H", *k_vals)
        b_enc.append(base64.b64encode(buf).decode("ascii"))

    if permutation is not None:
        perm = list(permutation)
        shuffled_b = [b_enc[orig_idx] for orig_idx in perm]
    else:
        perm = list(range(n))
        shuffled_b = list(b_enc)
        for idx in range(n - 1, 0, -1):
            swap_idx = r.randint(0, idx)
            shuffled_b[idx], shuffled_b[swap_idx] = shuffled_b[swap_idx], shuffled_b[idx]
            perm[idx], perm[swap_idx] = perm[swap_idx], perm[idx]

    outer = json.dumps([use_c, perm, shuffled_b, int(version)], separators=(",", ":"))
    return base64.b64encode(outer.encode("ascii")).decode("ascii")


def mint_f_token(
    *,
    cid: str | None = None,
    ts_ms: int | None = None,
    user_agent: str | None = None,
    rrs_idb_id: str | None = None,
    rrsid: str | None = None,
    persona: bool = True,
    rng: random.Random | None = None,
) -> str:
    """Mint a fresh Canva `F` fingerprint token (webpack module 421141) in pure Python.

    When `persona=True` and `cid` (`__cuid`) is provided, applies the exact same
    deterministic per-account hardware persona (`derive_account_persona(cid)`) used
    by `mint_castle_token()`, keeping `B` and `F` 100% synchronized on GPU, CPU cores,
    RAM, screen dimensions, Canvas/Audio hashes, and IndexedDB/localStorage UUIDs.
    """
    r = rng or random
    prof = load_golden_profile()
    mda_strings = list(prof["f_mda_strings"])

    if cid:
        clean_cid = cid.replace("-", "").lower()
        if persona:
            acc_p = derive_account_persona(clean_cid)
            mda_strings[1] = str(acc_p["offline_audio_sum"])
            mda_strings[3] = json.dumps(acc_p["canvas1_hashes_f"], separators=(",", ":"))
            mda_strings[8] = str(acc_p["hardware_concurrency"])
            mda_strings[9] = str(acc_p["device_memory"])
            mda_strings[13] = json.dumps(rrs_idb_id or acc_p["rrs_idb_id"])
            mda_strings[15] = json.dumps(rrsid or acc_p["rrsid"])
            mda_strings[19] = json.dumps(acc_p["screen_dims_f"], separators=(",", ":"))
            mda_strings[24] = json.dumps(
                [acc_p["webgl_vendor"], acc_p["webgl_renderer"]], separators=(",", ":")
            )
            mda_strings[25] = json.dumps(acc_p["canvas2_sha256_f"], separators=(",", ":"))
        else:
            idb_uuid = rrs_idb_id or str(uuid.uuid5(uuid.NAMESPACE_DNS, f"canva-rrs-idb-{clean_cid}"))
            ls_uuid = rrsid or str(uuid.uuid5(uuid.NAMESPACE_DNS, f"canva-rrsid-{clean_cid}"))
            mda_strings[13] = json.dumps(idb_uuid)
            mda_strings[15] = json.dumps(ls_uuid)
    else:
        if rrs_idb_id:
            mda_strings[13] = json.dumps(rrs_idb_id)
        if rrsid:
            mda_strings[15] = json.dumps(rrsid)

    if user_agent is not None:
        app_ver = user_agent[8:] if user_agent.startswith("Mozilla/") else user_agent
        mda_strings[0] = json.dumps(app_ver)
        mda_strings[22] = json.dumps(user_agent)

    use_ts = int(ts_ms if ts_ms is not None else time.time() * 1000)
    raw_strings = mda_strings[:32] + [str(use_ts)]
    return encode_f_token(raw_strings, rng=r)



def _cli() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Castle.io (`B` token) Dissector, Decoder, and Pure-Python Minter"
    )
    parser.add_argument("--decode", metavar="TOKEN", help="Decode a Castle token into JSON")
    parser.add_argument(
        "--mint",
        action="store_true",
        help="Mint a fresh Castle request token (default if no flags given)",
    )
    parser.add_argument("--cold", action="store_true", help="Mint a cold token (no DOM events)")
    parser.add_argument("--cid", help="Custom 32-hex __cuid cookie value")
    parser.add_argument("--pk", default=DEFAULT_CANVA_PK, help="Castle publishableKey")
    parser.add_argument("--age-ms", type=int, help="Simulated page age in milliseconds")
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify bit-exact round-trip on golden Chrome tokens and fresh mint",
    )
    args = parser.parse_args()

    if args.decode:
        decoded = decode_castle_token(args.decode.strip())
        print(json.dumps(decoded, indent=2, ensure_ascii=False))
        return

    if args.verify:
        prof = load_golden_profile()
        t_cold = prof["token_cold"]
        t_warm = prof["token_warm"]
        rt_cold = encode_castle_token(decode_castle_token(t_cold), sync_utc_minute=False)
        rt_warm = encode_castle_token(decode_castle_token(t_warm), sync_utc_minute=False)
        fresh = mint_castle_token(pk=args.pk, cid=args.cid, page_age_ms=args.age_ms)
        dec_fresh = decode_castle_token(fresh)
        print(
            json.dumps(
                {
                    "cold_bit_exact": rt_cold == t_cold,
                    "warm_bit_exact": rt_warm == t_warm,
                    "fresh_len": len(fresh),
                    "fresh_delta_ms": dec_fresh["delta_ms"],
                    "fresh_events": dec_fresh["events"]["count"],
                    "fresh_xv_non_null": dec_fresh["behavior"]["xv_NonNull_count"],
                },
                indent=2,
            )
        )
        return

    token = mint_castle_token(
        pk=args.pk,
        cid=args.cid,
        page_age_ms=args.age_ms,
        warm=not args.cold,
    )
    print(token)


if __name__ == "__main__":
    _cli()

