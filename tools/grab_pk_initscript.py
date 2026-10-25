"""Capture Castle publishableKey using an init script that runs BEFORE Canva's
own JS on reload. The script busy-polls the webpack module table and wraps
module 236954.configure the instant it exists, so the app's one-time configure
call is captured (the guard resets in a fresh page context after reload).

    run from tools/:  uv run python grab_pk_initscript.py
"""
import json

import invite_lib as L

INIT = r"""
(() => {
  window.__pkcap = { pk: null, wrapped: false, tries: 0 };
  const tick = () => {
    try {
      window.__pkcap.tries++;
      const chunk = window.webpackChunk_canva_web;
      if (chunk && !window.__pkcap.wrapped) {
        let req = null;
        chunk.push([["pk_init_" + Math.random()], {}, (re) => { req = re; }]);
        let mod = null;
        try { mod = req && req("236954"); } catch (e) {}
        if (mod && mod.configure) {
          const orig = mod.configure;
          mod.configure = function (opts) { window.__pkcap.pk = opts && opts.pk; return orig.apply(this, arguments); };
          window.__pkcap.wrapped = true;
        }
      }
    } catch (e) { window.__pkcap.err = String(e); }
    if (!window.__pkcap.pk) setTimeout(tick, 15);
  };
  tick();
})();
"""

READ = "() => window.__pkcap || null"


def main():
    p, ctx, page = L.connect()
    try:
        page.add_init_script(INIT)
        page.reload(wait_until="domcontentloaded")
        # Trigger presenter init that calls configure: go to people + open dialog.
        for _ in range(40):
            st = page.evaluate(READ)
            if st and st.get("pk"):
                print(json.dumps({"pk": st["pk"], "tries": st.get("tries")}, ensure_ascii=False))
                return
            page.wait_for_timeout(500)
        # nudge: open invite dialog to force assess/Castle client
        try:
            page.get_by_role("button", name="Invite people").first.click()
            page.wait_for_timeout(3000)
        except Exception:
            pass
        st = page.evaluate(READ)
        print(json.dumps({"state": st}, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
