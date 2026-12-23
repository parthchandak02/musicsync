// Copy buttons: <button data-copy="text">. Everything else is plain HTML.
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-copy]");
  if (!b) return;
  try {
    await navigator.clipboard.writeText(b.dataset.copy);
  } catch {
    const t = document.createElement("textarea"); t.value = b.dataset.copy; document.body.append(t); t.select();
    document.execCommand("copy"); t.remove();
  }
  const label = b.querySelector("span");
  const old = label.textContent;
  b.classList.add("copied"); label.textContent = "Copied";
  setTimeout(() => { b.classList.remove("copied"); label.textContent = old; }, 1600);
});

// Cover art: a picture that fails to load is dropped, so the letter underneath shows.
const dropBroken = (img) => { if (img.closest(".art")) img.remove(); };
document.addEventListener("error", (e) => { if (e.target instanceof HTMLImageElement) dropBroken(e.target); }, true);
document.querySelectorAll(".art img").forEach((img) => { if (img.complete && !img.naturalWidth) dropBroken(img); });

// Live sync line (Home, Playlists): asks the server every 3 seconds, reloads the page when the run ends.
// No total yet: the bar has no value, so it shows as working (a slow sweep) rather than empty.
const live = document.querySelector("[data-live]");
if (live) {
  const $ = (k) => live.querySelector(`[data-${k}]`);
  const tick = async () => {
    let p;
    try { p = await (await fetch("/api/progress", { cache: "no-store" })).json(); } catch { return setTimeout(tick, 6000); }
    if (!p.running) return location.reload();
    $("phase").textContent = p.phase + (p.dry ? " (preview)" : "");
    $("detail").textContent = p.detail || "";
    $("count").textContent = p.count || "";
    $("eta").textContent = p.eta || "";
    $("route").textContent = p.route === "mac" ? "Through your Mac" : "Backup route (official API)";
    const bar = $("bar");
    if (p.total) { bar.max = p.total; bar.value = p.done || 0; } else bar.removeAttribute("value");
    setTimeout(tick, 3000);
  };
  setTimeout(tick, 3000);
}

// Column charts: point, tap or use the arrow keys to read one column. The same values are in the
// table under "Numbers", so nothing here is the only way to a number.
document.querySelectorAll("[data-chart]").forEach((chart) => {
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
