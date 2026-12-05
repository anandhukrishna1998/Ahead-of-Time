/* Sentinel Surge in the dashboard (python -m sentinel.live --surge, same origin):
   - the Surge Forecast view: next-24 h session demand per model family (Timestral-28M) and prescriptions;
   - the agent chat: a side panel opened from the top bar on every page. */
(() => {
  "use strict";
  const root = document.getElementById("surge-view");
  if (!root) return;
  const LABEL = {all: "All agents", "claude-sonnet": "Claude Sonnet", "claude-opus": "Claude Opus", gpt: "GPT"};
  const NAMES = {operator: "You", orchestrator: "Orchestrator", forecaster: "Forecaster", impact_analyst: "Impact analyst",
    validator: "Validator", approval_gate: "Approval gate", stream_replayer: "Stream"};
  const STATE = {surge: "Surge expected", possible: "Surge possible", normal: "Normal"};
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const hhmm = iso => new Date(iso).toISOString().slice(11, 16);
  const when = iso => new Date(iso).toLocaleDateString("en-GB", {weekday: "short", day: "2-digit", timeZone: "UTC"}) + " " + hhmm(iso);
  let timer = 0, lastRun = "";

  root.innerHTML = `
    <div class="view-heading"><h1 id="surge-title">Surge Forecast</h1><p id="sw-status">Next 24 hours of agent sessions, forecast by Timestral.</p></div>
    <div id="sw-offline" class="notice" hidden>Surge is off. Start the dashboard with <code>python -m sentinel.live --surge</code>.</div>
    <div id="sw-body" hidden>
      <div id="sw-cards" class="sw-cards"></div>
      <section class="panel" aria-labelledby="sw-rx-title">
        <div class="panel-head"><div><h2 id="sw-rx-title">Prescriptions</h2><p>Ask the agents what to do; nothing applies until you approve.</p></div>
          <button type="button" class="quiet" data-open-chat>Ask the agents</button></div>
        <ul id="sw-rx" class="sw-rx"><li class="dark-empty">None yet.</li></ul>
      </section>
    </div>`;

  const chat = document.createElement("aside");
  chat.id = "sw-chat"; chat.className = "sw-chat"; chat.hidden = true;
  chat.setAttribute("aria-labelledby", "sw-chat-title");
  chat.innerHTML = `
    <div class="sw-chat-head"><div><h2 id="sw-chat-title">Ask the agents</h2><p id="sw-chat-status">Orchestrator, forecaster and impact analyst</p></div>
      <button type="button" class="icon-button" id="sw-chat-close" aria-label="Close chat">✕</button></div>
    <ol id="sw-feed" class="sw-feed" aria-live="polite"></ol>
    <form id="sw-ask" class="sw-ask">
      <label class="sr-only" for="sw-q">Question</label>
      <input id="sw-q" maxlength="1000" placeholder="What surge is coming and what should we do?">
      <button type="submit" class="primary">Ask</button>
    </form>
    <p id="sw-error" class="sw-error" role="alert" hidden></p>`;
  document.body.append(chat);
  const toggle = document.createElement("button");
  toggle.type = "button"; toggle.className = "quiet sw-chat-toggle"; toggle.hidden = true;
  toggle.dataset.openChat = ""; toggle.textContent = "Ask the agents";
  document.querySelector(".topbar-meta")?.prepend(toggle);
  const $ = id => document.getElementById(id);
  const setChat = open => { chat.hidden = !open; toggle.setAttribute("aria-pressed", String(open)); if (open) { $("sw-q").focus(); poll(); } };
  document.addEventListener("click", e => { if (e.target.closest("[data-open-chat]")) setChat(chat.hidden); });
  $("sw-chat-close").addEventListener("click", () => setChat(false));
  document.addEventListener("keydown", e => { if (e.key === "Escape" && !chat.hidden) setChat(false); });

  function spark(s) {
    const W = 300, H = 56, pad = 2;
    const past = s.past.map(p => p[1]), fc = s.forecast, n = past.length + fc.length;
    const max = Math.max(s.threshold, ...past.map(v => v ?? 0), ...fc.map(f => f[3])) * 1.08 || 1;
    const x = i => pad + (W - 2 * pad) * i / (n - 1), y = v => H - pad - (H - 2 * pad) * v / max;
    const off = past.length;
    const line = past.map((v, i) => v == null ? null : `${x(i)},${y(v)}`).filter(Boolean).join(" ");
    const band = fc.map((f, i) => `${x(off + i)},${y(f[3])}`).concat(fc.map((f, i) => `${x(off + i)},${y(f[1])}`).reverse()).join(" ");
    const med = fc.map((f, i) => `${x(off + i)},${y(f[2])}`).join(" ");
    return `<svg viewBox="0 0 ${W} ${H}" aria-hidden="true" class="sw-spark">
      <polygon points="${band}" fill="var(--purple)" opacity=".28"/><polyline points="${med}" fill="none" stroke="var(--purple)" stroke-width="2"/>
      <polyline points="${line}" fill="none" stroke="var(--ink)" stroke-width="1.4"/>
      <line x1="0" x2="${W}" y1="${y(s.threshold)}" y2="${y(s.threshold)}" stroke="var(--amber)" stroke-dasharray="5 4"/></svg>`;
  }

  function render(d) {
    $("sw-offline").hidden = true; $("sw-body").hidden = false;
    if (d.run_id !== lastRun) { lastRun = d.run_id; $("sw-feed").innerHTML = ""; }
    toggle.hidden = false;
    const busy = d.busy ? d.busy.split(" · ")[0] + " is working…" : "";
    $("sw-status").textContent = `Replay ${when(d.clock)} UTC · ${busy || (d.paused ? "paused" : "live")}`;
    $("sw-chat-status").textContent = busy || "Orchestrator, forecaster and impact analyst";

    $("sw-cards").innerHTML = Object.entries(d.outlook.series).map(([id, o]) => {
      const state = o.surge_expected ? "surge" : o.surge_possible ? "possible" : "normal";
      return `<article class="panel sw-card ${state}">
        <div class="sw-card-head"><h2>${esc(LABEL[id] || id)}</h2><span class="sw-badge ${state}">${STATE[state]}</span></div>
        ${spark(d.series[id])}
        <p class="sw-note">Peak ${esc(o.peak_hour)} · q90 <b>${esc(o.peak_q10_q50_q90[2])}</b> / threshold ${esc(o.surge_threshold)}</p>
      </article>`;
    }).join("");

    const box = $("sw-feed"), atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    box.innerHTML = d.events.map(e => {
      const kind = e.type === "alert" ? "alert" : e.type === "user_message" ? "user" : e.final ? "final" : "handoff";
      const text = kind === "handoff" ? e.text.split("\n")[0].slice(0, 140) : e.text;
      const who = esc(NAMES[e.agent_id] || e.agent_id) + (kind === "handoff" && e.to ? " → " + esc(NAMES[e.to] || e.to) : "");
      return `<li class="sw-ev ${kind}"><span class="sw-who">${who} <time>${hhmm(e.ts)}</time></span><span class="sw-text">${esc(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")}</span></li>`;
    }).join("") || `<li class="dark-empty">Ask a question, or wait for an automatic surge alert.</li>`;
    if (atBottom) box.scrollTop = box.scrollHeight;

    if (d.prescriptions.length) $("sw-rx").innerHTML = d.prescriptions.map(p => `<li class="sw-rx-item">
      <span class="sw-state ${esc(p.status)}">${esc(p.status.replace(/_/g, " "))}</span>
      <h3>${esc(p.action.replace(/_/g, " "))} · ${esc(LABEL[p.series] || p.series)}</h3>
      <p>Peak ${esc(p.peak_hour)} · q50 ${esc(p.peak_q50)} · q90 ${esc(p.peak_q90)}</p>
      ${p.status === "awaiting_approval" ? `<div class="sw-actions"><button class="primary" data-id="${esc(p.id)}" data-d="approve">Approve</button><button class="quiet" data-id="${esc(p.id)}" data-d="reject">Reject</button></div>` : ""}
    </li>`).join("");
  }

  async function poll() {
    clearTimeout(timer);
    if ((location.hash === "#surge" || !chat.hidden) && !document.hidden) {
      try {
        const r = await fetch("/api/surge", {cache: "no-store", signal: AbortSignal.timeout(5000)});
        if (!r.ok) throw new Error(r.statusText);
        render(await r.json());
      } catch { $("sw-offline").hidden = false; $("sw-body").hidden = true; }
    }
    timer = setTimeout(poll, 2000);
  }
  async function probe() {  // show the chat button only when Surge is running
    try { toggle.hidden = !(await fetch("/api/surge", {cache: "no-store"})).ok; } catch { toggle.hidden = true; }
  }

  async function post(path, body) {
    const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || r.statusText);
    return data;
  }
  const fail = err => { $("sw-error").textContent = err.message; $("sw-error").hidden = false; };

  $("sw-ask").addEventListener("submit", async e => {
    e.preventDefault();
    const text = $("sw-q").value.trim();
    if (!text) return;
    try { await post("/api/surge/chat", {text}); $("sw-q").value = ""; $("sw-error").hidden = true; poll(); } catch (err) { fail(err); }
  });
  $("sw-rx").addEventListener("click", async e => {
    const b = e.target.closest("button[data-id]");
    if (!b) return;
    b.disabled = true;
    try { await post("/api/surge/decisions", {id: b.dataset.id, decision: b.dataset.d}); poll(); } catch (err) { b.disabled = false; fail(err); }
  });
  window.addEventListener("hashchange", poll);
  document.addEventListener("visibilitychange", poll);
  probe(); poll();
})();
