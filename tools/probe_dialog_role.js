() => {
  // After the invite dialog is open: list role selectors + comboboxes so we
  // can pick "Team brand designer" before confirming.
  const texts = (els) => [...els].map(e => ({
    tag: e.tagName,
    role: e.getAttribute("role"),
    txt: (e.textContent || "").trim().slice(0, 50),
    aria: e.getAttribute("aria-label"),
  })).slice(0, 15);
  return {
    comboboxes: texts(document.querySelectorAll("[role=combobox],[role=listbox],select,[aria-haspopup]")),
    roleButtons: texts([...document.querySelectorAll("button,[role=button]")]
      .filter(e => /team member|brand designer|member|designer|role/i.test(e.textContent || ""))),
  };
}
