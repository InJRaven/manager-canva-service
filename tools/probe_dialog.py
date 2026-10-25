"""Open the invite dialog, fill the email, dump role-selector controls, then
close without confirming. Survey-only — finds how to pick brand designer in-UI.

    run from tools/:  uv run python probe_dialog.py
"""
import json
from pathlib import Path

import invite_lib as L

EMAIL = "datpham03.work@gmail.com"


def main():
    js = Path("probe_dialog_role.js").read_text(encoding="utf-8")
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
        page.wait_for_timeout(800)
        res = page.evaluate(js)
        print(json.dumps(res, indent=1, ensure_ascii=False))
        # Close dialog via Escape to avoid sending anything.
        page.keyboard.press("Escape")
    finally:
        p.stop()


if __name__ == "__main__":
    main()
