(id) => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["dump_mod_" + Math.random()], {}, (re) => { req = re; }]);
  let s = "";
  try { s = req.m[id].toString(); } catch (e) { return { err: String(e) }; }
  return { id, len: s.length, src: s };
}
