() => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["find_minter_x"], {}, (re) => { req = re; }]);
  const ids = Object.keys(req.m);
  const res = { createReq: [], assessHeader: [], grecapUse: [], riskWord: [] };
  for (const id of ids) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    if (s.indexOf("createbrandinvitations") !== -1) res.createReq.push(id);
    if (s.indexOf("requestriskscoring") !== -1) res.assessHeader.push(id);
    if (s.indexOf("grecaptcha") !== -1 || s.indexOf("enterprise.execute") !== -1) res.grecapUse.push(id);
    if (s.indexOf("riskAssessment") !== -1 || s.indexOf("RiskToken") !== -1 || s.indexOf("deviceToken") !== -1) res.riskWord.push(id);
  }
  return {
    createReq: res.createReq.slice(0, 10),
    assessHeader: res.assessHeader.slice(0, 10),
    grecapUse: res.grecapUse.slice(0, 10),
    riskWord: res.riskWord.slice(0, 10),
  };
}
