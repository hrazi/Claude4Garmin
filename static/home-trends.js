(() => {
  const panel = document.getElementById("trends");
  const grid = document.getElementById("trends-grid");
  const toggle = document.getElementById("trends-toggle");
  const dateLabel = document.getElementById("trends-date");
  const ranges = panel.querySelectorAll("[data-days]");
  const body = document.getElementById("highlights-body");
  const summary = document.getElementById("highlights-summary");
  const dots = [...panel.querySelectorAll(".highlights-dots button")];
  const link = panel.querySelector(".trends-link");
  const slides = [
    {path: "/charts", link: "All charts", api: "/api/charts-data"},
    {path: "/goals", link: "All goals", api: "/api/goals"},
    {path: "/daily", link: "Open daily", api: "/api/checkin?days=30"},
  ];
  let active = Math.max(0, slides.findIndex(s => s.path === localStorage.getItem("coachHighlight")));
  const metrics = [
    {key: "steps", label: "Steps", unit: "", bars: true},
    {key: "sleep_hours", label: "Sleep", unit: "", bars: true},
    {key: "hrv", label: "HRV", unit: "ms"},
    {key: "resting_hr", label: "Resting HR", unit: "bpm"},
  ];
  const dayLabel = new Intl.DateTimeFormat("en-US", {
    weekday: "short", month: "short", day: "numeric", timeZone: "UTC",
  });
  let data, days, selected;
  let range = Number(localStorage.getItem("coachTrendDays")) || 7;
  if (![...ranges].some(button => Number(button.dataset.days) === range)) range = 7;
  let collapsed = localStorage.getItem("coachTrendsCollapsed") === "true";

  function format(metric, value) {
    if (!Number.isFinite(value)) return "—";
    if (metric.key === "sleep_hours") {
      const minutes = Math.round(value * 60);
      return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
    }
    return Math.round(value).toLocaleString("en-US");
  }

  // Missing dates keep their slot, including when every source skipped a day.
  function windowDays() {
    const end = Date.parse(data.dates.at(-1));
    return Array.from({length: range}, (_, i) => {
      const date = new Date(end - (range - 1 - i) * 86400000).toISOString().slice(0, 10);
      return {date, index: data.dates.indexOf(date)};
    });
  }

  function plot(metric) {
    const values = days.map(day => data[metric.key]?.[day.index]);
    const known = values.filter(Number.isFinite);
    if (!known.length) return '<div class="trend-empty">No readings</div>';
    const average = known.reduce((sum, value) => sum + value, 0) / known.length;
    const min = metric.bars ? 0 : Math.min(...known);
    const max = Math.max(...known);
    const span = Math.max(max - min, metric.bars ? 1 : 8);
    const bottom = metric.bars ? 0 : (max + min - span) / 2;
    const step = 200 / range;
    const y = value => 48 - (value - bottom) * 42 / span;
    let line = "", marks = "";
    values.forEach((value, i) => {
      const x = (i + 0.5) * step;
      if (!Number.isFinite(value)) {
        marks += `<path class="trend-gap" d="M${x - 2} 48h4"/>`;
      } else if (metric.bars) {
        const width = Math.min(16, step * 0.65);
        marks += `<rect data-i="${i}" x="${x - width / 2}" y="${y(value)}" width="${width}"
          height="${Math.max(1, 48 - y(value))}" rx="${Math.min(3, width / 3)}"/>`;
      } else {
        line += `${Number.isFinite(values[i - 1]) ? "L" : "M"}${x} ${y(value)} `;
        marks += `<path class="trend-dot" data-i="${i}" d="M${x} ${y(value)}h0.01"/>`;
      }
    });
    return `<svg viewBox="0 0 200 54" preserveAspectRatio="none" aria-hidden="true">
      <path class="trend-mean" d="M0 ${y(average)}H200"/>
      ${line ? `<path class="trend-line" d="${line}"/>` : ""}
      ${marks}
    </svg><span class="trend-average">Avg ${format(metric, average)} ${metric.unit}</span>`;
  }

  function inspect(i) {
    selected = Math.max(0, Math.min(range - 1, i));
    const day = days[selected];
    dateLabel.dateTime = day.date;
    dateLabel.textContent = dayLabel.format(new Date(day.date));
    const readings = [dateLabel.textContent];
    grid.style.setProperty("--cursor", `${100 * (selected + 0.5) / range}%`);
    grid.querySelectorAll(".is-selected").forEach(mark => mark.classList.remove("is-selected"));
    grid.querySelectorAll(`[data-i="${selected}"]`).forEach(mark => mark.classList.add("is-selected"));
    metrics.forEach((metric, j) => {
      const value = data[metric.key]?.[day.index];
      const text = format(metric, value);
      grid.children[j].querySelector("strong").textContent = text;
      readings.push(`${metric.label}: ${Number.isFinite(value) ? text + " " + metric.unit : "not recorded"}`);
    });
    grid.setAttribute("aria-valuenow", selected);
    grid.setAttribute("aria-valuetext", readings.join(", "));
  }

  function render() {
    days = windowDays();
    ranges.forEach(button => button.setAttribute("aria-pressed", Number(button.dataset.days) === range));
    grid.setAttribute("aria-valuemax", range - 1);
    grid.innerHTML = metrics.map(metric => `
      <div class="trend ${metric.key}">
        <div class="trend-heading">${metric.label}</div>
        <div class="trend-value"><strong></strong> ${metric.unit}</div>
        <div class="trend-plot">${plot(metric)}</div>
      </div>`).join("");
    inspect(range - 1);
  }

  function element(tag, className, text) {
    const el = document.createElement(tag);
    el.className = className;
    if (text != null) el.textContent = text;
    return el;
  }

  function goalValue(goal, value) {
    if (!Number.isFinite(value)) return "—";
    if (goal.type === "weekly_distance") return Units.fmtFromKm(value, 1);
    if (goal.type === "weight") return Units.fmtWeight(value, 1);
    return `${value.toLocaleString("en-US", {maximumFractionDigits: 1})} ${goal.unit || ""}`.trim();
  }

  function renderGoals({goals}) {
    if (!goals.length) {
      summary.textContent = "No goals yet. Open Goals to set a target.";
      return;
    }
    const list = element("div", "highlight-goals");
    goals.slice(0, 3).forEach(goal => {
      const card = element("div", "highlight-goal");
      const label = element("strong", "highlight-label", goal.label || goal.type);
      label.title = label.textContent;
      const left = goal.days_left;
      const deadline = left == null ? "" : left === 0 ? "Today"
        : `${Math.abs(left)}d ${left > 0 ? "left" : "ago"}`;
      const measured = Number.isFinite(goal.percent);
      const status = measured ? `${goal.percent}%` : deadline || "—";
      card.append(label, element("strong", "goal-status", status));
      if (measured) {
        const track = element("div", "goal-track");
        const fill = element("div", "goal-fill");
        fill.style.width = `${Math.min(100, Math.max(0, goal.percent))}%`;
        track.append(fill);
        card.append(track);
      }
      const detail = [];
      if (goal.type !== "race") detail.push(goalValue(goal, goal.current));
      if (goal.target != null) detail.push(`Target ${goalValue(goal, goal.target)}`);
      if (goal.status === "achieved") detail.push("Achieved");
      else if (measured && deadline) detail.push(deadline);
      card.append(element("span", "highlight-detail", detail.join(" · ")));
      list.append(card);
    });
    if (goals.length > 3) link.textContent = `All ${goals.length} goals ↗`;
    summary.replaceChildren(list);
  }

  const pending = new Set();
  const saveErrors = new Set();

  async function saveCheckin(row, key, patch) {
    if (window.GARMIN_READ_ONLY || pending.has(key) || row.querySelector('[aria-disabled="true"]')) return;
    const daily = slides[2];
    pending.add(key);
    row.querySelectorAll("button").forEach(button => button.setAttribute("aria-disabled", "true"));
    saveErrors.delete(key);
    try {
      const response = await fetch("/api/checkin", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(patch),
      });
      const saved = await response.json();
      const confirmed = patch.habits
        ? saved.entry?.habits?.[key] === patch.habits[key]
        : saved.entry?.[key] === patch[key];
      if (!response.ok || !saved.ok || !confirmed) throw new Error("Unconfirmed check-in");
    } catch {
      saveErrors.add(key);
    } finally {
      pending.delete(key);
    }
    // Reconcile the date, seven-day grid and streaks, even after a lost reply.
    daily.request?.abort();
    await load(daily);
  }

  function renderDaily({habits, entry}) {
    const focused = document.activeElement?.dataset.checkin;
    const scroll = summary.querySelector(".habit-rows")?.scrollTop || 0;
    const dailyScroll = summary.scrollTop;
    const logged = habits.filter(h => entry.habits?.[h.id]).length;
    if (habits.length > 5) link.textContent = `All ${habits.length} habits ↗`;
    const list = element("div", "highlight-habits");
    const heading = element("div", "trend-heading habit-line");
    heading.append(element("span", "", habits.length ? `${logged}/${habits.length} habits today` : "Habits"));
    if (habits.length) heading.append(element("span", "", "Last 7d"), element("span", "", "Streak"));
    list.append(heading);
    if (!habits.length) list.append(element("span", "highlight-detail", "No habits yet"));
    const rows = element("div", "habit-rows");
    list.append(rows);
    habits.forEach(h => {
      const row = element("div", "habit-line");
      const name = element("span", "highlight-label", h.name);
      name.title = h.name;
      const button = element("button", "habit-toggle");
      button.dataset.checkin = h.id;
      button.setAttribute("aria-label", `${h.name} today`);
      button.setAttribute("aria-pressed", !!entry.habits?.[h.id]);
      button.setAttribute("aria-disabled", pending.has(h.id) || !!window.GARMIN_READ_ONLY);
      button.append(name);
      button.addEventListener("click", () => saveCheckin(row, h.id, {habits: {[h.id]: !entry.habits?.[h.id]}}));
      const week = element("span", "habit-week");
      week.setAttribute("aria-hidden", "true");
      h.grid.slice(-7).forEach(day => {
        const cell = element("i", day.done ? "done" : day.eligible ? "" : "off");
        cell.title = `${day.date} · ${day.done ? "Logged" : day.eligible ? "Not logged" : "Not active"}`;
        week.append(cell);
      });
      const streak = element("strong", "habit-streak", h.streak == null ? "—" : `${h.streak}${h.streak_unit}`);
      streak.title = "Current streak";
      row.append(button, week, streak);
      rows.append(row);
      if (saveErrors.has(h.id)) rows.append(element("div", "checkin-error", "Couldn’t confirm the change. Try again."));
    });
    const journal = element("div", "highlight-journal");
    const fields = ["Mood", "Energy", "Motivation", "Soreness"];
    const rated = fields.filter(label => Number.isFinite(entry[label.toLowerCase()]));
    journal.append(element("div", "trend-heading", `Check-in · ${rated.length}/${fields.length} rated`));
    fields.forEach(label => {
      const field = label.toLowerCase();
      const value = entry[field];
      const row = element("div", "rating-line");
      row.dataset.field = field;
      const scale = field === "soreness" ? "1 none, 5 very sore" : "1 low, 5 high";
      row.setAttribute("role", "group");
      row.setAttribute("aria-label", `${label}: ${scale}`);
      row.append(element("span", "", label));
      for (let i = 1; i <= 5; i++) {
        const button = element("button", "rating-choice", i);
        button.dataset.checkin = `${field}-${i}`;
        button.title = i === value ? `Clear ${label.toLowerCase()}` : `${label}: ${scale}`;
        button.setAttribute("aria-label", `${label} ${i} of 5`);
        button.setAttribute("aria-pressed", i === value);
        button.setAttribute("aria-disabled", pending.has(field) || !!window.GARMIN_READ_ONLY);
        button.addEventListener("click", () => saveCheckin(row, field, {[field]: i === value ? null : i}));
        row.append(button);
      }
      journal.append(row);
      if (saveErrors.has(field)) journal.append(element("div", "checkin-error", `Couldn’t confirm ${field}. Try again.`));
    });
    summary.replaceChildren(list, journal);
    summary.scrollTop = dailyScroll;
    rows.scrollTop = scroll;
    if (focused) summary.querySelector(`[data-checkin="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
  }

  function showPanel() {
    const messages = document.getElementById("messages");
    const atBottom = messages.scrollHeight - messages.clientHeight - messages.scrollTop < 4;
    const slide = slides[active];
    const charts = active === 0 && !!data?.dates?.length;
    panel.hidden = false;
    body.hidden = collapsed;
    grid.hidden = !charts;
    summary.hidden = charts;
    dateLabel.hidden = !charts;
    panel.querySelector(".trends-ranges").hidden = !charts;
    document.getElementById("highlights-title").textContent = dots[active].getAttribute("aria-label");
    dots.forEach((dot, i) => dot.setAttribute("aria-pressed", i === active));
    link.href = slide.path;
    link.textContent = `${slide.link} ↗`;
    toggle.setAttribute("aria-expanded", !collapsed);
    if (!charts) {
      if (slide.error) summary.textContent = "Couldn’t load this panel. Switch away and back to retry.";
      else if (!slide.result) summary.textContent = "Loading…";
      else if (active === 1) renderGoals(slide.result);
      else if (active === 2) renderDaily(slide.result);
      else summary.textContent = "No Garmin readings yet.";
    }
    if (atBottom) messages.scrollTop = messages.scrollHeight;
  }

  async function load(slide) {
    slide.error = false;
    const request = new AbortController();
    slide.request = request;
    try {
      const response = await fetch(slide.api, {signal: request.signal});
      if (!response.ok) throw new Error(response.status);
      const result = await response.json();
      if (request.signal.aborted) return;
      if ((slide === slides[1] && !Array.isArray(result.goals)) ||
          (slide === slides[2] && (!Array.isArray(result.habits) || !result.entry))) {
        throw new Error("Incomplete highlights");
      }
      if (slide === slides[2] && slide.result) {
        // The API ranks by streak. Keep each tap target in place as streaks change.
        const order = new Map(slide.result.habits.map((h, i) => [h.id, i]));
        result.habits.sort((a, b) => (order.get(a.id) ?? Infinity) - (order.get(b.id) ?? Infinity));
      }
      slide.result = result;
      if (slide === slides[0]) {
        data = slide.result;
        if (data?.dates?.length) render();
      }
    } catch {
      if (request.signal.aborted) return;
      slide.result = null;
      slide.error = true;
      if (slide === slides[0]) data = null;
    }
    slide.request = null;
    if (slide === slides[active]) showPanel();
  }

  function select(index) {
    active = (index + slides.length) % slides.length;
    const slide = slides[active];
    localStorage.setItem("coachHighlight", slide.path);
    if (!slide.result && !slide.request) load(slide);
    showPanel();
  }

  function refresh() {
    slides.forEach(slide => {
      slide.request?.abort();
      slide.request = slide.result = null;
    });
    data = null;
    select(active);
  }

  document.getElementById("highlights-prev").addEventListener("click", () => select(active - 1));
  document.getElementById("highlights-next").addEventListener("click", () => select(active + 1));
  dots.forEach((dot, i) => dot.addEventListener("click", () => select(i)));
  panel.addEventListener("keydown", event => {
    if (event.target === grid || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    select(active + (event.key === "ArrowRight" ? 1 : -1));
    if (event.target.closest(".highlights-dots, .trends-ranges, [data-checkin]")) {
      if (dots[active].getClientRects().length) dots[active].focus();
      else toggle.focus();
    }
  });
  // Keep horizontal drags inside a chart available for inspecting readings.
  let touch;
  body.addEventListener("touchstart", event => {
    touch = event.touches.length === 1 && !event.target.closest("button, .trend-plot")
      ? event.touches[0] : null;
  }, {passive: true});
  body.addEventListener("touchend", event => {
    if (!touch) return;
    const end = event.changedTouches[0];
    const dx = end.clientX - touch.clientX;
    if (Math.abs(dx) > Math.max(45, Math.abs(end.clientY - touch.clientY) * 1.5)) {
      select(active + (dx < 0 ? 1 : -1));
    }
    touch = null;
  });

  ranges.forEach(button => button.addEventListener("click", () => {
    range = Number(button.dataset.days);
    localStorage.setItem("coachTrendDays", range);
    render();
  }));
  toggle.addEventListener("click", () => {
    collapsed = !collapsed;
    localStorage.setItem("coachTrendsCollapsed", collapsed);
    showPanel();
  });
  function point(event) {
    const card = event.target.closest(".trend");
    if (!card) return;
    const bounds = card.querySelector(".trend-plot").getBoundingClientRect();
    const i = Math.floor((event.clientX - bounds.left) * range / bounds.width);
    if (i !== selected) inspect(i);
  }
  grid.addEventListener("pointermove", point);
  grid.addEventListener("pointerdown", point);
  grid.addEventListener("pointerleave", event => {
    if (event.pointerType === "mouse" && data?.dates?.length) inspect(range - 1);
  });
  grid.addEventListener("keydown", event => {
    const keys = {ArrowLeft: selected - 1, ArrowRight: selected + 1, Home: 0, End: range - 1};
    if (!(event.key in keys)) return;
    event.preventDefault();
    inspect(keys[event.key]);
  });
  Units.onChange(() => { if (active === 1) showPanel(); });
  panel.addEventListener("refresh", refresh);
  window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });
  select(active);
})();
