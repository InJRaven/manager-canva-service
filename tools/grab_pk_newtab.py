"""Definitive pk grab: open a NEW tab in the logged-in context, install an init
script (runs before any page script), wrap module 236954.configure, then
navigate to /settings/people so the app configures Castle with the real pk.

    run from tools/:  uv run python grab_pk_newtab.py
"""
import json

import invite_lib as L

INIT = r"""
window.__pkcap = { pk: null, wrapped: false };
(function poll(){
  try {
    var chunk = window.webpackChunk_canva_web;
    if (chunk && !window.__pkcap.wrapped) {
      var req = null;
      chunk.push([["pk_nt_" + Math.random()], {}, function(re){ req = re; }]);
      // Wrap the module factory for 236954 so we patch configure right after it builds.
      if (req && req.m && req.m["236954"] && !req.c) { /* not instantiated yet */ }
      var mod = null;
      try { mod = req("236954"); } catch(e) { mod = null; }
      if (mod && mod.configure && mod.configure.__wrapped !== true) {
        var orig = mod.configure;
        var wrapped = function(opts){ try { window.__pkcap.pk = opts && opts.pk; } catch(e){} return orig.apply(this, arguments); };
        wrapped.__wrapped = true;
        mod.configure = wrapped;
        window.__pkcap.wrapped = true;
      }
    }
  } catch(e) { window.__pkcap.err = String(e); }
  if (!window.__pkcap.pk) setTimeout(poll, 10);
})();
"""


def main():
    p, ctx, _ = L.connect()
    try:
        page = ctx.new_page()
        page.add_init_script(INIT)
        page.goto("https://www.canva.com/settings/people", wait_until="domcontentloaded")
        got = None
        for _ in range(40):
            st = page.evaluate("() => window.__pkcap || null")
            if st and st.get("pk"):
                got = st
                break
            page.wait_for_timeout(500)
        if not got:
            # open invite dialog to force assess -> Castle configure
            try:
                page.get_by_role("button", name="Invite people").first.click()
                page.wait_for_timeout(3000)
            except Exception:
                pass
            got = page.evaluate("() => window.__pkcap || null")
        print(json.dumps(got, ensure_ascii=False))
        page.close()
    finally:
        p.stop()


if __name__ == "__main__":
    main()
