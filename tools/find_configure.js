() => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["find_cfg_" + Math.random()], {}, (re) => { req = re; }]);
  const hits = [];
  for (const id of Object.keys(req.m)) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    // calls like X.configure({...}) or createRequestToken usage
    const idx = s.indexOf(".configure(");
    if (idx !== -1 && /castle|requestToken|antibot|pk|publishable|window\.c\b/i.test(s)) {
      hits.push({ id, around: s.slice(Math.max(0, idx - 120), idx + 180) });
    }
    if (s.indexOf("createRequestToken") !== -1 && id !== "236954" && s.length < 50000) {
      const j = s.indexOf("createRequestToken");
      hits.push({ id, kind: "uses-crt", around: s.slice(Math.max(0, j - 100), j + 120) });
    }
  }
  return { count: hits.length, hits: hits.slice(0, 12) };
}
