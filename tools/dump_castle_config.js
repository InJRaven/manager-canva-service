() => {
  // Read the live Castle config object (Vs, returned by ph()) from the browser
  // VM so we can replicate every field in Node. We can't name Vs, but configure
  // mutates it; we re-call configure with a Proxy that records reads is hard.
  // Instead: the module exposes nothing, so snapshot by diffing a fresh mint's
  // internal state is not reachable. Practical: re-require module, call an
  // internal? No. We dump what we CAN: the options the app passed to configure.
  //
  // We already wrapped configure earlier to catch pk. Here we also stash the
  // FULL opts object the app used, by wrapping configure and forcing a
  // reconfigure via the wrapper class 345081 with the known pk.
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["cfgdump_" + Math.random()], {}, (re) => { req = re; }]);
  const mod = req("236954");

  let captured = null;
  const orig = mod.configure;
  mod.configure = function (opts) {
    // deep-ish snapshot of opts (skip window/functions)
    const snap = {};
    for (const k in opts) {
      const v = opts[k];
      const t = typeof v;
      snap[k] = (t === "function") ? "[fn]" : (t === "object" && v) ? "[obj]" : v;
    }
    captured = snap;
    return orig.apply(this, arguments);
  };

  // Force reconfigure via the app wrapper: new ($xm.F5r)(pk) calls configure({pk}).
  try {
    const holder = req("345081");
    const F5r = holder.F5r;
    // We don't know pk here if already configured; call with the captured page pk.
    // Scan page for pk literal as fallback.
    const html = document.documentElement.outerHTML;
    const m = html.match(/pk_[A-Za-z0-9]{32}/);
    const pk = m ? m[0] : null;
    if (F5r && pk) new F5r(pk);
  } catch (e) { return { err: String(e) }; }

  return { capturedOpts: captured };
}
