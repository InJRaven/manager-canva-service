() => {
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["find_collector_x"], {}, (re) => { req = re; }]);
  const ids = Object.keys(req.m);
  const res = { assessStruct: [], tokenTypes: [], collect: [], recaptchaExec: [] };
  for (const id of ids) {
    let s = "";
    try { s = req.m[id].toString(); } catch (e) { continue; }
    // the assess request builds payload {C:{...},G:{B:[{A,B}...],F}}
    if (/enterprise\.execute/.test(s)) res.recaptchaExec.push(id);
    // collector likely references "collect" + risk + token array
    if (/collectTokens|collectSignals|getTokens|riskTokens|tokenProviders/i.test(s)) res.collect.push(id);
    // modules that reference requestriskscoring/assess caller (the thing that gathers tokens then posts)
    if (/\.assess\b/.test(s) && /execute|recaptcha|token/i.test(s)) res.assessStruct.push(id);
  }
  return {
    recaptchaExec: res.recaptchaExec.slice(0, 15),
    collect: res.collect.slice(0, 15),
    assessStruct: res.assessStruct.slice(0, 15),
  };
}
