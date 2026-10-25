() => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["trace_pk_" + Math.random()], {}, (re) => { req = re; }]);
  const hits = [];
  for (const id of Object.keys(req.m)) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    // modules that require 345081 (the Castle wrapper class holder)
    if (/__web_req__\(345081\)|__webpack_require__\(345081\)/.test(s)) {
      // find where F5r / the class is instantiated with an arg
      const m = s.match(/new\s+\w+\([^)]{0,60}\)/g) || [];
      const pk = s.match(/pk_[A-Za-z0-9]+/g) || [];
      const cfg = s.match(/(publishableKey|castlePk|CASTLE_PK|canvaCastle)[^,;]{0,80}/gi) || [];
      hits.push({ id, len: s.length, news: m.slice(0, 5), pk: pk.slice(0, 3), cfg: cfg.slice(0, 3) });
    }
  }
  return { count: hits.length, hits: hits.slice(0, 10) };
}
