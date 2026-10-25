"""P0 survey: record Canva XHR traffic in the real browser (attached over CDP)
so the internal endpoints can be replayed without a browser.

Library use: open a page with ``record(ctx)`` and later ``dump(log, name)``.
Output goes to secrets/p0_net/<name>.json (contains session headers).
"""
import gzip
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "secrets" / "p0_net"
PORT = 9333
BODY_LIMIT = 20000


def _post_text(req):
    raw = req.post_data_buffer
    if raw is None:
        return None
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", "replace")


def record(page):
    log = []

    def on_response(resp):
        req = resp.request
        if req.resource_type not in ("xhr", "fetch") or "canva.com" not in req.url:
            return
        try:
            body = resp.text()[:BODY_LIMIT]
        except Exception:
            body = None
        log.append({
            "method": req.method,
            "url": req.url,
            "status": resp.status,
            "req_headers": req.headers,
            "post_data": _post_text(req),
            "resp_body": body,
        })

    page.on("response", on_response)
    return log


def dump(log, name):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"{name}.json"
    path.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
    return path
