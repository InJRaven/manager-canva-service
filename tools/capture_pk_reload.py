"""Capture the Castle publishableKey by wrapping module 236954's configure
BEFORE the app configures it, via an init script applied across a reload.

    run from tools/:  uv run python capture_pk_reload.py
"""
import json

import invite_lib as L

# Patch webpack module 236954.configure the moment the module registers, by
# polling for the module table right after load and before the app's lazy init.
HOOK = r"""
(() => {
  try {
    const stash = (window.__pk_capture = window.__pk_capture || {});
    const chunk = window.webpackChunk_canva_web;
    if (!chunk) return "no-chunk";
    let req = null;
    chunk.push([["pk_hook_early"], {}, (re) => { req = re; }]);
    const mod = req("236954");
    if (!mod || stash.wrapped) return "already";
    const orig = mod.configure;
    mod.configure = function (opts) { stash.pk = opts && opts.pk; return orig.apply(this, arguments); };
    stash.wrapped = true;
    return "wrapped";
  } catch (e) { return "err " + String(e); }
})()
"""


def main():
    p, ctx, page = L.connect()
    try:
        # Reload, then immediately install the hook and poll for configure to fire.
        page.reload(wait_until="commit")
        for _ in range(60):
            r = page.evaluate(HOOK)
            pk = page.evaluate("() => (window.__pk_capture && window.__pk_capture.pk) || null")
            if pk:
                print(json.dumps({"hook": r, "pk": pk}, ensure_ascii=False))
                return
            page.wait_for_timeout(500)
        print(json.dumps({"pk": None, "note": "configure not observed in 30s"}))
    finally:
        p.stop()


if __name__ == "__main__":
    main()
