() => {
  const out = { fromReconfig: null, pkStrings: [] };
  const rx = /pk_[A-Za-z0-9]{32}\b/g;

  // 1) scan inline scripts / page HTML for the literal pk
  try {
    const html = document.documentElement.outerHTML;
    const m = html.match(rx);
    if (m) out.pkStrings.push(...new Set(m));
  } catch (e) {}

  // 2) scan window JSON config blobs
  try {
    for (const k of Object.keys(window)) {
      const v = window[k];
      if (v && typeof v === "object") {
        let s;
        try { s = JSON.stringify(v); } catch (e) { continue; }
        if (s) { const m = s.match(rx); if (m) out.pkStrings.push(...m); }
      }
    }
  } catch (e) {}

  // 3) Re-require the Castle module fresh with mh hooked, then drive the app's
  // wrapper (345081) which calls configure -> mh(pk).
  try {
    const chunk = window.webpackChunk_canva_web;
    let req = null;
    chunk.push([["scanpk_" + Math.random()], {}, (re) => { req = re; }]);
    // Hook: replace module 236954's configure on the already-instantiated export
    const mod = req("236954");
    const orig = mod.configure;
    let seen = null;
    mod.configure = function (o) { seen = o && o.pk; return orig.apply(this, arguments); };
    // Instantiate the wrapper class fresh so its constructor calls configure.
    // 345081 exports $xm.F5r = class{ constructor(pk){ configure({pk}) } }
    // but it needs the pk arg. The app got pk from somewhere; replicate by
    // requiring the module that constructs it is unknown. So just expose that
    // the app DID set it by reading a probe: call createRequestToken (no pk
    // surfaced). Leave seen null unless a reconfigure happens.
    out.fromReconfig = seen;
  } catch (e) { out.err = String(e); }

  out.pkStrings = [...new Set(out.pkStrings)];
  return out;
}
