() => {
  // configure() validated pk (pk_ + 32 chars) and stored it at Vs.En inside the
  // Castle module closure. We can't name Vs from outside, but we CAN re-call
  // configure with a Proxy that reports what pk is already set — no. Instead,
  // mint a token the app way and also brute-read: wrap createRequestToken is not
  // needed. The reliable path: call mod.configure again is guarded by throw on
  // bad pk only; a call with the SAME object isn't available.
  //
  // Simplest reliable read: the token request POSTs pk to Castle's wUrl. But
  // Castle may be cookie-mode. So read Vs.En by scanning the module's function
  // source for the closure var and evaluating it via the module's own scope is
  // impossible from outside.
  //
  // Practical capture: re-wrap configure, then force a reconfigure by requiring
  // the app's Castle client holder and calling its load path again.
  const chunk = window.webpackChunk_canva_web;
  let req = null;
  chunk.push([["readpk_" + Math.random()], {}, (re) => { req = re; }]);
  const mod = req("236954");
  const out = {};

  // Wrap configure to capture the next call's pk.
  const orig = mod.configure;
  mod.configure = function (opts) { try { window.__pk = opts && opts.pk; } catch (e) {} return orig.apply(this, arguments); };

  // Force a reconfigure: call configure directly with the pk Castle already
  // holds is unknown. BUT configure is idempotent-safe; the app calls it with
  // its pk. Trigger the app path by requiring module 681408's presenter which
  // builds the Castle2Client (which calls configure via 345081 wrapper).
  out.step = "wrapped";
  return out;
}
