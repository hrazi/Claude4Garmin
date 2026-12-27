document.getElementById("panel-oura").addEventListener("panelshow", () => {
  const $ = id => document.getElementById(id);
  let data = null, busy = false, hasData = false;
  const number = v => v == null ? "Not recorded" : Number(v).toFixed(1);
  function buttons() {
    $("oura-sync").disabled = busy || !data?.key_available;
    $("oura-ask").disabled = busy || !hasData || !$("oura-consent").checked;
  }
  async function load() {
    const response = await fetch("/api/oura");
    data = await response.json();
    if (!response.ok) throw new Error(data.detail || "Could not read Oura data");
    $("oura-status").textContent = data.last_sync
      ? `Last Bluetooth sync: ${new Date(data.last_sync).toLocaleString()}${data.stale ? " · STALE (over 24 hours)" : ""}.`
      : "No completed Bluetooth history sync yet.";
    const handoff = data.open_health;
    if (handoff) $("oura-status").textContent += ` Open Health handoff: ${handoff.state}${handoff.error ? " · " + handoff.error : ""}.`;
    const battery = data.latest_readings.find(r => r.kind === "battery");
    $("oura-battery").textContent = battery ? `Battery last read: ${battery.value}% at ${new Date(battery.read_at).toLocaleString()}` : "No recent battery reading.";
    $("oura-days").replaceChildren();
    for (const day of data.days) {
      const row = document.createElement("tr");
      for (const value of [day.date, number(day.hr_median_bpm), number(day.hrv_median_ms),
        number(day.temperature_median_c), number(day.sleep_window_minutes)]) {
        const cell = document.createElement("td"); cell.textContent = value; row.appendChild(cell);
      }
      $("oura-days").appendChild(row);
    }
    $("oura-empty").textContent = data.days.length ? "" : "No reliably dated measurements yet. Missing data is not a zero score.";
    $("oura-limitations").replaceChildren();
    for (const text of data.limitations) {
      const item = document.createElement("li"); item.textContent = text; $("oura-limitations").appendChild(item);
    }
    $("oura-events").textContent = `${data.event_counts.reduce((n, r) => n + r.count, 0)} raw history events retained locally; ${data.undated_events} supported events withheld because their dates could not be validated.`;
    hasData = data.days.length > 0;
    buttons();
  }
  $("oura-reload").onclick = () => load().catch(e => { $("oura-status").textContent = e.message; });
  $("oura-sync").onclick = async () => {
    busy = true; buttons();
    $("oura-status").textContent = "Syncing nearby ring... completed batches are saved locally.";
    try {
      const r = await fetch("/api/oura/sync", {method:"POST"});
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "Oura sync failed");
      await load();
    } catch (e) { $("oura-status").textContent = `${e.message} Existing data is retained.`; }
    finally { busy = false; buttons(); }
  };
  $("oura-consent").onchange = buttons;
  $("oura-ask").onclick = async () => {
    const message = $("oura-question").value.trim();
    if (!message || !$("oura-consent").checked) return;
    busy = true; buttons();
    $("oura-answer").textContent = "Asking your configured AI provider...";
    try {
      const r = await fetch("/api/oura/chat", {method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({message, consent:true})});
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "Coaching request failed");
      $("oura-answer").textContent = d.reply;
    } catch (e) { $("oura-answer").textContent = e.message; }
    finally { busy = false; $("oura-consent").checked = false; buttons(); }
  };
  async function automation(action, body) {
    const options = body === undefined ? {} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
    };
    const response = await fetch(`/api/open-health/${action}`, options);
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || "Local handoff failed");
    return result;
  }
  async function loadAutomation() {
    const status = await automation("status");
    $("oh-enabled").checked = status.enabled;
    $("oh-hourly").checked = status.hourly_enabled;
    $("oh-enabled").disabled = $("oh-hourly").disabled = $("oh-save").disabled = false;
    $("oh-status").textContent = ["garmin", "oura", "schedule"].map(key => {
      const item = status[key] || {};
      return `${key}: ${item.state || "not run"}` +
        (item.error ? ` · ${item.error}` : "") +
        (item.last_success ? ` · ${new Date(item.last_success).toLocaleString()}` : "");
    }).join(" | ");
  }
  $("oh-save").onclick = async () => {
    try {
      await automation("settings", {enabled: $("oh-enabled").checked, hourly_enabled: $("oh-hourly").checked});
      await loadAutomation();
    } catch (e) { $("oh-status").textContent = e.message; }
  };
  $("oh-transfer").onclick = async () => {
    $("oh-transfer").disabled = true;
    $("oh-status").textContent = "Transferring saved data locally...";
    try {
      await automation("transfer", {});
      await loadAutomation();
    } catch (e) { $("oh-status").textContent = e.message; }
    finally { $("oh-transfer").disabled = false; }
  };
  loadAutomation().catch(e => { $("oh-status").textContent = e.message; });
  load().catch(e => { $("oura-status").textContent = e.message; });
}, {once: true});
