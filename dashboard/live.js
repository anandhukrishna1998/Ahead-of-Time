"use strict";

const byId = id => document.getElementById(id);
const clockFormat = new Intl.DateTimeFormat("en-GB", {timeZone: "UTC", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
const numberFormat = new Intl.NumberFormat("en", {maximumFractionDigits: 2});
const pretty = value => String(value ?? "").replaceAll("_", " ");
const capital = value => { const s = pretty(value); return s.charAt(0).toUpperCase() + s.slice(1); };
const finite = value => typeof value === "number" && Number.isFinite(value);
const time = value => Number.isFinite(new Date(value ?? NaN).getTime()) ? clockFormat.format(new Date(value)) : "—";
const measurement = (value, target) => !finite(value) ? "—" : target === "audit_coverage" ? numberFormat.format(value*100) + "%" : numberFormat.format(value);
const text = (id, value) => { byId(id).textContent = value; };
function element(tag, className = "", content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

let snapshot, selectedAgent = "", userWorkload = "", frozenEvents = null;
let posting = false, online = false, paintedChart = null;
let agentGraph = null;
let chartExplorer = null;
let currentView = "";
const viewNames = {predictions:"Predictions", explorer:"Chart Explorer", agents:"Agent Map", activity:"Event Search", forecast:"Forecasts", review:"Review Queue", overview:"Overview", surge:"Surge Forecast"};
const narrowScreen = window.matchMedia("(max-width: 760px)");
const readLocal = (key, fallback) => {
  try { return JSON.parse(localStorage.getItem("sentinel." + key)) ?? fallback; }
  catch { return fallback; }
};
const writeLocal = (key, value) => {
  try { localStorage.setItem("sentinel." + key, JSON.stringify(value)); } catch {}
};
let savedSearches = readLocal("savedSearches", []);
savedSearches = Array.isArray(savedSearches) ? savedSearches.filter(s => s && typeof s.query === "string" &&
  ["all","coordination","results","heartbeat"].includes(s.kind)).slice(0,20) : [];
const finishedStates = new Set(["stopped", "completed", "done", "failed", "error", "finished", "offline"]);
const isActive = agent => !finishedStates.has(String(agent.status).toLowerCase());
const activityGroups = {
  coordination: new Set(["agent_started", "agent_stopped", "task_assigned", "agent_message"]),
  results: new Set(["task_completed", "tool_call", "task_failed", "runtime_error"]),
  heartbeat: new Set(["heartbeat"]),
};
const signalNotes = {
  review_items: "Workers count source records with a denied request or error in each verified batch.",
  tool_calls: "Each call is a tool operation performed by a live worker during the minute.",
  flagged_sessions: "Each worker counts once if the live policy gate blocked one or more of its operations.",
  policy_alert_rate: "The rate counts blocked live worker operations per 100 observed calls.",
  audit_coverage: "Coverage is the share of expected live workers that sent a heartbeat in the minute.",
};

function renderAgents(s) {
  const agents = s.agents;
  const live = agents.filter(isActive);
  text("active-count", numberFormat.format(live.length));
  text("agent-count", live.length + " active");
  const handoff = s.events.find(e => (e.type === "task_assigned" || e.type === "agent_message") && e.data?.to &&
    (!selectedAgent || e.agent_id === selectedAgent || e.data.to === selectedAgent));
  byId("graph-handoff").hidden = !handoff;
  if (handoff) {
    const name = id => agents.find(a => a.id === id)?.name || id;
    const kind = handoff.type === "task_assigned" ? "Assignment" : "Message";
    text("graph-handoff", kind + " · " + name(handoff.agent_id) + " → " + name(handoff.data.to) + " · " + time(handoff.ts) + " UTC");
  }
  byId("graph-selection").hidden = !selectedAgent;
  if (selectedAgent) {
    const agent = agents.find(a => a.id === selectedAgent);
    text("graph-selection", ["Following " + (agent?.name || selectedAgent), agent?.status, agent?.message].filter(Boolean).join(" · "));
  }
  if (byId("agent-map").hidden) return;
  const latest = [...agents].sort((a,b) => Number(isActive(b))-Number(isActive(a)) || Date.parse(b.updated_at)-Date.parse(a.updated_at));
  const roots = latest.filter(a => !a.parent_id);
  const visible = latest.filter(a => a.parent_id);
  const allById = new Map(agents.map(a => [a.id,a]));
  const visibleById = new Map(roots.map(a => [a.id,a]));
  for (const worker of visible) {
    let node = worker;
    while (node && !visibleById.has(node.id)) {
      visibleById.set(node.id,node);
      node = allById.get(node.parent_id);
    }
  }
  const startMeta = new Map(s.events.filter(e => e.type === "agent_started").map(e => [e.agent_id, e.data || {}]));
  const fragment = document.createDocumentFragment();
  const tree = element("div", "agent-tree");
  const visited = new Set();
  function drawAgent(agent) {
    visited.add(agent.id);
    const node = element("div", "node");
    const role = pretty(agent.role || startMeta.get(agent.id)?.role || (agent.parent_id ? "worker" : "coordinator"));
    const label = agent.name || startMeta.get(agent.id)?.name || agent.id;
    const button = element("button", "agent");
    button.type = "button";
    button.dataset.agent = agent.id;
    button.setAttribute("aria-pressed", String(selectedAgent === agent.id));
    button.setAttribute("aria-label", "Filter activity for " + label);
    button.title = [agent.id,agent.workload,agent.message].filter(Boolean).join(" · ");
    const main = element("span","agent-main");
    main.append(element("strong","",label),element("small","",[agent.workload && capital(agent.workload),agent.message || capital(role)].filter(Boolean).join(" · ")));
    button.append(element("span","agent-icon",role.slice(0,1).toUpperCase()),main,element("span","agent-status"+(isActive(agent)?" working":""),capital(agent.status)));
    node.append(button);
    const children = [...visibleById.values()].filter(x => x.parent_id === agent.id && !visited.has(x.id));
    if (children.length) {
      const branch = element("div","branch");
      for (const child of children) if (!visited.has(child.id)) branch.append(drawAgent(child));
      node.append(branch);
    }
    return node;
  }
  for (const agent of visibleById.values()) {
    if (!visibleById.has(agent.parent_id) && !visited.has(agent.id)) tree.append(drawAgent(agent));
  }
  if (tree.childElementCount) fragment.append(tree);
  else fragment.append(element("p","dark-empty","Waiting for the first agent."));
  const focusedId = document.activeElement?.dataset.agent;
  byId("agent-map").replaceChildren(fragment);
  if (focusedId) [...byId("agent-map").querySelectorAll("button")].find(b => b.dataset.agent === focusedId)?.focus({preventScroll:true});
}

function renderEvents() {
  const filter = byId("event-filter").value;
  const query = byId("event-query").value.trim();
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  const source = frozenEvents || snapshot?.events || [];
  const visible = source.filter(e => {
    if (selectedAgent && e.agent_id !== selectedAgent && e.data?.to !== selectedAgent) return false;
    if (activityGroups[filter] && !activityGroups[filter].has(e.type)) return false;
    if (!terms.length) return true;
    const fields = [e.type, pretty(e.type), e.message, e.workload, e.agent_id, e.parent_id, e.data?.to, e.data?.operation, e.id].join(" ").toLowerCase();
    return terms.every(term => fields.includes(term));
  });
  const saved = savedSearches.some(s => s.query === query && s.kind === filter);
  byId("save-search").disabled = saved || (!query && filter === "all");
  text("save-search", saved ? "Saved" : "Save search");
  byId("clear-agent").hidden = !selectedAgent;
  text("stream-scope", visible.length + " of " + source.length + " recent events" + (selectedAgent ? " · " + selectedAgent : ""));
  const list = document.createDocumentFragment();
  for (const e of visible) {
    const li = element("li","event");
    const body = element("div");
    const kind = element("span","event-kind",capital(e.type));
    const route = [e.agent_id,e.data?.to].filter(Boolean).join(" → ");
    body.append(kind,element("span","event-route",route),element("p","event-message",e.message));
    li.append(element("time","",time(e.ts)),body);
    list.append(li);
  }
  if (!list.childElementCount) list.append(element("li","empty",source.length ? "No events match these filters." : "Waiting for events."));
  byId("events").replaceChildren(list);
}

function chooseWorkload(s) {
  const select = byId("workload-select");
  const workloads = new Set([
    ...s.minutes.map(r => r.workload_id), ...(s.forecast.series || []).map(r => r.workload_id),
    ...s.agents.filter(a => a.parent_id).map(a => a.workload),
  ].filter(Boolean));
  const choices = [...workloads].sort();
  const chosen = workloads.has(userWorkload) ? userWorkload : workloads.has(s.prescription?.workload_id) ? s.prescription.workload_id : choices[0];
  if ([...select.options].map(o => o.value).join("|") !== choices.join("|")) {
    select.replaceChildren(...choices.map(w => new Option(capital(w),w)));
  }
  select.disabled = !choices.length;
  select.value = chosen || "";
  return select.value;
}

function renderForecast(s) {
  const workload = chooseWorkload(s), target = byId("target-select").value;
  const f = s.forecast;
  const observed = s.minutes.filter(r => r.workload_id === workload);
  const series = f.series?.find(r => r.workload_id === workload && r.target === target);
  const points = series?.points || [];
  const first = points[0];
  const age = Math.max(0,Math.floor((Date.parse(s.now) - Date.parse(f.origin))/60000));
  const fresh = Number.isFinite(age) && age > 0 ? " · " + age + " min ago" : "";
  let detail = f.detail || capital(f.status) || "Waiting for a forecast.";
  if (f.status === "warming_up" && !s.minutes.length) {
    const firstEnd = Math.floor(Date.parse(s.started_at)/60000)*60000 + 120000;
    const remaining = Math.ceil((firstEnd-Date.parse(s.now))/1000);
    if (remaining > 0) detail += " First full minute closes in " + remaining + " s.";
  }
  text("forecast-detail",detail);
  text("model",f.model || "Waiting");
  text("origin",f.origin ? time(f.origin) + fresh : "—");
  text("input-history",finite(series?.observed_minutes) && finite(series?.context_minutes)
    ? series.observed_minutes + " of " + series.context_minutes + " input minutes measured" : "—");
  text("signal-note",signalNotes[target]);
  text("horizon",series?.horizon_minutes ? series.horizon_minutes + " min" : "—");
  const last = observed.at(-1);
  text("latest-minute",last ? measurement(last[target],target) + " · " + time(last.bucket).slice(0,5) + " UTC" : "—");
  text("first-prediction",first ? measurement(first.estimate,target) + " · to " + time(first.at).slice(0,5) + " UTC" : "—");
  const rows = observed.slice(-30).reverse().map(r => {
    const tr = element("tr");
    tr.append(element("td","",time(r.bucket)),...["review_items","tool_calls","flagged_sessions","policy_alert_rate","audit_coverage"].map(t => element("td","",measurement(r[t],t))));
    return tr;
  });
  if (!rows.length) {
    const tr = element("tr"), td = element("td","empty","Waiting for a completed minute.");
    td.colSpan = 6; tr.append(td); rows.push(tr);
  }
  byId("minute-rows").replaceChildren(...rows);
  const positiveTime = p => Number.isFinite(p.x) && finite(p.y);
  const history = observed.slice(-60).map(r => ({x:Date.parse(r.bucket)+60000,y:r[target]}));
  const projected = points.map(p => ({x:Date.parse(p.at),y:p.estimate,lo:p.low,hi:p.high}));
  const hasData = history.some(positiveTime) || projected.some(positiveTime);
  byId("range-legend").hidden = !projected.some(p => finite(p.lo) && finite(p.hi));
  byId("chart-empty").hidden = hasData;
  if (!hasData) text("chart-empty",observed.length ? "No measured values for this signal yet." : "Waiting for the first completed minute.");
  const signal = byId("target-select").selectedOptions[0].textContent;
  byId("chart").setAttribute("aria-label",signal + " for " + (workload || "a workload") + ". Latest observation " + measurement(last?.[target],target) + ". First forecast " + measurement(first?.estimate,target));
  paintedChart = {target,history,projected,hasData};
  drawChart();
}

function drawChart() {
  if (!paintedChart) return;
  const {target,history,projected,hasData} = paintedChart;
  const canvas = byId("chart"), w = Math.round(canvas.clientWidth), h = Math.round(canvas.clientHeight);
  if (!w || !h) return;
  const scale = Math.min(window.devicePixelRatio || 1,3);
  if (canvas.width !== Math.round(w*scale) || canvas.height !== Math.round(h*scale)) {
    canvas.width = Math.round(w*scale); canvas.height = Math.round(h*scale);
  }
  const ctx = canvas.getContext("2d");
  if (!ctx) {
    byId("chart-empty").hidden = false;
    text("chart-empty", "See the minute summaries below for measurements.");
    return;
  }
  ctx.setTransform(scale,0,0,scale,0,0); ctx.clearRect(0,0,w,h);
  if (!hasData) return;
  const values = [...history,...projected].filter(p => Number.isFinite(p.x));
  const minTime = Math.min(...values.map(p => p.x)), maxTime = Math.max(minTime + 60000,...values.map(p => p.x));
  const numbers = values.flatMap(p => [p.y,p.lo,p.hi]).filter(finite);
  const min = Math.min(0,...numbers), max = Math.max(1,...numbers);
  const left = 43, right = w-10, top = 14, bottom = h-26;
  const x = t => left+(right-left)*(t-minTime)/(maxTime-minTime);
  const y = v => bottom-(bottom-top)*(v-min)/(max-min);
  ctx.font = "11px Consolas, monospace"; ctx.fillStyle = "#b0b0a7"; ctx.textAlign = "right";
  for (let i=0;i<4;i++) {
    const value = min+(max-min)*i/3, py = y(value);
    ctx.fillText(measurement(value,target),left-6,py+3);
    ctx.strokeStyle = "#3e3e3a"; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(left,py); ctx.lineTo(right,py); ctx.stroke();
  }
  const bounds = projected.filter(p => finite(p.lo) && finite(p.hi));
  if (bounds.length>1) {
    ctx.fillStyle = "rgba(251,204,62,.14)"; ctx.beginPath();
    bounds.forEach((p,i) => {if (i===0) ctx.moveTo(x(p.x),y(p.hi)); else ctx.lineTo(x(p.x),y(p.hi));});
    for (const p of bounds.slice().reverse()) ctx.lineTo(x(p.x),y(p.lo));
    ctx.closePath(); ctx.fill();
  }
  function line(points,color,dash) {
    ctx.beginPath(); ctx.strokeStyle = color; ctx.lineWidth = 2.7; ctx.setLineDash(dash);
    let previous = null;
    for (const point of points) {
      if (!finite(point.y) || !Number.isFinite(point.x)) {previous = null; continue;}
      if (!previous || point.x-previous.x>61000) ctx.moveTo(x(point.x),y(point.y));
      else ctx.lineTo(x(point.x),y(point.y));
      previous = point;
    }
    ctx.stroke(); ctx.setLineDash([]);
    for (const point of points) {
      if (!finite(point.y) || !Number.isFinite(point.x)) continue;
      ctx.fillStyle = color; ctx.beginPath(); ctx.arc(x(point.x),y(point.y),1.65,0,2*Math.PI); ctx.fill();
    }
  }
  line(history,"#6399ff",[]); line(projected,"#f5c549",[5,4]);
  ctx.fillStyle = "#b0b0a7";
  ctx.textAlign = "left"; ctx.fillText(time(minTime).slice(0,5)+" UTC",left,bottom+18);
  ctx.textAlign = "right"; ctx.fillText(time(maxTime).slice(0,5)+" UTC",right,bottom+18);
}

function renderReview(s) {
  const visitor = s.access === "public";
  const p = s.prescription;
  const expired = p?.status === "pending" && Date.parse(s.now) >= Date.parse(p.created_at)+60000;
  const status = expired ? "expired" : p?.status || "waiting";
  text("review-status",capital(status));
  byId("decision-state").hidden = !p;
  text("decision-state",capital(status));
  const method = p?.method === "rules" ? "Rule-based recommendation" : pretty(p?.method);
  text("prescription-meta",p ? [method,capital(p.workload_id),time(p.created_at)+" UTC"].filter(Boolean).join(" · ") : "Waiting for a recommendation.");
  text("proposal-title",p?.title || "Waiting for evidence");
  text("proposal-reason",p?.reason || "Recommendations will appear here as the runtime gathers evidence.");
  byId("evidence").replaceChildren(...(p?.evidence || []).map(x => element("li","evidence-item",x)));
  byId("public-review-note").hidden = !visitor;
  byId("decision-controls").hidden = visitor || !p || status !== "pending";
  text("approval-effect",p?.action === "monitor" ? "Approval records your choice to continue monitoring." : "Approval gives this workload priority in the coordinator’s review queue.");
  for (const b of byId("decision-controls").querySelectorAll("button")) {
    b.disabled = visitor || posting || !online;
    b.dataset.proposal = p?.id || "";
  }
  const decisions = visitor ? [] : s.decisions || [];
  byId("history-panel").hidden = !decisions.length;
  byId("decisions").replaceChildren(...decisions.slice(0,12).map(d => element("li","",
    [time(d.decided_at || d.at || d.created_at),capital(d.decision || d.status),d.title || d.workload_id || d.id].filter(Boolean).join(" · "))));
}

function render(s) {
  if (s.run_id !== snapshot?.run_id) {
    selectedAgent = ""; userWorkload = ""; frozenEvents = null;
    byId("pause-feed").setAttribute("aria-pressed","false");
    text("pause-feed","Pause"); byId("decision-feedback").hidden = true;
  }
  snapshot = s;
  if (s.access === "public" && document.documentElement.dataset.access !== "public") {
    document.documentElement.dataset.access = "public";
    document.dispatchEvent(new Event("sentinel-public"));
  }
  text("workspace-name", s.access === "public" ? "Public demo workspace" : "Sentinel workspace");
  if (selectedAgent && !s.agents.some(a => a.id === selectedAgent) &&
      !(frozenEvents || s.events).some(e => e.agent_id === selectedAgent || e.data?.to === selectedAgent)) {
    selectedAgent = "";
  }
  if (agentGraph) agentGraph.update(s, selectedAgent);
  text("run-source",s.source || "Live agent runtime");
  text("clock",time(s.now));
  text("event-count",s.events.length ? time(s.events[0].ts) : "—");
  text("workload-count",String(new Set(s.minutes.map(r => r.workload_id)).size));
  const store = s.storage || {};
  const pending = store.pending > 0 ? numberFormat.format(store.pending) + " awaiting delivery" : "";
  text("storage",[capital(store.status),store.detail,pending].filter(Boolean).join(" · ") || "Waiting for storage status.");
  renderAgents(s); renderEvents(); renderForecast(s); renderReview(s);
  if (currentView === "explorer") chartExplorer?.update(s);
  if (currentView === "overview") renderWorkloads(s);
}

function connection(available) {
  online = available;
  chartExplorer?.setOnline(available);
  byId("connection").className = "connection " + (online ? "live" : "offline");
  byId("connection").lastElementChild.textContent = online ? "Connected" : "Offline";
  byId("network-warning").hidden = online;
  if (!online) {
    agentGraph?.disconnect();
    text("network-warning",snapshot ? "Connection interrupted. Showing the last received update. Reconnecting…" : "The live runtime is unavailable. Reconnecting…");
    byId("decision-controls").querySelectorAll("button").forEach(b => b.disabled = true);
  }
}

let refreshTask;
function refresh() {
  if (refreshTask) return refreshTask;
  refreshTask = (async () => {
    try {
      const response = await fetch("/api/state",{cache:"no-store",signal:AbortSignal.timeout(6000)});
      if (!response.ok) throw new Error("Runtime unavailable");
      const data = await response.json();
      if (!Array.isArray(data.agents) || !Array.isArray(data.events) || !Array.isArray(data.minutes) || !data.forecast) throw new Error("Incomplete runtime response");
      connection(true);
      render(data);
    } catch (error) {
      connection(false);
    } finally { refreshTask = null; }
  })();
  return refreshTask;
}

async function poll() {
  await refresh();
  window.setTimeout(poll,document.hidden ? 4000 : 1000);
}

function selectAgent(id) {
  selectedAgent = id;
  agentGraph?.select(id);
  if (snapshot) renderAgents(snapshot);
  renderEvents();
}

function showAgentView(graphVisible) {
  byId("graph-panel").hidden = !graphVisible;
  byId("agent-map").hidden = graphVisible;
  byId("graph-view").setAttribute("aria-pressed", String(graphVisible));
  byId("list-view").setAttribute("aria-pressed", String(!graphVisible));
  if (snapshot) renderAgents(snapshot);
}

function renderWorkloads(s) {
  const latest = new Map(s.minutes.map(row => [row.workload_id, row]));
  const rows = [...latest.values()].sort((a,b) => a.workload_id.localeCompare(b.workload_id)).map(row => {
    const tr = element("tr"), name = element("td"), link = element("a", "", capital(row.workload_id));
    link.href = "#forecast";
    link.dataset.workload = row.workload_id;
    name.append(link);
    tr.append(name, element("td", "", time(row.bucket).slice(0,5)), ...["tool_calls","review_items","audit_coverage"].map(
      key => element("td", "", measurement(row[key], key))));
    return tr;
  });
  if (!rows.length) {
    const tr = element("tr"), td = element("td","empty","Waiting for the first completed minute.");
    td.colSpan = 5; tr.append(td); rows.push(tr);
  }
  byId("workload-rows").replaceChildren(...rows);
}

function renderSavedSearches() {
  const list = byId("saved-list");
  if (!savedSearches.length) {
    list.replaceChildren(element("p","saved-empty","Save a filter from Event Search to reuse it here."));
    return;
  }
  list.replaceChildren(...savedSearches.map((item, index) => {
    const row = element("div","saved-item");
    const label = [item.query, item.kind !== "all" && capital(item.kind)].filter(Boolean).join(" · ");
    const open = element("button","saved-open",label), remove = element("button","saved-remove","×");
    open.type = remove.type = "button";
    open.title = label;
    open.dataset.saved = String(index);
    remove.dataset.remove = String(index);
    remove.setAttribute("aria-label", "Remove saved search " + label);
    row.append(open,remove);
    return row;
  }));
}

function mobileMenu(open, restoreFocus=false) {
  document.body.classList.toggle("sidebar-open", open);
  byId("sidebar").inert = narrowScreen.matches && !open;
  document.querySelector(".main-shell").inert = narrowScreen.matches && open;
  byId("nav-backdrop").hidden = !open;
  byId("mobile-menu").setAttribute("aria-expanded", String(open));
  if (open) byId("sidebar").querySelector("a[aria-current=page]")?.focus();
  if (restoreFocus) byId("mobile-menu").focus();
}

function sidebarWidth(collapsed) {
  byId("app-shell").dataset.collapsed = String(collapsed);
  const button = byId("sidebar-toggle");
  const label = narrowScreen.matches ? "Close navigation" : collapsed ? "Expand navigation" : "Collapse navigation";
  button.title = label;
  button.setAttribute("aria-label",label);
  button.setAttribute("aria-expanded",String(!collapsed));
}

function showView() {
  const hash = location.hash.slice(1);
  currentView = Object.hasOwn(viewNames, hash) ? hash : "predictions";
  for (const section of document.querySelectorAll("main > .view")) section.hidden = section.id !== currentView;
  for (const link of document.querySelectorAll("#sidebar-nav a.nav-link")) {
    if (link.hash === "#" + currentView) link.setAttribute("aria-current","page");
    else link.removeAttribute("aria-current");
  }
  const slot = byId(currentView === "agents" ? "agent-stream-slot" : "activity-slot");
  if (slot !== byId("activity-panel").parentElement) slot.append(byId("activity-panel"));
  text("current-view", viewNames[currentView]);
  document.title = viewNames[currentView] + " · Sentinel";
  mobileMenu(false);
  if (snapshot) {
    if (currentView === "overview") renderWorkloads(snapshot);
    if (currentView === "explorer") chartExplorer?.update(snapshot);
    if (currentView === "forecast") renderForecast(snapshot);
  }
  window.scrollTo(0,0);
}

byId("workload-rows").addEventListener("click",event => {
  const link = event.target.closest("a[data-workload]");
  if (link) userWorkload = link.dataset.workload;
});
byId("event-query").maxLength = 180;
byId("event-query").addEventListener("input", renderEvents);
byId("save-search").addEventListener("click", () => {
  const entry = {query:byId("event-query").value.trim(), kind:byId("event-filter").value};
  savedSearches = [entry, ...savedSearches.filter(s => s.query !== entry.query || s.kind !== entry.kind)].slice(0,20);
  writeLocal("savedSearches",savedSearches); renderSavedSearches(); renderEvents();
});
byId("saved-list").addEventListener("click",event => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.dataset.remove !== undefined) {
    savedSearches.splice(Number(button.dataset.remove),1);
    writeLocal("savedSearches",savedSearches); renderSavedSearches(); renderEvents();
    return;
  }
  const item = savedSearches[Number(button.dataset.saved)];
  if (!item) return;
  byId("event-query").value = item.query; byId("event-filter").value = item.kind;
  selectAgent(""); location.hash = "activity"; mobileMenu(false);
});
byId("mobile-menu").addEventListener("click", () => mobileMenu(!document.body.classList.contains("sidebar-open")));
byId("nav-backdrop").addEventListener("click", () => mobileMenu(false,true));
document.addEventListener("keydown",event => {
  if (!document.body.classList.contains("sidebar-open")) return;
  if (event.key === "Escape") { mobileMenu(false,true); return; }
  if (event.key !== "Tab") return;
  const links = [...byId("sidebar").querySelectorAll("a[href],button:not(:disabled),summary")].filter(el => el.checkVisibility ? el.checkVisibility() : el.offsetWidth > 0);
  const first = links[0], last = links.at(-1);
  if (event.shiftKey && document.activeElement === first) {event.preventDefault(); last?.focus();}
  else if (!event.shiftKey && document.activeElement === last) {event.preventDefault(); first?.focus();}
});
byId("sidebar-toggle").addEventListener("click", () => {
  if (narrowScreen.matches) { mobileMenu(false,true); return; }
  const collapsed = byId("app-shell").dataset.collapsed !== "true";
  writeLocal("sidebarCollapsed", collapsed); sidebarWidth(collapsed);
});
byId("sidebar-nav").addEventListener("click", event => {
  if (event.target.closest("a.nav-link")) mobileMenu(false);
});
narrowScreen.addEventListener("change", () => {mobileMenu(false); sidebarWidth(readLocal("sidebarCollapsed",false));});
sidebarWidth(readLocal("sidebarCollapsed",false));
renderSavedSearches();
try {
  chartExplorer = new window.ChartExplorer(byId("chart-explorer"));
} catch (error) {
  byId("chart-explorer").replaceChildren(element("p","notice","Chart Explorer could not load. Reload this page to reconnect the chart controls."));
  console.error("Chart Explorer initialization failed.", error);
}
window.addEventListener("hashchange", showView);
showView();

try {
  if (window.AgentGraph) agentGraph = new window.AgentGraph(byId("agent-graph"), {onSelect: selectAgent});
} catch (error) {
  console.warn("The 3D agent view could not initialize.", error);
}
byId("graph-view").disabled = !agentGraph;
if (!agentGraph) byId("graph-view").title = "3D rendering is unavailable in this browser";
showAgentView(Boolean(agentGraph));
byId("graph-view").addEventListener("click", () => showAgentView(true));
byId("list-view").addEventListener("click", () => showAgentView(false));
byId("graph-in").addEventListener("click", () => agentGraph?.zoomBy(1.2));
byId("graph-out").addEventListener("click", () => agentGraph?.zoomBy(1 / 1.2));
byId("graph-reset").addEventListener("click", () => agentGraph?.reset());
byId("agent-map").addEventListener("click",event => {
  const button = event.target.closest("button[data-agent]");
  if (!button || !snapshot) return;
  selectAgent(selectedAgent === button.dataset.agent ? "" : button.dataset.agent);
});
byId("clear-agent").addEventListener("click",() => selectAgent(""));
byId("pause-feed").addEventListener("click",() => {
  frozenEvents = frozenEvents ? null : (snapshot?.events || []).slice();
  byId("pause-feed").setAttribute("aria-pressed",String(Boolean(frozenEvents)));
  text("pause-feed",frozenEvents ? "Resume" : "Pause");
  renderEvents();
});
byId("event-filter").addEventListener("change",renderEvents);
byId("workload-select").addEventListener("change",event => {
  userWorkload = event.target.value;
  if (snapshot) renderForecast(snapshot);
});
byId("target-select").addEventListener("change",() => {if (snapshot) renderForecast(snapshot);});
byId("decision-controls").addEventListener("click",async event => {
  const button = event.target.closest("button[data-decision]");
  if (!button || !online || posting || !button.dataset.proposal || snapshot?.access === "public") return;
  const requested = {id:button.dataset.proposal,decision:button.dataset.decision};
  posting = true; renderReview(snapshot);
  const feedback = byId("decision-feedback");
  feedback.hidden = false; feedback.textContent = "Recording your decision…";
  try {
    const response = await fetch("/api/decisions",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(requested),signal:AbortSignal.timeout(8000)});
    if (!response.ok) throw new Error(response.status === 409 ? "This recommendation changed. Review the current proposal." : "The decision could not be recorded.");
    feedback.textContent = requested.decision === "approve" ? "Approval recorded." : "Rejection recorded.";
  } catch (error) { feedback.textContent = error.message || "The decision could not be recorded."; }
  finally {
    await refreshTask;
    await refresh();
    posting = false;
    if (snapshot) renderReview(snapshot);
  }
});
new ResizeObserver(drawChart).observe(byId("chart"));
document.addEventListener("visibilitychange",() => {if (!document.hidden) refresh();});
poll();
