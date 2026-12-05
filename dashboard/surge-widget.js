/* Surge Forecast view for the Sentinel dashboard.
   Reads the Sentinel Surge console (python -m sentinel.surge) over loopback: live session-demand forecasts,
   the agents' conversation, prescriptions awaiting approval, and a box to ask the agents.
   The console URL comes from <meta name="sentinel-surge-url">, default http://127.0.0.1:8765. */
(() => {
  "use strict";
  const root = document.getElementById("surge-view");
  if (!root) return;
  const BASE = (document.querySelector('meta[name="sentinel-surge-url"]')?.content || "http://127.0.0.1:8765").replace(/\/$/, "");
  const LABEL = {all: "All agents", "claude-sonnet": "Claude Sonnet", "claude-opus": "Claude Opus", gpt: "GPT"};
  const NAMES = {operator: "You", orchestrator: "Orchestrator", forecaster: "Forecaster", impact_analyst: "Impact analyst",
    validator: "Validator", approval_gate: "Approval gate", stream_replayer: "Stream replayer"};
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const hhmm = iso => new Date(iso).toISOString().slice(11, 16);
  const day = iso => new Date(iso).toLocaleDateString("en-GB", {weekday: "short", day: "2-digit", month: "short", timeZone: "UTC"});
  const num = new Intl.NumberFormat("en");
  let timer = 0, lastRun = "";

  root.innerHTML = `
    <div class="view-heading surge-heading">
      <div><h1 id="surge-title">Surge Forecast</h1>
        <p id="sw-sub">Live session demand for the agent fleet, forecast 24 h ahead by Timestral-28M, with three Mistral Large 4 agents.</p></div>
      <a class="primary sw-open" href="${esc(BASE)}/" target="_blank" rel="noopener">Open Surge console ↗</a>
    </div>
    <div id="sw-offline" class="notice" hidden>The Surge console is not running. Start it with <code>python -m sentinel.surge</code>, then this view connects automatically.</div>
    <div id="sw-body" hidden>
      <div class="metrics sw-metrics">
        <div><span class="metric-label">Replay clock · UTC</span><strong id="sw-clock">—</strong></div>
        <div><span class="metric-label">Stream</span><strong class="metric-word" id="sw-stream">—</strong></div>
        <div><span class="metric-label">Sessions streamed</span><strong id="sw-replayed">—</strong></div>
        <div><span class="metric-label">Mistral usage</span><strong class="metric-word" id="sw-usage">—</strong></div>
      </div>
      <div id="sw-cards" class="sw-cards"></div>
      <div class="sw-grid">
        <section class="panel" aria-labelledby="sw-conv-title">
          <div class="panel-head"><div><h2 id="sw-conv-title">Agent conversation</h2><p id="sw-busy">Orchestrator, forecaster and impact analyst; hand-offs and answers as they happen.</p></div></div>
          <ol id="sw-feed" class="sw-feed"></ol>
          <form id="sw-ask" class="sw-ask">
            <label class="sr-only" for="sw-q">Ask the agents</label>
            <input id="sw-q" maxlength="2000" placeholder="Ask: what surge is coming in the next 24 hours and what should we do?">
            <button type="submit" class="primary">Ask</button>
          </form>
          <p id="sw-error" class="sw-error" role="alert" hidden></p>
        </section>
        <section class="panel" aria-labelledby="sw-rx-title">
          <div class="panel-head"><div><h2 id="sw-rx-title">Prescriptions</h2><p>Validated against the live forecast. Nothing applies without approval.</p></div></div>
          <ul id="sw-rx" class="sw-rx"><li class="dark-empty">No prescription yet.</li></ul>
        </section>
      </div>
    </div>`;
  const $ = id => document.getElementById(id);

  function spark(s) {
    const W = 300, H = 74, pad = 3;
    const past = s.past.map(p => p[1]), fc = s.forecast;
    const n = past.length + fc.length;
    const max = Math.max(s.threshold, ...past.map(v => v ?? 0), ...fc.map(f => f[3])) * 1.08 || 1;
    const x = i => pad + (W - 2 * pad) * i / (n - 1), y = v => H - pad - (H - 2 * pad) * v / max;
    const line = past.map((v, i) => v == null ? null : `${x(i)},${y(v)}`).filter(Boolean).join(" ");
    const off = past.length;
    const band = fc.map((f, i) => `${x(off + i)},${y(f[3])}`).join(" ") + " " + fc.map((f, i) => `${x(off + i)},${y(f[1])}`).reverse().join(" ");
    const med = fc.map((f, i) => `${x(off + i)},${y(f[2])}`).join(" ");
    return `<svg viewBox="0 0 ${W} ${H}" aria-hidden="true" class="sw-spark">
      <polygon points="${band}" fill="var(--purple)" opacity=".28"/><polyline points="${med}" fill="none" stroke="var(--purple)" stroke-width="2"/>
      <polyline points="${line}" fill="none" stroke="var(--ink)" stroke-width="1.4"/>
      <line x1="${x(off)}" x2="${x(off)}" y1="0" y2="${H}" stroke="var(--strong-edge)" stroke-dasharray="2 3"/>
      <line x1="0" x2="${W}" y1="${y(s.threshold)}" y2="${y(s.threshold)}" stroke="var(--amber)" stroke-dasharray="5 4"/></svg>`;
  }

  function cards(d) {
    $("sw-cards").innerHTML = Object.entries(d.outlook.series).map(([id, o]) => {
      const state = o.surge_expected ? "surge" : o.surge_possible ? "possible" : "normal";
      const [q10, q50, q90] = o.peak_q10_q50_q90;
      return `<article class="panel sw-card ${state}">
        <div class="sw-card-head"><h2>${esc(LABEL[id] || id)}</h2><span class="sw-badge ${state}">${{surge: "Surge expected", possible: "Surge possible", normal: "Normal"}[state]}</span></div>
        ${spark(d.series[id])}
        <p class="sw-note">Peak ${esc(o.peak_hour)} · q50 <b>${q50}</b> · q90 <b>${q90}</b> vs threshold ${o.surge_threshold}/h${o.hours_above_threshold_at_q90.length ? ` · ${o.hours_above_threshold_at_q90.length} h above at q90` : ""}</p>
      </article>`;
    }).join("");
  }

  function feed(events) {
    const box = $("sw-feed");
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    box.innerHTML = events.map(e => {
      const from = NAMES[e.agent_id] || e.agent_id, to = NAMES[e.data?.to] || e.data?.to || "";
      const text = e.text.length > 420 ? e.text.slice(0, 420) + "…" : e.text;
      const kind = e.type === "alert" ? "alert" : e.type === "user_message" ? "user" : e.data?.final ? "final" : e.type === "usage" ? "usage" : "handoff";
      return `<li class="sw-ev ${kind}"><span class="sw-who">${esc(from)}${to ? ` → ${esc(to)}` : ""} <time>${hhmm(e.ts)}</time></span><span class="sw-text">${esc(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")}</span></li>`;
    }).join("") || `<li class="dark-empty">No conversation yet. Ask a question or wait for an automatic surge alert.</li>`;
    if (atBottom) box.scrollTop = box.scrollHeight;
  }

  function prescriptions(list) {
    if (!list.length) return;
    $("sw-rx").innerHTML = list.map(p => `<li class="sw-rx-item">
      <span class="sw-state ${esc(p.status)}">${esc(p.status.replace(/_/g, " "))}</span>
      <h3>${esc(p.action.replace(/_/g, " "))} · ${esc(LABEL[p.series] || p.series)}</h3>
      <p>${esc(p.what)}</p><p>Peak ${esc(p.peak_hour)} · q50 ${esc(p.peak_q50)} · q90 ${esc(p.peak_q90)}</p>
      <p class="sw-dim">If only the median happens: ${esc(p.if_median_only)}</p>
      ${p.status === "awaiting_approval" ? `<div class="sw-actions"><button class="primary" data-id="${esc(p.id)}" data-d="approve">Approve</button><button class="quiet" data-id="${esc(p.id)}" data-d="reject">Reject</button></div>` : ""}
    </li>`).join("");
  }

  function render(d) {
    $("sw-offline").hidden = true; $("sw-body").hidden = false;
    if (d.run_id !== lastRun) { lastRun = d.run_id; $("sw-feed").innerHTML = ""; }
    $("sw-clock").textContent = `${day(d.clock)} ${hhmm(d.clock)}`;
    $("sw-stream").textContent = d.busy ? "Agents deliberating" : d.paused ? "Paused" : "Live replay";
    $("sw-replayed").textContent = num.format(d.replayed);
    $("sw-usage").textContent = `${d.usage.llm_calls} calls · $${d.usage.cost_usd.toFixed(3)}`;
    $("sw-busy").textContent = d.busy ? `${d.busy} is working…` : "Orchestrator, forecaster and impact analyst; hand-offs and answers as they happen.";
    $("sw-sub").textContent = `Forecast made ${day(d.outlook.forecast_origin)} ${hhmm(d.outlook.forecast_origin)} UTC by Timestral-28M from the stream in ClickHouse; re-forecast every hour.`;
    cards(d); feed(d.events); prescriptions(d.prescriptions);
  }

  async function poll() {
    clearTimeout(timer);
    if (location.hash === "#surge" && !document.hidden) {
      try {
        const r = await fetch(BASE + "/api/summary", {cache: "no-store", signal: AbortSignal.timeout(5000)});
        if (!r.ok) throw new Error(r.statusText);
        render(await r.json());
      } catch { $("sw-offline").hidden = false; $("sw-body").hidden = true; }
    }
    timer = setTimeout(poll, 2000);
  }

  async function post(path, body) {
    const r = await fetch(BASE + path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || r.statusText);
    return data;
  }
  const fail = err => { $("sw-error").textContent = err.message; $("sw-error").hidden = false; };

  $("sw-ask").addEventListener("submit", async e => {
    e.preventDefault();
    const text = $("sw-q").value.trim();
    if (!text) return;
    try { await post("/api/chat", {text}); $("sw-q").value = ""; $("sw-error").hidden = true; poll(); } catch (err) { fail(err); }
  });
  $("sw-rx").addEventListener("click", async e => {
    const b = e.target.closest("button[data-id]");
    if (!b) return;
    b.disabled = true;
    try { await post("/api/decisions", {id: b.dataset.id, decision: b.dataset.d}); poll(); } catch (err) { b.disabled = false; fail(err); }
  });
  window.addEventListener("hashchange", poll);
  document.addEventListener("visibilitychange", poll);
  poll();
})();
