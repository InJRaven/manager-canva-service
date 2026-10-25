() => {
  const q = (re) => [...document.querySelectorAll("button,a,[role=button]")]
    .filter(el => re.test((el.textContent || "") + (el.getAttribute("aria-label") || "")))
    .map(el => ({ tag: el.tagName, txt: (el.textContent || "").trim().slice(0, 40), aria: el.getAttribute("aria-label") }))
    .slice(0, 8);
  return {
    url: location.href,
    inviteButtons: q(/invite people|invite/i),
    emailInputs: [...document.querySelectorAll("input")]
      .map(i => ({ type: i.type, ph: i.placeholder, name: i.name, aria: i.getAttribute("aria-label") }))
      .filter(i => /email/i.test((i.ph || "") + (i.aria || "") + (i.name || "")))
      .slice(0, 6),
  };
}
