() => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["hunt_pk_" + Math.random()], {}, (re) => { req = re; }]);
  const out = { f5rUsers: [], pkStrings: new Set(), castleCfg: [] };
  for (const id of Object.keys(req.m)) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    if (s.indexOf("F5r") !== -1 && id !== "345081") {
      const j = s.indexOf("F5r");
      out.f5rUsers.push({ id, around: s.slice(Math.max(0, j - 80), j + 120) });
    }
    // broad pk hunt: pk_live / pk_test / long base64-ish config keys near "castle"
    const m = s.match(/pk_(?:live|test)_[A-Za-z0-9]+|pk_[A-Za-z0-9]{12,}/g);
    if (m) m.forEach(k => out.pkStrings.add(k));
    if (/castle/i.test(s) && /["'][A-Za-z0-9+/_-]{20,}["']/.test(s) && s.length < 4000) {
      const ks = s.match(/["']([A-Za-z0-9+/_-]{20,})["']/g) || [];
      out.castleCfg.push({ id, sample: ks.slice(0, 3) });
    }
  }
  return { f5rUsers: out.f5rUsers.slice(0, 8), pkStrings: [...out.pkStrings], castleCfg: out.castleCfg.slice(0, 6) };
}
