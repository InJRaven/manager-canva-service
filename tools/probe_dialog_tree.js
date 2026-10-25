() => {
  // Dump the invite dialog's interactive controls in DOM order so we can see
  // how the role selector is wired (trigger + options), not the member list.
  const dlg = document.querySelector("[role=dialog]") || document.body;
  const els = [...dlg.querySelectorAll("button,[role=button],[role=combobox],[role=menu],[role=menuitem],[role=listbox],[role=option],input,select,[aria-haspopup],[aria-expanded]")];
  return els.map((e, i) => ({
    i,
    tag: e.tagName,
    role: e.getAttribute("role"),
    haspopup: e.getAttribute("aria-haspopup"),
    expanded: e.getAttribute("aria-expanded"),
    type: e.getAttribute("type"),
    ph: e.getAttribute("placeholder"),
    txt: (e.textContent || "").trim().slice(0, 45),
  })).slice(0, 40);
}
