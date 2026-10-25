() => {
  // In the open invite dialog, find the role dropdown trigger (shows the
  // current role, e.g. "Team member") so we can click it before confirming.
  const all = [...document.querySelectorAll("button,[role=button],[role=combobox],[aria-haspopup]")];
  const triggers = all
    .map(e => ({ tag: e.tagName, role: e.getAttribute("role"),
                 haspopup: e.getAttribute("aria-haspopup"),
                 expanded: e.getAttribute("aria-expanded"),
                 txt: (e.textContent || "").trim().slice(0, 40) }))
    .filter(e => /team member|team brand designer|member|designer/i.test(e.txt));
  return { triggers: triggers.slice(0, 20) };
}
