async (id) => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["dump_chunk_" + Math.random()], {}, (re) => { req = re; }]);
  // Force-load the dynamic chunk, then enumerate any modules it added.
  const before = new Set(Object.keys(req.m));
  try { await req.me(id); } catch (e) { return { err: "me(" + id + ") failed: " + String(e) }; }
  const after = Object.keys(req.m);
  const added = after.filter((k) => !before.has(k));
  const out = { chunkId: id, addedModuleIds: added };
  // Dump the newly added modules' source so we can read the minter.
  out.modules = {};
  for (const k of added) {
    try { out.modules[k] = req.m[k].toString(); } catch (e) { out.modules[k] = "ERR " + e; }
  }
  return out;
}
