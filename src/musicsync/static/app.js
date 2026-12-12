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
