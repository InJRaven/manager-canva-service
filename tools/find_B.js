() => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["find_B_" + Math.random()], {}, (re) => { req = re; }]);
  const ids = Object.keys(req.m);
  const res = { tokenArr: [], attest: [], provBtype: [], wasm: [], bundle122775: [] };
  for (const id of ids) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    // The token block entries are {A:"B"|"F"|"I", B:<token>}. Look for the code
    // that builds a provider result tagged "B" (the Canva attestation token).
    if (/["']B["']\s*[,:]/.test(s) && /provider|token|assess|attest/i.test(s) && s.length < 60000) res.provBtype.push(id);
    if (/attestation|deviceToken|integrity|signals/i.test(s)) res.attest.push(id);
    if (/WebAssembly|wasm|\.instantiate|instantiateStreaming/i.test(s)) res.wasm.push(id);
    if (/toDataURL|getImageData|webgl|getParameter|OfflineAudio|AudioContext/i.test(s)) res.tokenArr.push(id);
  }
  return {
    attest: res.attest.slice(0, 15),
    provBtype: res.provBtype.slice(0, 15),
    wasm: res.wasm.slice(0, 15),
    fingerprintish: res.tokenArr.slice(0, 15),
    totalModules: ids.length,
  };
}
