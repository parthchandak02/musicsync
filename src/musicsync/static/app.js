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

// Live sync line (Home, Playlists): asks the server every 3 seconds, reloads the page when the run ends.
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
    bar.hidden = !p.total; bar.max = p.total || 1; bar.value = p.done || 0;
    setTimeout(tick, 3000);
  };
  setTimeout(tick, 3000);
}
