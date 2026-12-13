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
