async () => {
  // Mint one fresh Castle token ("B") using the REAL browser's configured
  // Castle VM, via the webpack module. Returns the token string.
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["mintb_" + Math.random()], {}, (re) => { req = re; }]);
  const mod = req("236954");
  const tok = await mod.createRequestToken();
  return String(tok);
}
