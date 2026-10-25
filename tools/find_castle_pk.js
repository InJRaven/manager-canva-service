() => {
  const out = { pk: [], cookies: document.cookie.split(";").map(c => c.trim().split("=")[0]).filter(k => /cid|cuid|ctst|castle/i.test(k)) };
  // scan window + webpack modules for a Castle publishable key (pk_...)
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["castle_pk_" + Math.random()], {}, (re) => { req = re; }]);
  const seen = new Set();
  for (const id of Object.keys(req.m)) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    const m = s.match(/pk_[A-Za-z0-9]{10,}/g);
    if (m) m.forEach(k => { if (!seen.has(k)) { seen.add(k); out.pk.push({ id, key: k }); } });
    // also capture a configure({...}) call with castle options
    const c = s.match(/configure\(\{[^}]{0,200}\}/);
    if (c && /pk_|publishableKey|castle/i.test(c[0])) out.configureCall = c[0].slice(0, 220);
  }
  return out;
}
