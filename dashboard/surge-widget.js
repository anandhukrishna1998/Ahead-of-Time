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
  let timer = 0, lastRun = "", polling = false, latest = null, chatAvailable = false;
  let visitor = false;

  root.innerHTML = `
    <div class="view-heading"><h1 id="surge-title">Surge Forecast</h1><p id="sw-status">Next 24 hours of agent sessions, forecast by Timestral.</p></div>
    <div id="sw-offline" class="notice" hidden></div>
    <div id="sw-body" hidden>
      <div id="sw-cards" class="sw-cards"></div>
      <section class="panel" aria-labelledby="sw-rx-title">
        <div class="panel-head"><div><h2 id="sw-rx-title">Prescriptions</h2><p id="sw-prescription-mode">Agent proposals require operator approval.</p></div>
          <button type="button" class="quiet" id="sw-rx-chat" data-open-chat>Ask the agents</button></div>
        <ul id="sw-rx" class="sw-rx"><li class="dark-empty">None yet.</li></ul>
      </section>
    </div>`;

  const chat = document.createElement("aside");
  chat.id = "sw-chat"; chat.className = "sw-chat"; chat.hidden = true;
  chat.setAttribute("aria-labelledby", "sw-chat-title");
  chat.innerHTML = `
    <div class="sw-chat-head"><div><h2 id="sw-chat-title">Ask the agents</h2><p id="sw-chat-status">Agent risk and session demand</p></div>
      <button type="button" class="icon-button" id="sw-chat-close" aria-label="Close chat">✕</button></div>
    <ol id="sw-feed" class="sw-feed" aria-live="polite"></ol>
    <div class="sw-risk-query"><button type="button" id="sw-risk-question"></button>
      <button type="button" id="sw-demand-question" hidden>Which model families could see a surge?</button>
      <p id="sw-risk-answer" role="status" hidden></p></div>
    <form id="sw-ask" class="sw-ask">
      <label class="sr-only" for="sw-q">Question</label>
      <input id="sw-q" maxlength="1000" placeholder="Ask about agent risk or session demand">
      <button type="submit" class="primary">Ask</button>
    </form>
    <p id="sw-error" class="sw-error" role="alert" hidden></p>`;
  document.body.append(chat);
  const toggle = document.createElement("button");
  toggle.type = "button"; toggle.className = "quiet sw-chat-toggle";
  toggle.dataset.openChat = ""; toggle.textContent = "Ask the agents";
  document.querySelector(".topbar-meta")?.prepend(toggle);
  const $ = id => document.getElementById(id);
  $("sw-risk-question").textContent = window.SentinelAgentRisk.question;
  function publicMode() {
    if (visitor) return;
    visitor = true;
    chatAvailable = false;
    toggle.textContent = $("sw-chat-title").textContent = $("sw-rx-chat").textContent = "Ask about forecasts";
    $("sw-chat-status").textContent = "Rule-based answers from the published forecasts";
    $("sw-demand-question").hidden = false;
    $("sw-rx-title").textContent = "Capacity guidance";
    $("sw-risk-answer").hidden = true;
    $("sw-feed").replaceChildren();
  }
  document.addEventListener("sentinel-public", publicMode);
  if (document.documentElement.dataset.access === "public") publicMode();
  toggle.setAttribute("aria-controls", "sw-chat");
  const setChat = open => { chat.hidden = !open; toggle.setAttribute("aria-pressed", String(open)); if (open) { $("sw-q").focus(); poll(); } };
  document.addEventListener("click", e => { if (e.target.closest("[data-open-chat]")) setChat(chat.hidden); });
  $("sw-chat-close").addEventListener("click", () => setChat(false));
  document.addEventListener("keydown", e => { if (e.key === "Escape" && !chat.hidden) setChat(false); });

  function spark(s, expanded = false) {
    const W = 300, H = 56, pad = 2;
    const past = s.past.map(p => p[1]), fc = s.forecast, n = past.length + fc.length;
    const max = Math.max(1, Math.ceil(Math.max(s.threshold, ...past.map(v => v ?? 0), ...fc.map(f => f[3])) * 1.08));
    const x = i => pad + (W - 2 * pad) * i / Math.max(1, n - 1), y = v => H - pad - (H - 2 * pad) * v / max;
    const off = past.length;
    const line = past.map((v, i) => v == null ? "" : `${i && past[i-1] != null ? "L" : "M"}${x(i)},${y(v)}`).join(" ");
    const band = fc.map((f, i) => `${x(off + i)},${y(f[3])}`).concat(fc.map((f, i) => `${x(off + i)},${y(f[1])}`).reverse()).join(" ");
    const med = fc.map((f, i) => `${x(off + i)},${y(f[2])}`).join(" ");
    const svg = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="${expanded ? "none" : "xMidYMid meet"}" aria-hidden="true" class="sw-spark">
      ${expanded ? `<path d="M0,${y(max)} H${W} M0,${y(max/2)} H${W} M0,${y(0)} H${W}" fill="none" stroke="var(--edge)"/>` : ""}
      <polygon points="${band}" fill="var(--purple)" opacity=".28"/><polyline points="${med}" fill="none" stroke="var(--purple)" stroke-width="2"/>
      <path d="${line}" fill="none" stroke="var(--ink)" stroke-width="1.4"/>
      <line x1="${x(off)}" x2="${x(off)}" y1="0" y2="${H}" stroke="var(--strong-edge)" stroke-dasharray="2 3"/>
      <line x1="0" x2="${W}" y1="${y(s.threshold)}" y2="${y(s.threshold)}" stroke="var(--amber)" stroke-dasharray="5 4"/></svg>`;
    if (!expanded) return svg;
    return `<figure class="demand-chart" role="img" aria-label="Hourly sessions across ${past.length} observed hours and ${fc.length} forecast hours. Vertical scale 0 to ${max}.">
      <div class="demand-axis-y" aria-hidden="true"><span>${max.toLocaleString("en")}</span><span>0</span></div>
      ${svg}
      <div class="demand-axis-x" aria-hidden="true"><span>Previous ${past.length} h</span><span>Next ${fc.length} h</span></div>
    </figure>`;
  }

  const family = $("demand-family");
  function guidance(outlook) {
    if (outlook.surge_expected) return "Review capacity and quota headroom before the first projected median crossing at " + outlook.hours_above_threshold_at_q50[0] + " UTC.";
    if (outlook.surge_possible) return "Check spare capacity for the first upper-bound crossing at " + outlook.hours_above_threshold_at_q90[0] + " UTC and watch for a median crossing on the next forecast.";
    return "Monitor the next hourly forecast. Both the median and the upper estimate stay within the historical surge threshold.";
  }
  function visitorDemand(question) {
    if (!latest) return "The session forecast is unavailable. Try again when hourly demand appears.";
    const outlook = latest.outlook;
    const names = {"claude-opus": /\bopus\b/i, "claude-sonnet": /\bsonnet\b/i, gpt: /\bgpt\b/i};
    let ids = Object.keys(names).filter(key => names[key].test(question));
    if (!ids.length) {
      if (/\bclaude\b/i.test(question)) ids = ["claude-opus", "claude-sonnet"];
      else if (/\b(families|which|compare|highest)\b/i.test(question)) ids = Object.keys(names);
      else ids = [((/\b(all|overall|total)\b/i.test(question) ? "all" : family.value) || "all")];
    }
    return ids.map(id => {
      const o = outlook.series[id];
      const state = STATE[o.surge_expected ? "surge" : o.surge_possible ? "possible" : "normal"];
      const [, median, upper] = o.peak_q10_q50_q90;
      return `${LABEL[id]} · ${state}. At the upper-estimate peak (${o.peak_hour} UTC), the median is ${median} and the upper estimate is ${upper} sessions/hour. The threshold is ${o.surge_threshold}. ${guidance(o)}`;
    }).join("\n\n") + "\n\nAgentLogs replay forecast issued " + new Date(outlook.forecast_origin).toISOString().slice(0, 16).replace("T", " ") + " UTC.";
  }
  function renderDemand(d) {
    const keys = Object.keys(d.outlook.series);
    if (keys.join("|") !== family.dataset.series) {
      const selected = family.value;
      family.replaceChildren(...keys.map(k => new Option(k === "all" ? "All model families" : LABEL[k] || k, k)));
      family.value = keys.includes(selected) ? selected : keys.includes("all") ? "all" : keys[0];
      family.dataset.series = keys.join("|");
    }
    family.disabled = keys.length < 2;
    const id = family.value, outlook = d.outlook.series[id], series = d.series[id];
    const state = outlook.surge_expected ? "surge" : outlook.surge_possible ? "possible" : "normal";
    const levels = outlook.peak_q10_q50_q90;
    $("demand-summary").innerHTML = `
      <p class="demand-state"><span class="sw-badge ${state}">${STATE[state]}</span>
      <span>Peak upper estimate at ${esc(outlook.peak_hour)} UTC</span></p>
      <div class="demand-stats"><div><span>Median at peak</span><strong>${esc(levels[1])}</strong></div><div><span>Upper estimate · q90</span><strong>${esc(levels[2])}</strong></div><div><span>Surge threshold</span><strong>${esc(outlook.surge_threshold)}</strong></div></div>
      ${spark(series, true)}
      <div class="demand-legend"><span>Observed</span><span>Forecast · q10–q90</span><span>Threshold</span></div>
      <p class="prediction-note">${esc(d.outlook.model)} · sessions per hour · threshold at the training set’s 95th percentile</p>`;
    const replayState = d.status === "finished" ? " · replay finished" : d.paused ? " · replay paused" : "";
    const origin = new Date(d.outlook.forecast_origin).toISOString().slice(0, 16).replace("T", " ");
    const pass = d.cycle ? ` · pass ${d.cycle}` : "";
    $("demand-clock").textContent = `AgentLogs replay${pass} · forecast issued ${origin} UTC${replayState}`;
  }
  family.addEventListener("change", () => { if (latest) renderDemand(latest); });

  function render(d) {
    latest = d;
    renderDemand(d);
    $("sw-offline").hidden = true; $("sw-body").hidden = false;
    if (d.run_id !== lastRun) { lastRun = d.run_id; if (!visitor) $("sw-feed").replaceChildren(); }
    chatAvailable = !visitor && d.capabilities?.chat !== false;
    const canDecide = !visitor && d.capabilities?.decisions !== false;
    $("sw-rx-chat").hidden = !chatAvailable && !visitor;
    $("sw-prescription-mode").textContent = visitor ? "Suggested operator checks from the current forecast." : canDecide ? "Agent proposals require operator approval." : "This session serves forecasts only.";
    const busy = d.busy ? d.busy.split(" · ")[0] + " is working…" : "";
    $("sw-status").textContent = `AgentLogs replay · ${when(d.clock)} UTC · ${busy || (d.status === "finished" ? "finished" : d.paused ? "paused" : "running")}`;
    $("sw-chat-status").textContent = visitor ? "Rule-based answers from the published forecasts" : busy || (chatAvailable ? "Orchestrator, forecaster and impact analyst" : "Agent risk lookup available · Surge chat is offline");

    $("sw-cards").innerHTML = Object.entries(d.outlook.series).map(([id, o]) => {
      const state = o.surge_expected ? "surge" : o.surge_possible ? "possible" : "normal";
      return `<article class="panel sw-card ${state}">
        <div class="sw-card-head"><h2>${esc(LABEL[id] || id)}</h2><span class="sw-badge ${state}">${STATE[state]}</span></div>
        ${spark(d.series[id])}
        <p class="sw-note">Peak ${esc(o.peak_hour)} · q90 <b>${esc(o.peak_q10_q50_q90[2])}</b> / threshold ${esc(o.surge_threshold)}</p>
      </article>`;
    }).join("");

    if (visitor) {
      $("sw-rx").innerHTML = Object.entries(d.outlook.series).filter(([id]) => id !== "all").map(([id, o]) =>
        `<li class="sw-rx-item"><h3>${esc(LABEL[id])}</h3><p>${esc(guidance(o))}</p></li>`).join("");
      return;
    }
    const box = $("sw-feed"), atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    box.innerHTML = d.events.map(e => {
      const kind = e.type === "alert" ? "alert" : e.type === "user_message" ? "user" : e.final ? "final" : "handoff";
      const text = kind === "handoff" ? e.text.split("\n")[0].slice(0, 140) : e.text;
      const who = esc(NAMES[e.agent_id] || e.agent_id) + (kind === "handoff" && e.to ? " → " + esc(NAMES[e.to] || e.to) : "");
      return `<li class="sw-ev ${kind}"><span class="sw-who">${who} <time>${hhmm(e.ts)}</time></span><span class="sw-text">${esc(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")}</span></li>`;
    }).join("") || (chatAvailable ? `<li class="dark-empty">Ask a question, or wait for an automatic surge alert.</li>` : "");
    if (atBottom) box.scrollTop = box.scrollHeight;

    $("sw-rx").innerHTML = d.prescriptions.map(p => `<li class="sw-rx-item">
      <span class="sw-state ${esc(p.status)}">${esc(p.status.replace(/_/g, " "))}</span>
      <h3>${esc(p.action.replace(/_/g, " "))} · ${esc(LABEL[p.series] || p.series)}</h3>
      <p>Peak ${esc(p.peak_hour)} · q50 ${esc(p.peak_q50)} · q90 ${esc(p.peak_q90)}</p>
      ${p.status === "awaiting_approval" && canDecide ? `<div class="sw-actions"><button class="primary" data-id="${esc(p.id)}" data-d="approve">Approve</button><button class="quiet" data-id="${esc(p.id)}" data-d="reject">Reject</button></div>` : ""}
    </li>`).join("") || `<li class="dark-empty">No prescriptions.</li>`;
  }

  function showUnavailable(data) {
    latest = null; chatAvailable = false;
    const state = data.status === "warming_up" ? "Surge forecast is warming up." : "Surge forecast is unavailable.";
    const message = [state, data.detail || data.error].filter(Boolean).join(" ");
    family.disabled = true;
    $("demand-summary").textContent = message;
    $("demand-clock").textContent = "AgentLogs session replay";
    $("sw-offline").textContent = message;
    $("sw-offline").hidden = false; $("sw-body").hidden = true;
    $("sw-status").textContent = state;
    $("sw-chat-status").textContent = visitor ? "Risk lookup available · Session forecast unavailable" : "Agent risk lookup available · Surge chat is offline";
    if (!visitor) $("sw-feed").replaceChildren();
  }

  async function poll() {
    clearTimeout(timer);
    if (polling || document.hidden || (location.hash !== "#surge" && chat.hidden && $("predictions").hidden)) return;
    polling = true;
    try {
      const r = await fetch("/api/surge", {cache: "no-store", signal: AbortSignal.timeout(10000)});
      const data = await r.json();
      if (data.access === "public") publicMode();
      if (!r.ok || ["unavailable", "warming_up"].includes(data.status) || !data.outlook?.series) showUnavailable(data);
      else render(data);
    } catch { showUnavailable({}); }
    finally {
      polling = false;
      if (!document.hidden && (location.hash === "#surge" || !chat.hidden || !$("predictions").hidden)) timer = setTimeout(poll, 2000);
    }
  }

  async function post(path, body) {
    const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || r.statusText);
    return data;
  }
  const fail = err => { $("sw-error").textContent = err.message; $("sw-error").hidden = false; };
  async function answerRisk() {
    const answer = $("sw-risk-answer");
    answer.hidden = false; answer.textContent = "Looking up the current risk window…";
    $("sw-error").hidden = true;
    answer.textContent = await window.SentinelAgentRisk.answer();
  }
  function visitorMessage(role, text) {
    const item = document.createElement("li"), who = document.createElement("span"), body = document.createElement("span");
    item.className = "sw-ev " + (role === "You" ? "user" : "final");
    who.className = "sw-who"; who.textContent = role;
    body.className = "sw-text"; body.textContent = text;
    item.append(who, body);
    const box = $("sw-feed");
    box.append(item);
    if (box.children.length > 32) box.firstElementChild.remove();
    box.scrollTop = box.scrollHeight;
    return body;
  }
  async function visitorQuestion(question) {
    $("sw-error").hidden = true;
    visitorMessage("You", question);
    const reply = visitorMessage("Forecast lookup", "Looking up the forecast…");
    const id = question.match(/\bagent_[a-z0-9_]+\b/i)?.[0].toLowerCase();
    let answer;
    if (id || /unauthori[sz]ed|malicious|rogue|\bpolicy\b|\bdeni(ed|al|als)\b/i.test(question)) answer = await window.SentinelAgentRisk.answer(id);
    else if (/\b(surge|demand|sessions?|capacity|prescri\w*|recommend\w*|peak|forecast|threshold|quota|headroom|gpt|claude|sonnet|opus|families)\b/i.test(question)) answer = visitorDemand(question);
    else if (/\brisk\b|\belevated\b/i.test(question)) answer = await window.SentinelAgentRisk.answer();
    else answer = "Choose an agent-risk or session-demand question below, or ask about the forecast for GPT, Claude Sonnet or Claude Opus.";
    reply.textContent = answer;
  }
  $("sw-risk-question").addEventListener("click", () => visitor ? visitorQuestion(window.SentinelAgentRisk.question) : answerRisk());
  $("sw-demand-question").addEventListener("click", () => visitorQuestion($("sw-demand-question").textContent));
  const normalize = question => question.toLowerCase().replace(/[^a-z0-9 ]/g, "").trim().replace(/\s+/g, " ");

  $("sw-ask").addEventListener("submit", async e => {
    e.preventDefault();
    const text = $("sw-q").value.trim();
    if (!text) return;
    if (visitor) {
      $("sw-q").value = "";
      await visitorQuestion(text); return;
    }
    if (normalize(text) === normalize(window.SentinelAgentRisk.question)) {
      $("sw-q").value = "";
      await answerRisk(); return;
    }
    if (!chatAvailable) { fail(new Error("Surge chat is unavailable. Select the agent-risk question for the current ranking.")); return; }
    try { await post("/api/surge/chat", {text}); $("sw-q").value = ""; $("sw-error").hidden = true; poll(); } catch (err) { fail(err); }
  });
  $("sw-rx").addEventListener("click", async e => {
    const b = e.target.closest("button[data-id]");
    if (!b || visitor) return;
    b.disabled = true;
    try { await post("/api/surge/decisions", {id: b.dataset.id, decision: b.dataset.d}); poll(); } catch (err) { b.disabled = false; fail(err); }
  });
  window.addEventListener("hashchange", poll);
  document.addEventListener("visibilitychange", poll);
  poll();
})();
