async () => {
  // Re-require the Castle module, wrap configure to capture the pk the app uses,
  // then trigger the invite-token path. Also mint a token to confirm shape.
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["hook_castle_" + Math.random()], {}, (re) => { req = re; }]);
  const mod = req("236954");
  const out = { captured: null };

  const origConfigure = mod.configure;
  mod.configure = function (opts) {
    out.captured = opts;  // { pk: ... }
    return origConfigure.apply(this, arguments);
  };

  // Mint a token directly; createRequestToken needs configure to have run.
  // The app configures lazily via module 345081's class, so instantiate it.
  try {
    const cls = req("345081");
    out.clsKeys = Object.keys(cls || {});
  } catch (e) { out.clsErr = String(e); }

  // Try minting now (will use whatever config the app already set).
  try {
    const tok = await mod.createRequestToken();
    out.token = { len: String(tok).length, head: String(tok).slice(0, 50) };
  } catch (e) {
    out.mintErr = String(e).slice(0, 120);
  }
  return out;
}
