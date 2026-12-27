const workoutFilter = document.getElementById("aj-workouts");
workoutFilter?.addEventListener("change", () => {
  let count = 0;
  for (const day of document.querySelectorAll(".aj-day")) {
    day.hidden = workoutFilter.checked && day.dataset.workout === "0";
    if (!day.hidden) count++;
  }
  document.getElementById("aj-empty").hidden = count !== 0;
  document.getElementById("aj-count").textContent = `${count} journal day${count === 1 ? "" : "s"}`;
});

for (const entry of document.querySelectorAll(".aj details[data-uuid]")) {
  const text = entry.querySelector(".aj-text");
  let pending;
  entry.addEventListener("toggle", async () => {
    pending?.abort();
    text.textContent = "";
    if (!entry.open) return;
    pending = new AbortController();
    const { signal } = pending;
    text.textContent = "Reading entry…";
    try {
      const response = await fetch("/api/apple-journal/entry", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: Number(entry.dataset.id), uuid: entry.dataset.uuid }),
        signal,
      });
      if (!response.ok) throw new Error();
      const { text: body } = await response.json();
      if (!signal.aborted) text.textContent = body || "No written text in this entry.";
    } catch {
      if (!signal.aborted) text.textContent = "Could not read this entry. Refresh Apple Journal and try again.";
    }
  });
}

function showLinkedEntry() {
  const entry = document.getElementById(location.hash.slice(1));
  if (!entry?.matches(".aj details")) return;
  entry.open = true;
  entry.querySelector("summary").focus({ preventScroll: true });
  entry.scrollIntoView({ block: "start" });
}

window.addEventListener("hashchange", showLinkedEntry);
showLinkedEntry();

function setupJournalCoach() {
  const get = id => document.getElementById(id);
  const preview = get("aj-preview");
  if (!preview) return;
  const choices = [...document.querySelectorAll(".aj-choices input")];
  const review = get("aj-review"), context = get("aj-context"), question = get("aj-question");
  const consent = get("aj-consent"), send = get("aj-send"), clear = get("aj-clear");
  const copilot = get("aj-copilot");
  const status = get("aj-status"), answer = get("aj-answer");
  const provider = get("ask-coach").dataset.provider;
  const selected = () => choices.filter(c => c.checked).map(c => c.value);
  let busy = false;

  function controls() {
    for (const c of choices) c.disabled = busy;
    preview.disabled = busy || !selected().length;
    preview.hidden = !review.hidden;
    context.disabled = question.disabled = consent.disabled = clear.disabled = busy;
    if (copilot) {
      copilot.disabled = busy;
      send.textContent = copilot.checked ? "Ask Claude with Copilot fallback" : "Ask Anthropic Claude";
    }
    clear.hidden = !selected().length && answer.hidden;
    send.disabled = busy || !consent.checked || !context.value.trim() || !question.value.trim();
  }

  function revokeConsent() {
    consent.checked = false;
    if (copilot) copilot.checked = false;
  }

  function reset() {
    review.hidden = answer.hidden = true;
    revokeConsent();
    status.textContent = answer.textContent = context.value = question.value = "";
    controls();
  }

  function clearAll() {
    for (const c of choices) c.checked = false;
    reset();
  }

  async function post(action, body) {
    const response = await fetch(`/api/apple-journal/${action}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), cache: "no-store",
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || "Request failed.");
    return result;
  }

  for (const c of choices) c.onchange = reset;
  context.oninput = question.oninput = () => { revokeConsent(); controls(); };
  consent.onchange = controls;
  if (copilot) copilot.onchange = controls;
  clear.onclick = clearAll;
  window.addEventListener("pagehide", clearAll);
  clearAll();

  preview.onclick = async () => {
    busy = true;
    controls();
    status.textContent = "Preparing a local preview…";
    try {
      const result = await post("preview", {entries: selected()});
      context.value = result.context;
      review.hidden = false;
      status.textContent = "";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      busy = false;
      controls();
      if (!review.hidden) context.focus();
    }
  };

  send.onclick = async () => {
    if (send.disabled || !consent.checked || busy) return;
    busy = true;
    const allowCopilot = copilot?.checked === true;
    revokeConsent();
    controls();
    status.textContent = allowCopilot ? "Asking Claude with GitHub Copilot fallback…" : "Asking your coach…";
    try {
      const result = await post("chat", {
        provider, message: question.value, context: context.value, consent: true,
        copilot_consent: allowCopilot,
      });
      clearAll();
      answer.textContent = result.reply;
      answer.hidden = false;
      status.textContent = "One-time answer · not saved to chat history";
      answer.scrollIntoView({block: "nearest"});
    } catch (error) {
      status.textContent = error.message;
    } finally {
      busy = false;
      controls();
    }
  };
}

setupJournalCoach();
