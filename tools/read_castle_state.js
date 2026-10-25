async () => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["castle_state_" + Math.random()], {}, (re) => { req = re; }]);
  const mod = req("236954");
  const out = { modKeys: Object.keys(mod) };

  // Re-configure with a sentinel so we can read back where pk is stored, then
  // restore. Instead of guessing internals, wrap createRequestToken's closure:
  // call configure with a probe and diff. Simpler: Castle stores pk in a module
  // closure, exposed only via configure(). Trigger a fresh configure capture by
  // temporarily replacing it and invoking the app's token path once.
  let captured = null;
  const orig = mod.configure;
  mod.configure = function (opts) { captured = opts; return orig.apply(this, arguments); };

  // Force the app to reconfigure: instantiate the wrapper class 345081 with a
  // re-read of its injected pk is not reachable, so instead call the known
  // config module. Try requiring modules that import 345081 and call it.
  // Fallback: mint a token (confirms live) and report.
  let token = null, mintErr = null;
  try { const t = await mod.createRequestToken(); token = { len: String(t).length, head: String(t).slice(0, 40) }; }
  catch (e) { mintErr = String(e).slice(0, 120); }

  mod.configure = orig;
  out.captured = captured;
  out.token = token;
  out.mintErr = mintErr;
  return out;
}
