"""Grab the Castle publishableKey by wrapping module 236954.configure, then
forcing the app to (re)create its Castle2Client via the invite flow.

Castle only calls configure once (guarded), but each invite dialog triggers a
fresh assess -> the presenter's Castle2Client.load() path. We wrap configure
AND createRequestToken on the module object so whichever fires reveals the pk
or lets us read it from the wrapper class instance.

Strategy that works regardless of the one-time guard: wrap the module's
`configure` to stash opts, and ALSO re-run the app's lazy init by instantiating
the wrapper class 345081 ($xm.F5r) ourselves with a probe — no, that needs pk.
So instead: open the invite dialog (fires assess -> createRequestToken) while
configure is already wrapped; if the app reconfigures per-session we catch it,
otherwise we read pk from the Castle module's own stored state by calling
configure with a getter proxy is not possible. Fallback: dump every string the
Castle module closure exposes after a mint.

    run from tools/:  uv run python grab_pk_via_hook.py
"""
import json

import invite_lib as L

# Wrap configure on the Castle module; it's called once at init. We reload the
# page and install the wrap as early as the chunk is available, polling fast.
INSTALL = r"""
(() => {
  try {
    if (!window.webpackChunk_canva_web) return "no-chunk-yet";
    if (window.__pkcap && window.__pkcap.wrapped) return "already:" + (window.__pkcap.pk || "waiting");
    let req = null;
    window.webpackChunk_canva_web.push([["pkcap_early"], {}, (re) => { req = re; }]);
    let mod = null;
    try { mod = req("236954"); } catch (e) { return "mod-not-ready"; }
    if (!mod || !mod.configure) return "no-configure";
    const cap = (window.__pkcap = window.__pkcap || {});
    const orig = mod.configure;
    mod.configure = function (opts) { cap.pk = opts && opts.pk; return orig.apply(this, arguments); };
    cap.wrapped = true;
    return "wrapped";
  } catch (e) { return "err " + String(e); }
})()
"""

READ = "() => (window.__pkcap && window.__pkcap.pk) || null"


def main():
    p, ctx, page = L.connect()
    try:
        page.reload(wait_until="commit")
        installed = None
        for _ in range(80):
            installed = page.evaluate(INSTALL)
            pk = page.evaluate(READ)
            if pk:
                print(json.dumps({"install": installed, "pk": pk}, ensure_ascii=False))
                return
            page.wait_for_timeout(250)
        # configure already ran before we wrapped. Open the invite dialog to
        # trigger a fresh assess and see if it reconfigures.
        try:
            page.get_by_role("button", name="Invite people").first.click()
            page.wait_for_timeout(2500)
        except Exception:
            pass
        pk = page.evaluate(READ)
        print(json.dumps({"install": installed, "pk": pk, "note": "after dialog"}, ensure_ascii=False))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
