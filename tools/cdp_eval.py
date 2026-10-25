"""Run a JS expression (from a file) in the live Canva people page over CDP.

    uv run python tools/cdp_eval.py <js-file> [arg-json]

Prints the JSON result. The JS file must evaluate to a function; arg-json (if
given) is passed as its single argument.
"""
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

PORT = 9333


def main():
    js = Path(sys.argv[1]).read_text(encoding="utf-8")
    arg = json.loads(sys.argv[2]) if len(sys.argv) > 2 else None
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        pages = [pg for pg in b.contexts[0].pages if "settings/people" in pg.url]
        if not pages:
            print(json.dumps({"err": "no people page open"}))
            return 1
        page = pages[0]
        res = page.evaluate(js, arg)
        print(json.dumps(res, indent=1, ensure_ascii=False)[:6000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
