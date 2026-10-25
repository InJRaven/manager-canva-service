"""P0 survey: read-only snapshot of Canva settings pages through the real
browser opened by p0_cdp_capture.py (attached over CDP).

    uv run python tools/p0_probe.py [name=url ...]

Writes screenshots/p0_<name>.png and .txt (gitignored; may contain emails).
"""
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "screenshots"
PORT = 9333
DEFAULT_PAGES = {
    "home": "https://www.canva.com/",
    "account": "https://www.canva.com/settings/your-account",
    "billing": "https://www.canva.com/settings/billing-and-plans",
    "people": "https://www.canva.com/settings/people",
    "team": "https://www.canva.com/settings/team-details",
}


def main():
    pages = dict(arg.split("=", 1) for arg in sys.argv[1:]) or DEFAULT_PAGES
    OUT_DIR.mkdir(exist_ok=True)
    with sync_playwright() as p:
        cdp = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        ctx = cdp.contexts[0]
        page = ctx.new_page()
        for name, url in pages.items():
            started = time.time()
            page.goto(url, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            elapsed = time.time() - started
            page.screenshot(path=str(OUT_DIR / f"p0_{name}.png"), full_page=True)
            text = page.locator("body").inner_text()
            (OUT_DIR / f"p0_{name}.txt").write_text(f"URL: {page.url}\n\n{text}", encoding="utf-8")
            print(f"{name}: {page.url} ({elapsed:.1f}s, {len(text)} chars)")
        page.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
