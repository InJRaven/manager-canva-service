"""Open invite dialog, fill email, dump dialog control tree (ordered), close.

    run from tools/:  uv run python probe_dialog2.py
"""
import json
from pathlib import Path

import invite_lib as L

EMAIL = "datpham03.work@gmail.com"


def main():
    js = Path("probe_dialog_tree.js").read_text(encoding="utf-8")
    p, ctx, page = L.connect()
    try:
        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        page.get_by_role("button", name="Invite people").first.click()
        page.wait_for_timeout(1500)
        for sel in ["input[placeholder*='email' i]", "textarea[placeholder*='email' i]"]:
            loc = page.locator(sel)
            if loc.count():
                loc.first.fill(EMAIL)
                break
        page.wait_for_timeout(900)
        print(json.dumps(page.evaluate(js), indent=1, ensure_ascii=False))
        page.keyboard.press("Escape")
    finally:
        p.stop()


if __name__ == "__main__":
    main()
