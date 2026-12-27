/* Read-only companion: navigation and display filters work; mutations do not. */
window.GARMIN_READ_ONLY = true;
(() => {
  const selectors = [
    "#a-refresh", "#a-add", "#a-del", "#g-add", ".g-del", "#f-save", "#gen", "#del",
    "#mode", "#r-gen", "#an-backfill", ".h-check", ".h-del", ".h-add", ".h-sugg",
    ".j-dot", "#j-note", "#am-save", ".am-modal", ".g-modal",
  ].join(",");
  function enforce() {
    document.querySelectorAll(selectors).forEach(el => {
      if ("disabled" in el) el.disabled = true;
      if (el.getAttribute("aria-disabled") !== "true") el.setAttribute("aria-disabled", "true");
      el.title = "Read-only snapshot. Use the app on your Mac to make changes.";
    });
    document.querySelectorAll('a[href="/settings"]').forEach(el => { el.hidden = true; });
    document.querySelectorAll('a[href="/"]').forEach(el => {
      if (el.textContent.includes("Coach")) el.textContent = "Dashboard";
    });
  }
  for (const event of ["click", "input", "change", "submit"]) {
    document.addEventListener(event, e => {
      if (e.target.closest(selectors) || event === "submit") {
        e.preventDefault();
        e.stopImmediatePropagation();
      }
    }, true);
  }
  document.addEventListener("DOMContentLoaded", () => {
    enforce();
    new MutationObserver(enforce).observe(document.body, {childList: true, subtree: true});
    fetch("/api/snapshot").then(r => {
      if (!r.ok) throw new Error("Snapshot metadata unavailable");
      return r.json();
    }).then(meta => {
      const stamp = document.getElementById("snapshot-stamp");
      stamp.textContent = `Read-only • Captured ${new Date(meta.captured_at).toLocaleString()} • Garmin data through ${meta.garmin_fetched_at || "unknown"}. “Today”, streaks and advice are as of ${meta.as_of_date}, not live.`;
    }).catch(() => {
      document.getElementById("snapshot-stamp").textContent = "Read-only snapshot. Freshness unavailable; do not treat these readings as current.";
    });
  });
})();
