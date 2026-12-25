// Every page works as plain HTML; this adds copying, reading charts, and changes without a reload.
const post = (form, extra) => {
  const body = new FormData(form);
  for (const [k, v] of Object.entries(extra || {})) body.set(k, v);
  return fetch(form.action, { method: "POST", body, headers: { accept: "application/json, text/html" } });
};

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch {
    const t = document.createElement("textarea"); t.value = text; document.body.append(t); t.select();
    const ok = document.execCommand("copy"); t.remove(); return ok;
  }
}
document.addEventListener("click", async (e) => {
  const too = e.target.closest("[data-copy-too]");
  if (too) copyText(too.dataset.copyToo).then((ok) => { document.querySelector("[data-copied]").textContent = ok ? "Code copied" : ""; });
  // back from the other site, the next thing to do is Next: it takes over as the main button
  const open = e.target.closest("[data-open]"), next = open && open.closest(".step")?.querySelector("[data-next]");
  if (next) setTimeout(() => { open.classList.remove("main"); next.classList.add("main"); }, 400);
  const b = e.target.closest("[data-copy]");
  if (!b) return;
  const label = b.querySelector("span");
  label.dataset.was ||= label.textContent;
  label.textContent = await copyText(b.dataset.copy) ? "Copied" : "Select it";
  clearTimeout(b.timer);
  b.timer = setTimeout(() => { label.textContent = label.dataset.was; }, 1600);
});

// Moving on before a page change has faded in is fine, not an error.
for (const ev of ["pagereveal", "pageswap"]) addEventListener(ev, (e) => { for (const p of ["ready", "finished", "updateCallbackDone"]) e.viewTransition?.[p]?.catch(() => {}); });

// A picture that fails to load is dropped, so the letter underneath shows.
const dropBroken = (img) => { if (img.closest(".art, .glow")) img.remove(); };
document.addEventListener("error", (e) => { if (e.target instanceof HTMLImageElement) dropBroken(e.target); }, true);
document.querySelectorAll(".art img, .glow img").forEach((img) => { if (img.complete && !img.naturalWidth) dropBroken(img); });

// A running sync: asks the server every 3 seconds, reloads the page when the run ends.
const live = document.querySelector("[data-live]");
if (live) {
  const set = (k, text) => { const el = live.querySelector(`[data-${k}]`); if (el && el.textContent !== text) el.textContent = text; };
  const tick = async () => {
    let p;
    try { p = await (await fetch("/api/progress", { cache: "no-store" })).json(); } catch { return setTimeout(tick, 6000); }
    if (!p.running) return location.reload();
    set("phase", p.phase + (p.dry ? " (preview)" : ""));
    set("detail", p.detail || ""); set("count", p.count || ""); set("eta", p.eta || "");
    set("route", p.route === "mac" ? "Through your Mac" : "Backup route (official API)");
    const bar = live.querySelector("[data-bar]");
    if (p.total) { bar.max = p.total; bar.value = p.done || 0; } else bar.removeAttribute("value");
    setTimeout(tick, 3000);
  };
  setTimeout(tick, 3000);
}

// Setup: keys are checked in place, so nothing pasted is lost when one is wrong.
document.querySelectorAll("form[data-keys]").forEach((form) => {
  const box = form.querySelector("[data-error]"), button = form.querySelector("button");
  form.addEventListener("input", () => {   // both boxes filled: checking them is the next thing to do
    if (![...form.querySelectorAll("input")].every((i) => i.value.trim())) return;
    form.closest(".step")?.querySelector("[data-open]")?.classList.remove("main"); button.classList.add("main");
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    button.setAttribute("aria-busy", "true"); box.hidden = true;
    let r;
    try { r = await (await post(form)).json(); } catch { r = { error: "Music sync didn’t answer. Try again." }; }
    if (r.to) return location.assign(r.to);
    button.removeAttribute("aria-busy");
    box.children[0].textContent = r.error || "That didn’t work. Try again.";
    box.children[1].textContent = r.detail || "";
    box.hidden = false;
  });
});

// Setup: waits for the approval on Google's page and goes on by itself.
const poll = document.querySelector("[data-poll]");
if (poll) {
  let wait = Math.max(5, +poll.dataset.poll) * 1000;
  const ask = async () => {
    try {
      const { state } = await (await fetch("/setup/google-poll", { method: "POST" })).json();
      if (state === "over") return location.assign("/setup");
      if (state === "slow") wait += 5000;
    } catch { /* offline for a moment: ask again */ }
    setTimeout(ask, wait);
  };
  setTimeout(ask, wait);
}

// Library: a switch or a choice is saved without leaving the page. If saving fails, the page reloads and shows the truth.
document.addEventListener("submit", async (e) => {
  const form = e.target;
  if (form.matches("[data-toggle]")) {
    e.preventDefault();
    const b = form.querySelector(".toggle"), on = b.getAttribute("aria-pressed") !== "true";
    b.setAttribute("aria-pressed", on);
    form.closest(".pl").classList.toggle("is-off", !on);
    try { if (!(await post(form, { on: on ? "1" : "0" })).ok) location.reload(); } catch { location.reload(); }
  } else if (form.matches("[data-choose]")) {
    e.preventDefault();
    const card = form.closest(".rv"), choice = e.submitter ? e.submitter.value : "";
    form.querySelectorAll("button").forEach((b) => b.setAttribute("aria-busy", "true"));
    try { if (!(await post(form, { choice })).ok) return location.reload(); } catch { return location.reload(); }
    card.classList.add("leaving");
    setTimeout(() => {
      const next = card.nextElementSibling || card.previousElementSibling;
      card.remove();
      if (!next) return location.reload();
      const left = document.querySelectorAll(".rv").length, lead = document.querySelector("[data-lead]");
      lead.textContent = `${left} ${left === 1 ? "song" : "songs"} left here. Pick the same recording.`;
      document.querySelectorAll(".count, .seg .n").forEach((n) => { if (/^\d+$/.test(n.lastChild.textContent.trim())) n.lastChild.textContent = Math.max(0, +n.lastChild.textContent - 1); });
      next.querySelector("button").focus({ preventScroll: true });
    }, 180);
  }
});
document.addEventListener("click", (e) => {   // a tap anywhere on a match picks it
  if (!e.target.closest("button")) e.target.closest(".picks > li")?.querySelector("button").click();
});
const find = document.querySelector("[data-find]");
if (find) {
  find.hidden = false;
  const input = find.querySelector("input");
  input.addEventListener("input", () => {
    const q = input.value.trim().toLowerCase();
    document.querySelectorAll(".pl").forEach((p) => { p.hidden = !p.dataset.name.includes(q); });
    document.querySelectorAll("main > section").forEach((s) => { s.hidden = !s.querySelector(".pl:not([hidden])"); });
    document.querySelector("[data-none]").hidden = !!document.querySelector(".pl:not([hidden])");
  });
}

// Settings: a link to a folded row opens it.
const openTarget = () => {
  const el = location.hash.length > 1 && document.getElementById(location.hash.slice(1));
  if (el && el.matches("details")) { el.open = true; el.scrollIntoView({ block: "center" }); }
};
addEventListener("hashchange", openTarget); openTarget();

// Column charts: point, tap or use the arrow keys to read one column. The same values are in the table under "Numbers".
const charts = (root) => root.querySelectorAll("[data-chart]").forEach((chart) => {
  const hits = [...chart.querySelectorAll(".hit")], tip = chart.querySelector(".tip"), svg = chart.querySelector(".plot > svg");
  const [value, label, note] = tip.children;
  let at = -1;
  const show = (i) => {
    if (i === at || !hits[i]) return;
    at = i;
    const d = hits[i].dataset;
    value.textContent = d.text; label.textContent = d.label; note.textContent = d.note || "";
    tip.hidden = false;
    chart.classList.add("reading");
    chart.querySelectorAll(".col").forEach((c) => c.classList.toggle("on", +c.dataset.i === i));
    const box = svg.getBoundingClientRect(), left = box.left - chart.getBoundingClientRect().left + box.width * d.mid / 100;
    const gap = 12, w = tip.offsetWidth;   // beside the column, so it never covers it
    tip.style.left = `${Math.max(0, left + gap + w <= chart.clientWidth ? left + gap : left - gap - w)}px`;
  };
  const hide = () => { at = -1; tip.hidden = true; chart.classList.remove("reading"); };
  const read = (e) => {
    const box = svg.getBoundingClientRect();
    show(Math.min(hits.length - 1, Math.max(0, Math.floor((e.clientX - box.left) / box.width * hits.length))));
  };
  svg.addEventListener("pointermove", read);
  svg.addEventListener("pointerdown", read);
  svg.addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") hide(); });
  svg.addEventListener("pointercancel", hide);   // the finger is scrolling the page
  document.addEventListener("pointerdown", (e) => { if (!svg.contains(e.target)) hide(); });
  chart.addEventListener("keydown", (e) => {
    const to = { ArrowRight: at + 1, ArrowLeft: at < 0 ? hits.length - 1 : at - 1, Home: 0, End: hits.length - 1 }[e.key];
    if (e.key === "Escape") return hide();
    if (to === undefined) return;
    e.preventDefault();
    show(Math.min(hits.length - 1, Math.max(0, to)));
  });
  chart.addEventListener("blur", hide);
});
charts(document);

// Stats: another range changes the page in place, so you keep reading where you were.
const swap = async (url, push) => {
  const main = document.querySelector("main");
  main.setAttribute("aria-busy", "true");
  try {
    const page = new DOMParser().parseFromString(await (await fetch(url)).text(), "text/html").querySelector("main");
    if (!page.querySelector("[data-swap]")) throw 0;
    const put = () => { main.replaceChildren(...page.childNodes); main.removeAttribute("aria-busy"); charts(main); };
    if (document.startViewTransition && !matchMedia("(prefers-reduced-motion: reduce)").matches) document.startViewTransition(put); else put();
    if (push) history.pushState({ swap: 1 }, "", url);
  } catch { location.assign(url); }
};
document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-swap]");
  if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button) return;
  e.preventDefault();
  swap(a.href.split("#")[0], true);
});
if (document.querySelector("[data-swap]")) addEventListener("popstate", () => swap(location.href, false));
