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
  let timer = 0, lastRun = "", polling = false, latest = null, chatAvailable = false, canDecide = false;
  let visitor = false, valHorizon = "h24";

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
      <section id="sw-validation" class="panel sw-validation-panel" aria-labelledby="sw-val-title" hidden>
        <div class="panel-head"><div><h2 id="sw-val-title">Backtest validation</h2><p id="sw-val-sub">Held-out Sept 2026 performance vs. naive baselines</p></div>
          <div class="sw-seg" role="group" aria-label="Backtest horizon">
            <button type="button" data-val-h="h24" aria-pressed="true">24 h</button>
            <button type="button" data-val-h="h48" aria-pressed="false">48 h</button>
          </div>
        </div>
        <details class="risk-method" open><summary>Data, method and validation</summary><div id="sw-val-method"><p>Waiting for backtest metrics.</p></div></details>
        <div id="sw-val-table" class="table-wrap sw-val-table"></div>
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
    canDecide = false;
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
  family.addEventListener("change", () => { if (latest) { renderDemand(latest); renderValidation(latest); } });

  function pct(value) { return typeof value === "number" && Number.isFinite(value) ? (value * 100).toFixed(1) + "%" : "—"; }
  function renderValidation(d) {
    const v = d.validation;
    if (!v || !v.horizons) {
      $("sw-validation").hidden = true;
      $("demand-method").innerHTML = "<p>Backtest validation metrics are unavailable.</p>";
      return;
    }
    const h24 = v.horizons.h24;
    const h48 = v.horizons.h48;
    const selectedId = family.value || "all";
    const s24 = h24?.series?.find(r => r.series === selectedId);
    const s48 = h48?.series?.find(r => r.series === selectedId);
    const spikeNote = row => !row ? "—" : row.spike_hours > 0
      ? `${row.spike_hours} holdout surge hours · q90 catches ${pct(row["q90_1-6h_recall"])} (1–6 h) / ${pct(row["q90_7-24h_recall"])} (7–24 h) at ${pct(row["q90_1-6h_precision"])} precision`
      : "0 holdout hours above training p95 threshold";
    $("demand-method").innerHTML = `<dl>
      <div><dt>Source</dt><dd>${esc(v.source)}</dd></div>
      <div><dt>Estimator</dt><dd>${esc(v.model)} · ${esc(v.method)}</dd></div>
      <div><dt>Model limits</dt><dd>${esc(v.limitation)}</dd></div>
      <div><dt>${esc(LABEL[selectedId] || selectedId)} · 24 h holdout</dt><dd>${s24 ? `WQL ${esc(s24.timestral_wql)} vs ${esc(s24.baseline_wql)} (${esc(s24.best_baseline.replaceAll("_", " "))}, +${pct(s24.skill_vs_baseline)} skill) · 80% coverage ${pct(s24.coverage_80)} · ${esc(spikeNote(s24))}` : "—"}</dd></div>
      ${s48 ? `<div><dt>${esc(LABEL[selectedId] || selectedId)} · 48 h holdout</dt><dd>WQL ${esc(s48.timestral_wql)} vs ${esc(s48.baseline_wql)} (+${pct(s48.skill_vs_baseline)} skill) · 80% coverage ${pct(s48.coverage_80)}${s48.spike_hours > 0 ? ` · q90 25–48 h recall ${pct(s48["q90_25-48h_recall"])}` : ""}</dd></div>` : ""}
    </dl>`;

    const active = v.horizons[valHorizon] || h24 || h48;
    if (!active) { $("sw-validation").hidden = true; return; }
    $("sw-validation").hidden = false;
    $("sw-validation").querySelectorAll("[data-val-h]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.valH === valHorizon)));
    const meta = active.meta || {};
    $("sw-val-sub").textContent = `${meta.horizon_h || 24} h horizon · ${meta.origins || 0} rolling origins every ${meta.stride_h || 6} h · ${meta.context_h || 504} h context`;
    $("sw-val-method").innerHTML = `<dl>
      <div><dt>Source</dt><dd>${esc(v.source)}</dd></div>
      <div><dt>Model</dt><dd>${esc(v.model)} (${esc(String(v.checkpoint || "").slice(0, 10))})</dd></div>
      <div><dt>Method</dt><dd>${esc(v.method)}</dd></div>
      <div><dt>Model limits</dt><dd>${esc(v.limitation)}</dd></div>
    </dl>`;
    const show48 = valHorizon === "h48";
    $("sw-val-table").innerHTML = `<table><thead><tr>
      <th scope="col">Series</th><th scope="col">Threshold (p95)</th><th scope="col">Holdout surges</th>
      <th scope="col">Timestral WQL</th><th scope="col">Best baseline</th><th scope="col">Skill</th>
      <th scope="col">80% coverage</th><th scope="col">q90 1–6 h recall / prec</th><th scope="col">q90 7–24 h recall / prec</th>
      ${show48 ? '<th scope="col">q90 25–48 h recall / prec</th>' : ""}
    </tr></thead><tbody>${(active.series || []).map(r => `<tr>
      <th scope="row">${esc(LABEL[r.series] || r.series)}</th>
      <td class="sw-val-num">${esc(r.threshold)}</td>
      <td class="sw-val-num">${esc(r.spike_hours)}</td>
      <td class="sw-val-num">${esc(r.timestral_wql)}</td>
      <td class="sw-val-num">${esc(r.baseline_wql)} (${esc(String(r.best_baseline || "").replaceAll("_", " "))})</td>
      <td class="sw-val-num">+${pct(r.skill_vs_baseline)}</td>
      <td class="sw-val-num">${pct(r.coverage_80)}</td>
      <td class="sw-val-num">${r.spike_hours > 0 ? `${pct(r["q90_1-6h_recall"])} / ${pct(r["q90_1-6h_precision"])}` : "—"}</td>
      <td class="sw-val-num">${r.spike_hours > 0 ? `${pct(r["q90_7-24h_recall"])} / ${pct(r["q90_7-24h_precision"])}` : "—"}</td>
      ${show48 ? `<td class="sw-val-num">${r.spike_hours > 0 ? `${pct(r["q90_25-48h_recall"])} / ${pct(r["q90_25-48h_precision"])}` : "—"}</td>` : ""}
    </tr>`).join("")}</tbody></table>`;
  }
  root.addEventListener("click", e => {
    const b = e.target.closest("[data-val-h]");
    if (!b || !latest) return;
    valHorizon = b.dataset.valH;
    renderValidation(latest);
  });

  function render(d) {
    latest = d;
    if (big.open) drawBig();
    renderDemand(d);
    renderValidation(d);
    $("sw-offline").hidden = true; $("sw-body").hidden = false;
    if (d.run_id !== lastRun) { lastRun = d.run_id; if (!visitor) $("sw-feed").replaceChildren(); }
    chatAvailable = !visitor && d.capabilities?.chat !== false;
    canDecide = !visitor && d.capabilities?.decisions !== false;
    $("sw-rx-chat").hidden = !chatAvailable && !visitor;
    $("sw-prescription-mode").textContent = visitor ? "Suggested operator checks from the current forecast." : canDecide ? "Agent proposals require operator approval." : "This session serves forecasts only.";
    const busy = d.busy ? d.busy.split(" · ")[0] + " is working…" : "";
    $("sw-status").textContent = `AgentLogs replay · ${when(d.clock)} UTC · ${busy || (d.status === "finished" ? "finished" : d.paused ? "paused" : "running")}`;
    $("sw-chat-status").textContent = visitor ? "Rule-based answers from the published forecasts" : busy || (chatAvailable ? "Orchestrator, forecaster and impact analyst" : "Agent risk lookup available · Surge chat is offline");

    $("sw-cards").innerHTML = Object.entries(d.outlook.series).map(([id, o]) => {
      const state = o.surge_expected ? "surge" : o.surge_possible ? "possible" : "normal";
      return `<article class="panel sw-card ${state}">
        <div class="sw-card-head"><h2>${esc(LABEL[id] || id)}</h2><span class="sw-badge ${state}">${STATE[state]}</span>
          <button type="button" class="icon-button sw-expand" data-expand="${esc(id)}" aria-label="Expand the ${esc(LABEL[id] || id)} chart" title="Expand">⤢</button></div>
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
    box.innerHTML = conversation(d) || (chatAvailable ? `<li class="dark-empty">Ask a question about agent risk or session demand.</li>` : "");
    if (atBottom) box.scrollTop = box.scrollHeight;

    $("sw-rx").innerHTML = d.prescriptions.slice(0, 4).map(p => `<li class="sw-rx-item">${recommendation(p)}</li>`).join("")
      || `<li class="dark-empty">No prescriptions.</li>`;
  }

  function showUnavailable(data) {
    latest = null; chatAvailable = false; canDecide = false;
    const state = data.status === "warming_up" ? "Surge forecast is warming up." : "Surge forecast is unavailable.";
    const message = [state, data.detail || data.error].filter(Boolean).join(" ");
    family.disabled = true;
    $("demand-summary").textContent = message;
    $("demand-clock").textContent = "AgentLogs session replay";
    $("sw-offline").textContent = message;
    $("sw-offline").hidden = false; $("sw-body").hidden = true;
    $("sw-status").textContent = state;
    $("sw-chat-status").textContent = visitor ? "Risk lookup available · Session forecast unavailable" : "Agent risk lookup available · Surge chat is offline";
    if (data.validation) renderValidation(data);
    if (!visitor) $("sw-feed").replaceChildren();
  }

  // ---- chat: one turn per user question; agent work folds into a dropdown, the answer and the
  //      recommendation are shown on their own.
  const openSteps = new Set();
  const pretty = a => a.replace(/_/g, " ").replace(/^./, c => c.toUpperCase());

  function recommendation(p) {
    const waiting = p.status === "awaiting_approval" && canDecide;
    return `<div class="sw-rec-head"><span class="sw-rec-label">Recommendation</span><span class="sw-state ${esc(p.status)}">${esc(p.status.replace(/_/g, " "))}</span></div>
      <h3>${esc(pretty(p.action))}</h3>
      <p class="sw-rec-meta">${esc(LABEL[p.series] || p.series)} · peak ${esc(p.peak_hour)}</p>
      <dl class="sw-rec-nums"><div><dt>q50</dt><dd>${esc(p.peak_q50)}</dd></div><div><dt>q90</dt><dd>${esc(p.peak_q90)}</dd></div></dl>
      ${waiting ? `<div class="sw-actions"><button class="primary" data-id="${esc(p.id)}" data-d="approve">Approve</button><button class="quiet" data-id="${esc(p.id)}" data-d="reject">Reject</button></div>` : ""}`;
  }

  function markdown(text) {  // small, escape-first renderer: paragraphs, lists, headings, bold, code
    const inline = t => esc(t).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/`([^`]+)`/g, "<code>$1</code>");
    let html = "", list = "";
    const close = () => { if (list) { html += `</${list}>`; list = ""; } };
    for (const raw of text.split("\n")) {
      const line = raw.trim();
      if (/^\|.*\|$/.test(line)) {  // markdown table row; the |---| separator row is skipped
        if (/^\|[\s:|-]+\|$/.test(line)) continue;
        if (list !== "table") { close(); html += "<table>"; list = "table"; }
        html += "<tr>" + line.slice(1, -1).split("|").map(c => `<td>${inline(c.trim())}</td>`).join("") + "</tr>";
        continue;
      }
      const bullet = line.match(/^[-*•]\s+(.*)/), num = line.match(/^\d+[.)]\s+(.*)/), head = line.match(/^#{1,4}\s+(.*)/);
      if (bullet || num) {
        const kind = bullet ? "ul" : "ol";
        if (list !== kind) { close(); html += `<${kind}>`; list = kind; }
        html += `<li>${inline((bullet || num)[1])}</li>`;
      } else {
        close();
        if (head) html += `<h4>${inline(head[1])}</h4>`;
        else if (line && !/^-{3,}$/.test(line)) html += `<p>${inline(line)}</p>`;
      }
    }
    close();
    return html;
  }

  function conversation(d) {
    const turns = [];
    let cur = null;
    for (const e of d.events) {
      if (e.type === "alert") continue;
      if (e.type === "user_message" && e.to === "approval_gate") { cur = {note: e, steps: []}; turns.push(cur); continue; }
      if (e.type === "user_message") { cur = {start: e, steps: []}; turns.push(cur); continue; }
      if (!cur || cur.note) continue;
      if (e.final) cur.answer = e;
      else { cur.steps.push(e); if (e.prescription) cur.rx = e.prescription; }
    }
    const rx = Object.fromEntries(d.prescriptions.map(p => [p.id, p]));
    return turns.map((t, i) => {
      if (t.note) return `<li class="sw-note-line">${esc(t.note.text)} · ${hhmm(t.note.ts)}</li>`;
      const key = t.start.ts;
      const working = !t.answer && i === turns.length - 1 && d.busy;
      const head = `<div class="sw-q"><p>${esc(t.start.text)}</p><time>${hhmm(t.start.ts)}</time></div>`;
      const steps = t.steps.length || working ? `<details class="sw-steps" data-key="${esc(key)}"${openSteps.has(key) ? " open" : ""}>
          <summary>${working ? `<span class="sw-dot"></span>${esc(d.busy.split(" · ")[0])} is working` : "Agent work"} · ${t.steps.length} step${t.steps.length === 1 ? "" : "s"}</summary>
          <ol>${t.steps.map(e => `<li><b>${esc(NAMES[e.agent_id] || e.agent_id)}</b>${e.to ? ` → ${esc(NAMES[e.to] || e.to)}` : ""}<span>${esc(e.text.replace(/\*\*|`/g, "").split("\n")[0].slice(0, 160))}</span></li>`).join("")}</ol>
        </details>` : "";
      const answer = t.answer ? `<div class="sw-answer"><div class="sw-answer-who">${esc(NAMES[t.answer.agent_id] || t.answer.agent_id)} <time>${hhmm(t.answer.ts)}</time></div>${markdown(t.answer.text)}</div>` : "";
      const card = t.rx && rx[t.rx] ? `<div class="sw-rec">${recommendation(rx[t.rx])}</div>` : "";
      return `<li class="sw-turn">${head}${steps}${answer}${card}</li>`;
    }).join("");
  }

  // ---- expanded chart: axes, threshold, the forecast band, and a readout for any hour (mouse or arrow keys)
  const big = document.createElement("dialog");
  big.className = "sw-big";
  big.setAttribute("aria-labelledby", "sw-big-title");
  big.innerHTML = `
    <div class="sw-big-head"><div><h2 id="sw-big-title"></h2><p id="sw-big-sub"></p></div>
      <button type="button" class="icon-button" id="sw-big-close" aria-label="Close chart">✕</button></div>
    <div class="sw-big-ranges">
      <div class="sw-seg" role="group" aria-label="History"><span>History</span>
        <button type="button" data-past="24">24 h</button><button type="button" data-past="72">3 days</button><button type="button" data-past="168">7 days</button></div>
      <div class="sw-seg" role="group" aria-label="Forecast"><span>Forecast</span>
        <button type="button" data-ahead="6">6 h</button><button type="button" data-ahead="12">12 h</button><button type="button" data-ahead="24">24 h</button><button type="button" data-ahead="48">48 h</button></div>
    </div>
    <div id="sw-big-readout" class="sw-big-readout" aria-live="polite"></div>
    <div id="sw-big-chart" class="sw-big-chart" tabindex="0" aria-label="Hourly sessions chart. Use the left and right arrow keys to move between hours."></div>
    <div class="sw-big-legend"><span class="obs">Observed</span><span class="med">Forecast median (q50)</span><span class="band">Range q10–q90</span><span class="thr">Surge threshold</span></div>`;
  document.body.append(big);
  let bigSeries = "", bigIdx = null, bigTime = null;  // the cursor sticks to an hour, not a position
  let bigPast = 24, bigAhead = 24;
  const BW = 960, BH = 380, M = {l: 46, r: 18, t: 18, b: 34};

  function points() {  // the selected history and forecast window of the open series
    const s = latest.detail?.[bigSeries] || latest.series[bigSeries];
    const past = s.past.slice(-bigPast).map(p => ({t: p[0], v: p[1]}));
    const fc = s.forecast.slice(0, bigAhead).map((f, i) => ({t: f[0], q10: f[1], q50: f[2], q90: f[3], fc: true, ahead: i + 1}));
    return {all: past.concat(fc), off: past.length, threshold: s.threshold};
  }

  function drawBig() {
    if (!latest || !latest.series[bigSeries]) return;
    const o = latest.outlook.series[bigSeries];
    const {all, off, threshold} = points(), n = all.length, s = {threshold};
    if (!n) return;
    big.querySelectorAll("[data-past]").forEach(b => b.setAttribute("aria-pressed", String(+b.dataset.past === bigPast)));
    big.querySelectorAll("[data-ahead]").forEach(b => b.setAttribute("aria-pressed", String(+b.dataset.ahead === bigAhead)));
    const every = n <= 60 ? 6 : n <= 120 ? 12 : 24;
    const top = Math.max(s.threshold, ...all.map(p => p.fc ? p.q90 : p.v ?? 0)) * 1.1 || 1;
    const step = Math.pow(10, Math.floor(Math.log10(top / 4)));
    const tick = [1, 2, 2.5, 5, 10].map(k => k * step).find(k => top / k <= 5) || step * 10;
    const max = Math.ceil(top / tick) * tick;
    const x = i => M.l + (BW - M.l - M.r) * i / Math.max(1, n - 1), y = v => BH - M.b - (BH - M.t - M.b) * v / max;
    const fc = all.slice(off);
    bigIdx = bigTime ? all.findIndex(p => p.t === bigTime) : -1;
    if (bigIdx < 0) bigIdx = fc.length ? off + fc.reduce((best, p, i, a) => p.q90 > a[best].q90 ? i : best, 0) : Math.max(0, n - 1);  // forecast peak
    bigTime = all[bigIdx].t;
    let grid = "";
    for (let v = 0; v <= max + 1e-9; v += tick) {
      grid += `<line x1="${M.l}" x2="${BW - M.r}" y1="${y(v)}" y2="${y(v)}" class="g"/><text x="${M.l - 8}" y="${y(v) + 4}" text-anchor="end">${+v.toFixed(1)}</text>`;
    }
    all.forEach((p, i) => {
      const d = new Date(p.t), h = d.getUTCHours();
      if (h % every) return;
      const label = h === 0 ? d.toLocaleDateString("en-GB", {weekday: "short", day: "2-digit", timeZone: "UTC"}) : hhmm(p.t);
      grid += `<line x1="${x(i)}" x2="${x(i)}" y1="${BH - M.b}" y2="${BH - M.b + 5}" class="g"/><text x="${x(i)}" y="${BH - M.b + 19}" text-anchor="middle">${label}</text>`;
    });
    const band = fc.map((p, i) => `${x(off + i)},${y(p.q90)}`).concat(fc.map((p, i) => `${x(off + i)},${y(p.q10)}`).reverse()).join(" ");
    const med = fc.map((p, i) => `${x(off + i)},${y(p.q50)}`).join(" ");
    const obs = all.slice(0, off).map((p, i) => p.v == null ? "" : `${i && all[i - 1].v != null ? "L" : "M"}${x(i)},${y(p.v)}`).join(" ");
    const h = all[bigIdx];
    const dots = h.fc
      ? `<circle cx="${x(bigIdx)}" cy="${y(h.q90)}" r="3.5" class="dq"/><circle cx="${x(bigIdx)}" cy="${y(h.q50)}" r="4.5" class="dm"/><circle cx="${x(bigIdx)}" cy="${y(h.q10)}" r="3.5" class="dq"/>`
      : h.v == null ? "" : `<circle cx="${x(bigIdx)}" cy="${y(h.v)}" r="4.5" class="do"/>`;
    $("sw-big-chart").innerHTML = `<svg viewBox="0 0 ${BW} ${BH}" aria-hidden="true">${grid}
      <rect x="${x(off)}" y="${M.t}" width="${BW - M.r - x(off)}" height="${BH - M.t - M.b}" class="fz"/>
      <text x="${x(off) + 6}" y="${M.t + 12}" class="lbl">Forecast →</text>
      ${fc.length > 24 ? `<line x1="${x(off + 24)}" x2="${x(off + 24)}" y1="${M.t}" y2="${BH - M.b}" class="h24"/><text x="${x(off + 24) + 5}" y="${BH - M.b - 6}" class="lbl">25–48 h</text>` : ""}
      <polygon points="${band}" class="band"/><polyline points="${med}" class="med"/><path d="${obs}" class="obs"/>
      <line x1="${M.l}" x2="${BW - M.r}" y1="${y(s.threshold)}" y2="${y(s.threshold)}" class="thr"/>
      <text x="${BW - M.r - 4}" y="${y(s.threshold) - 6}" text-anchor="end" class="thr-l">threshold ${esc(s.threshold)}</text>
      <line x1="${x(bigIdx)}" x2="${x(bigIdx)}" y1="${M.t}" y2="${BH - M.b}" class="cur"/>${dots}</svg>`;
    const state = o.surge_expected ? "surge" : o.surge_possible ? "possible" : "normal";
    $("sw-big-title").innerHTML = `${esc(LABEL[bigSeries] || bigSeries)} <span class="sw-badge ${state}">${STATE[state]}</span>`;
    const span = h => h % 24 ? `${h} h` : h === 24 ? "24 h" : `${h / 24} days`;
    $("sw-big-sub").textContent = `Sessions per hour · last ${span(off)} observed, next ${fc.length} h forecast by Timestral · alerts use the next 24 h`;
    const when2 = `${when(h.t)} UTC`;
    $("sw-big-readout").innerHTML = h.fc
      ? `<b>${when2}</b> · ${h.ahead} h ahead · forecast <span>q10 <b>${h.q10}</b></span><span>q50 <b>${h.q50}</b></span><span>q90 <b>${h.q90}</b></span>
         <em class="${h.q50 > s.threshold ? "surge" : h.q90 > s.threshold ? "possible" : ""}">${h.q50 > s.threshold ? "surge expected" : h.q90 > s.threshold ? "surge possible" : "below threshold"}</em>`
      : `<b>${when2}</b> · observed <b>${h.v ?? "—"}</b> sessions <em class="${h.v > s.threshold ? "surge" : ""}">${h.v > s.threshold ? "above threshold" : "below threshold"}</em>`;
  }

  function openBig(id) { bigSeries = id; bigTime = null; drawBig(); if (!big.open) big.showModal(); $("sw-big-chart").focus(); }
  $("sw-cards").addEventListener("click", e => { const b = e.target.closest("[data-expand]"); if (b) openBig(b.dataset.expand); });
  $("sw-big-close").addEventListener("click", () => big.close());
  big.addEventListener("click", e => {
    const b = e.target.closest("[data-past], [data-ahead]");
    if (!b) return;
    if (b.dataset.past) bigPast = +b.dataset.past; else bigAhead = +b.dataset.ahead;
    drawBig();
  });
  big.addEventListener("click", e => { if (e.target === big) big.close(); });
  $("sw-big-chart").addEventListener("mousemove", e => {
    const svg = $("sw-big-chart").querySelector("svg");
    if (!svg || !latest) return;
    const r = svg.getBoundingClientRect(), n = points().all.length;
    const vx = (e.clientX - r.left) * BW / r.width;
    const i = Math.round((vx - M.l) / (BW - M.l - M.r) * (n - 1));
    const next = Math.max(0, Math.min(n - 1, i));
    if (next !== bigIdx) { bigTime = points().all[next].t; drawBig(); }
  });
  $("sw-big-chart").addEventListener("keydown", e => {
    if (!latest || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
    e.preventDefault();
    const n = points().all.length;
    const next = e.key === "Home" ? 0 : e.key === "End" ? n - 1 : Math.max(0, Math.min(n - 1, bigIdx + (e.key === "ArrowLeft" ? -1 : 1)));
    bigTime = points().all[next].t;
    drawBig();
  });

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
    else if (/^(?:(?:hi|hello|hey)(?: there)?|good (?:morning|afternoon|evening)|help|what can you do)$/.test(normalize(question))) {
      const risk = await window.SentinelAgentRisk.answer();
      answer = "Hi! I can look up agent risk and session demand.\n\n10-minute agent risk from the synthetic replay\n" + risk +
        "\n\nFor session demand, try “Is GPT likely to surge?”";
    } else answer = "Choose an agent-risk or session-demand question below, or ask about the forecast for GPT, Claude Sonnet or Claude Opus.";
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
  $("sw-feed").addEventListener("toggle", e => {
    const k = e.target.dataset?.key;
    if (k) e.target.open ? openSteps.add(k) : openSteps.delete(k);
  }, true);
  document.addEventListener("click", async e => {
    const b = e.target.closest("#surge-view button[data-id], #sw-chat button[data-id]");
    if (!b || visitor || !canDecide) return;
    b.disabled = true;
    try { await post("/api/surge/decisions", {id: b.dataset.id, decision: b.dataset.d}); poll(); } catch (err) { b.disabled = false; fail(err); }
  });
  window.addEventListener("hashchange", poll);
  document.addEventListener("visibilitychange", poll);
  poll();
})();
