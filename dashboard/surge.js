/* Sentinel Surge console: forecast charts, chat with visible agent-to-agent traffic, 3D agent graph. */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const NAMES = {operator: "You", orchestrator: "Orchestrator", forecaster: "Forecaster",
    impact_analyst: "Impact analyst", validator: "Validator", approval_gate: "Approval gate",
    stream_replayer: "Stream replayer"};
  const LABEL = {all: "All agents", "claude-sonnet": "Claude Sonnet", "claude-opus": "Claude Opus", gpt: "GPT"};
  const color = a => `var(--${a}, var(--teal))`;
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const hhmm = iso => new Date(iso).toISOString().slice(11, 16);
  const day = iso => new Date(iso).toLocaleDateString("en-GB", {weekday: "short", day: "2-digit", month: "short", timeZone: "UTC"});
  const num = new Intl.NumberFormat("en");
  let graph = null, rendered = new Set(), lastBusy = "";

  // Minimal, safe markdown: escape first, then bold / code / bullet lists / paragraphs.
  function md(text) {
    const lines = esc(text).split("\n");
    let html = "", list = false;
    for (const raw of lines) {
      const line = raw.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/`([^`]+)`/g, "<code>$1</code>");
      const bullet = line.match(/^\s*(?:[-*•]|\d+\.)\s+(.*)/);
      if (bullet) { if (!list) { html += "<ul>"; list = true; } html += `<li>${bullet[1]}</li>`; continue; }
      if (list) { html += "</ul>"; list = false; }
      if (line.trim().replace(/^#+\s*/, "")) html += `<p>${line.replace(/^#+\s*/, "")}</p>`;
    }
    return html + (list ? "</ul>" : "");
  }

  // ------------------------------------------------------------------ forecast charts
  function chart(id, s) {
    const W = 420, H = 118, P = {l: 30, r: 6, t: 6, b: 16};
    const pts = [...s.past.map(p => ({t: p[0], v: p[1]})), ...s.forecast.map(f => ({t: f[0]}))];
    const n = pts.length, past = s.past.length;
    const vals = [s.threshold, ...s.past.map(p => p[1] ?? 0), ...s.forecast.map(f => f[3])];
    const max = Math.max(...vals) * 1.08 || 1;
    const x = i => P.l + (W - P.l - P.r) * i / (n - 1), y = v => P.t + (H - P.t - P.b) * (1 - v / max);
    const fc = s.forecast.map((f, i) => ({i: past + i, q10: f[1], q50: f[2], q90: f[3]}));
    const band = fc.map(f => `${x(f.i)},${y(f.q90)}`).join(" ") + " " + [...fc].reverse().map(f => `${x(f.i)},${y(f.q10)}`).join(" ");
    const line = s.past.map((p, i) => p[1] == null ? null : `${x(i)},${y(p[1])}`).filter(Boolean).join(" ");
    const med = fc.map(f => `${x(f.i)},${y(f.q50)}`).join(" ");
    const peak = fc.reduce((a, b) => b.q90 > a.q90 ? b : a);
    const above50 = fc.filter(f => f.q50 > s.threshold), above90 = fc.filter(f => f.q90 > s.threshold);
    const state = above50.length ? "surge" : above90.length ? "possible" : "normal";
    const badge = {surge: "Surge expected", possible: "Surge possible", normal: "Normal"}[state];
    const first = (above50[0] || above90[0]);
    const ticks = [0, Math.floor(past / 2), past, n - 1].map(i => `<text x="${x(i)}" y="${H - 3}" text-anchor="middle">${hhmm(pts[i].t)}</text>`).join("");
    return `<article class="chart ${state}">
      <div class="chart-head"><h3>${LABEL[id] || esc(id)}</h3><span class="badge ${state}">${badge}</span></div>
      <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${LABEL[id]}: observed sessions and 24 hour forecast">
        <g font-size="9" fill="#6b7c84">${ticks}<text x="${P.l - 4}" y="${y(max / 1.08) + 3}" text-anchor="end">${Math.round(max / 1.08)}</text><text x="${P.l - 4}" y="${H - P.b}" text-anchor="end">0</text></g>
        <line x1="${x(past)}" x2="${x(past)}" y1="${P.t}" y2="${H - P.b}" stroke="#9fb0b8" stroke-dasharray="2 3"/>
        <polygon points="${band}" fill="#c9ccf3" opacity=".85"/>
        <polyline points="${med}" fill="none" stroke="#5a63c9" stroke-width="2"/>
        <polyline points="${line}" fill="none" stroke="#162631" stroke-width="1.6"/>
        <line x1="${P.l}" x2="${W - P.r}" y1="${y(s.threshold)}" y2="${y(s.threshold)}" stroke="#c0392b" stroke-dasharray="5 4" stroke-width="1.3"/>
        <circle cx="${x(peak.i)}" cy="${y(peak.q90)}" r="3" fill="#c0392b"/>
      </svg>
      <p class="note">Threshold ${Math.round(s.threshold)}/h · peak ${hhmm(pts[peak.i].t)} q50 ${peak.q50.toFixed(0)} · q90 ${peak.q90.toFixed(0)}${first ? ` · first above threshold ${hhmm(pts[first.i].t)}` : ""}</p>
    </article>`;
  }

  // ------------------------------------------------------------------ chat feed
  function item(e) {
    const who = e.agent_id, to = e.data?.to, t = `<time>${hhmm(e.ts)}</time>`;
    const li = document.createElement("li");
    li.style.setProperty("--c", color(who));
    if (e.type === "user_message") {
      li.className = "msg user";
      li.innerHTML = `<div class="who">You → ${esc(NAMES[to] || to)} ${t}</div>${md(e.text)}`;
    } else if (e.type === "alert") {
      li.className = "alert";
      li.innerHTML = `<b>⚠ ${esc(NAMES[who])}</b> ${esc(e.text)}`;
    } else if (e.type === "tool_call") {
      li.innerHTML = `<details class="tool"><summary>🔧 ${esc(NAMES[who])} · ${esc(e.text)}</summary><div class="result">${esc(e.data?.result)}</div></details>`;
    } else if (e.type === "usage") {
      li.className = "usage";
      const url = e.data?.trace_url;
      li.innerHTML = `${esc(e.text)}${url ? ` · <a href="${esc(url)}" target="_blank" rel="noopener">Langfuse trace</a>` : ""}`;
    } else if (to === "operator" || e.data?.final) {
      li.className = "msg" + (e.data?.final ? " final" : "") + (e.data?.error ? " error" : "");
      li.innerHTML = `<div class="who">${esc(NAMES[who])} → You ${t}</div>${md(e.text)}`;
    } else {
      const body = e.text || "";
      li.innerHTML = `<details class="handoff" ${body.length < 160 ? "open" : ""}><summary><b style="color:${color(who)}">${esc(NAMES[who] || who)}</b><span class="arrow">→</span><b style="color:${color(to)}">${esc(NAMES[to] || to)}</b> ${e.type === "task_assigned" ? "asks" : "replies"} ${t}${body.length >= 160 ? ` · ${esc(body.slice(0, 110))}…` : ""}</summary><div class="body">${md(body)}</div></details>`;
    }
    return li;
  }

  function renderFeed(events) {
    const feed = $("feed");
    const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80;
    let added = false;
    for (const e of events) {
      if (rendered.has(e.id)) continue;
      rendered.add(e.id);
      feed.appendChild(item(e));
      added = true;
    }
    if (added && atBottom) feed.scrollTop = feed.scrollHeight;
  }

  // ------------------------------------------------------------------ agents + prescriptions
  function renderAgents(s) {
    $("agent-list").innerHTML = s.agents.map(a => `<li style="--c:${color(a.id)}"><span class="st ${a.status === "active" ? "active" : ""}"></span><b>${esc(a.name)}</b><small>${esc(a.message || a.status)}</small></li>`).join("");
    if (graph) graph.update({...s, agents: s.agents.map(a => ({...a, status: "active"}))});
  }

  function renderRx(list) {
    if (!list.length) return;
    $("rx-list").innerHTML = list.map(p => `<li class="rx">
      <span class="state ${esc(p.status.replace(/d$/, "d"))}">${esc(p.status.replace(/_/g, " "))}</span>
      <h3>${esc(p.action.replace(/_/g, " "))} · ${esc(LABEL[p.series] || p.series)}</h3>
      <p>${esc(p.what)}</p>
      <p><b>Peak ${esc(p.peak_hour)}</b> · q50 ${esc(p.peak_q50)} · q90 ${esc(p.peak_q90)}</p>
      <p>${esc(p.rationale)}</p><p><i>If only the median happens:</i> ${esc(p.if_median_only)}</p>
      ${p.status === "awaiting_approval" ? `<div class="actions"><button class="approve" data-id="${esc(p.id)}" data-d="approve">Approve</button><button class="reject" data-id="${esc(p.id)}" data-d="reject">Reject</button></div>` : ""}
    </li>`).join("");
  }

  // ------------------------------------------------------------------ header + loop
  function render(s) {
    const st = s.stream;
    $("clock").textContent = `${day(st.clock)} ${hhmm(st.clock)}`;
    $("replayed").textContent = num.format(st.replayed);
    $("forecasts").textContent = num.format(st.forecasts_made);
    $("inference").textContent = `${st.inference_ms} ms / forecast`;
    const u = s.usage;
    $("usage").textContent = `${u.llm_calls} calls · ${num.format(u.input + u.output)} tok · $${u.cost_usd.toFixed(4)}`;
    const pill = $("stream-state");
    pill.className = "pill " + (s.busy ? "thinking" : st.paused ? "paused" : "live");
    pill.textContent = s.busy ? "Stream paused · agents deliberating" : st.paused ? "Paused" : "Live replay";
    $("pause").textContent = st.user_paused ? "Resume stream" : "Pause stream";
    if (s.links?.dashboard) $("dashboard-link").href = s.links.dashboard;
    $("origin").textContent = `Forecast made ${day(st.origin)} ${hhmm(st.origin)} UTC by Timestral-28M from the stream in ClickHouse; re-forecast every hour.`;
    $("charts").innerHTML = Object.entries(st.series).map(([id, v]) => chart(id, v)).join("");
    $("working").hidden = !s.busy;
    $("working-text").textContent = `${s.busy} is working… (watch the hand-offs below and in the graph)`;
    if (lastBusy && !s.busy) $("question").focus();
    lastBusy = s.busy;
    renderFeed(s.chat);
    renderAgents(s);
    renderRx(s.prescriptions);
  }

  async function poll() {
    try {
      const r = await fetch("/api/state", {cache: "no-store", signal: AbortSignal.timeout(6000)});
      if (!r.ok) throw new Error(r.statusText);
      render(await r.json());
      $("error").hidden = true;
    } catch (err) {
      $("stream-state").className = "pill"; $("stream-state").textContent = "Reconnecting…";
    }
    setTimeout(poll, 1000);
  }

  async function post(path, body) {
    const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || r.statusText);
    return data;
  }

  async function send(text) {
    text = text.trim();
    if (!text) return;
    try { await post("/api/chat", {text}); $("question").value = ""; }
    catch (err) { $("error").textContent = err.message; $("error").hidden = false; }
  }

  $("ask").addEventListener("submit", e => { e.preventDefault(); send($("question").value); });
  $("question").addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send($("question").value); } });
  $("chips").addEventListener("click", e => { if (e.target.tagName === "BUTTON") send(e.target.textContent); });
  $("pause").addEventListener("click", () => post("/api/stream", {action: $("pause").textContent.startsWith("Pause") ? "pause" : "resume"}));
  $("rx-list").addEventListener("click", async e => {
    const b = e.target.closest("button[data-id]");
    if (!b) return;
    b.disabled = true;
    try { await post("/api/decisions", {id: b.dataset.id, decision: b.dataset.d}); }
    catch (err) { $("error").textContent = err.message; $("error").hidden = false; b.disabled = false; }
  });
  if (window.AgentGraph) {
    try { graph = new window.AgentGraph($("agent-graph")); } catch { graph = null; }
  }
  $("graph-reset").addEventListener("click", () => graph?.reset());
  poll();
})();
