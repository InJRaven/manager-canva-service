async () => {
  // In the live page the Castle VM is already configured. Mint a token the same
  // way the app does, and surface the request-token endpoint + any config.
  const out = {};
  // The token the create flow attaches as "B" is castle_request_token. Find a
  // global handle to the configured instance.
  const g = window;
  const names = Object.keys(g).filter(k => /castle|_csl|antibot|_ab/i.test(k));
  out.winNames = names;
  // Look through webpack for the configure({ ... }) args actually used at init.
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["castle_live_" + Math.random()], {}, (re) => { req = re; }]);
  for (const id of Object.keys(req.m)) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    if (/castle_request_token|c\.castle\.io|castle\.io|publishableKey|requestToken/i.test(s)) {
      const endpoints = s.match(/https?:\/\/[a-z0-9.\/_-]*castle[a-z0-9.\/_-]*/gi) || [];
      const pkLike = s.match(/pk_[A-Za-z0-9]{6,}|publishableKey["'\s:]+["'][^"']+["']/g) || [];
      if (endpoints.length || pkLike.length) out[id] = { endpoints: endpoints.slice(0, 3), pkLike: pkLike.slice(0, 3) };
    }
  }
  return out;
}
