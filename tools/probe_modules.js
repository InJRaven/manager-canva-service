() => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["probe_mod_x1"], {}, (re) => { req = re; }]);
  const ids = Object.keys(req.m);
  const cats = { assessStr: [], brandInvite: [], riskScore: [] };
  for (const id of ids) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    if (s.indexOf("requestriskscoring/assess") !== -1) cats.assessStr.push(id);
    if (s.indexOf("invitation/brand/invitations/create") !== -1) cats.brandInvite.push(id);
    if (/RiskScoring|riskScoring/.test(s) && s.length < 40000) cats.riskScore.push(id);
  }
  return {
    moduleCount: ids.length,
    assessStr: cats.assessStr.slice(0, 10),
    brandInvite: cats.brandInvite.slice(0, 10),
    riskScore: cats.riskScore.slice(0, 10),
  };
}
