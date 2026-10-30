"""Account-independent reCAPTCHA Enterprise ('I' token) HTTP Microservice.

Because Canva's reCAPTCHA Enterprise token ('I') is bound ONLY to
`(sitekey, action, origin="https://www.canva.com")` and NOT to any Canva
account cookie (`CAZ` / `__cuid`), a single unauthenticated background
browser tab on `https://www.canva.com/login` can mint fresh 'I' tokens
in ~120ms for ALL accounts and ALL worker machines over HTTP!

Endpoints:
  - GET  /health -> {"status": "ok", ...}
  - GET  /mint-i?action=CREATE_BRAND_INVITATIONS -> {"ok": true, "i_token": "0cAFcWeA...", "elapsed_ms": 120}
  - POST /mint-i {"action": "CREATE_BRAND_INVITATIONS"} -> {"ok": true, "i_token": "0cAFcWeA...", "elapsed_ms": 120}

Usage:
  1. On the host holding the background browser:
       python tools/i_token_server.py --host 0.0.0.0 --port 8787
     (Optional auth token: --api-key SECRET_KEY or env I_TOKEN_API_KEY)
  2. On any client/worker machine (100% browserless, Python + curl_cffi only):
       set CANVA_I_TOKEN_URL=http://<server-ip>:8787/mint-i
       python tools/pure_http_invite.py --brand BAG6XrpQdbQ --email user@example.com --cookies storage_state.json
     Or pass `--i-token-url http://<server-ip>:8787/mint-i` directly.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import invite_lib as L  # noqa: E402

_LOCK = threading.Lock()
_CDP_PORT = 9335
_API_KEY = ""


class ITokenHandler(BaseHTTPRequestHandler):
    def _check_auth(self) -> bool:
        if not _API_KEY:
            return True
        hdr = self.headers.get("Authorization", "")
        x_key = self.headers.get("X-Api-Key", "")
        if hdr == f"Bearer {_API_KEY}" or x_key == _API_KEY:
            return True
        self._send_json(401, {"ok": False, "error": "unauthorized"})
        return False

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok", "cdp_port": _CDP_PORT})
            return
        if parsed.path != "/mint-i":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        if not self._check_auth():
            return

        qs = parse_qs(parsed.query)
        action = (qs.get("action") or [L.RECAPTCHA_ACTION])[0]
        sitekey = (qs.get("sitekey") or [L.RECAPTCHA_SITEKEY])[0]
        self._handle_mint(action=action, sitekey=sitekey)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/mint-i":
            self._send_json(404, {"ok": False, "error": "not_found"})
            return
        if not self._check_auth():
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            data = {}
        action = data.get("action") or L.RECAPTCHA_ACTION
        sitekey = data.get("sitekey") or L.RECAPTCHA_SITEKEY
        self._handle_mint(action=action, sitekey=sitekey)

    def _handle_mint(self, *, action: str, sitekey: str) -> None:
        t0 = time.time()
        with _LOCK:
            tok = L.mint_i_token_cdp(action=action, sitekey=sitekey, port=_CDP_PORT, auto_launch=True)
        elapsed_ms = int((time.time() - t0) * 1000)
        if not tok:
            self._send_json(500, {"ok": False, "error": "mint_i_failed", "elapsed_ms": elapsed_ms})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "action": action,
                "sitekey": sitekey,
                "i_token": tok,
                "elapsed_ms": elapsed_ms,
            },
        )


def main() -> None:
    global _CDP_PORT, _API_KEY
    parser = argparse.ArgumentParser(
        description="Account-independent reCAPTCHA Enterprise ('I' token) HTTP Microservice"
    )
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8787, help="HTTP listen port (default: 8787)")
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=9335,
        help="Background browser CDP port (default: 9335)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("I_TOKEN_API_KEY", ""),
        help="Optional Bearer / X-Api-Key secret",
    )
    args = parser.parse_args()
    _CDP_PORT = args.cdp_port
    _API_KEY = args.api_key

    server = HTTPServer((args.host, args.port), ITokenHandler)
    print(f"[i_token_server] Listening on http://{args.host}:{args.port}/mint-i")

    def _warmup() -> None:
        print(f"[i_token_server] Warming up unauthenticated Canva reCAPTCHA session on CDP port {_CDP_PORT}...")
        tok = L.mint_i_token_cdp(port=_CDP_PORT, auto_launch=True)
        if tok:
            print(f"[i_token_server] Warmup OK! Sample I-token length: {len(tok)} chars.")
        else:
            print("[i_token_server] WARNING: Initial warmup failed; will retry on request.")

    threading.Thread(target=_warmup, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[i_token_server] Shutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
