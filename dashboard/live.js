"use strict";

const byId = id => document.getElementById(id);
const clockFormat = new Intl.DateTimeFormat("en-GB", {timeZone: "UTC", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
const numberFormat = new Intl.NumberFormat("en", {maximumFractionDigits: 2});
const pretty = value => String(value ?? "").replaceAll("_", " ");
const capital = value => { const s = pretty(value); return s.charAt(0).toUpperCase() + s.slice(1); };
const finite = value => typeof value === "number" && Number.isFinite(value);
const time = value => Number.isFinite(new Date(value ?? NaN).getTime()) ? clockFormat.format(new Date(value)) : "—";
const text = (id, value) => { byId(id).textContent = value; };
function element(tag, className = "", content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

let snapshot, selectedAgent = "", frozenEvents = null;
let posting = false, online = false;
let agentGraph = null;
let chartExplorer = null;
let currentView = "";
const viewNames = {predictions:"Predictions", explorer:"Chart Explorer", agents:"Agent Map", review:"Review Queue", surge:"Surge Forecast"};
const narrowScreen = window.matchMedia("(max-width: 760px)");
const readLocal = (key, fallback) => {
  try { return JSON.parse(localStorage.getItem("sentinel." + key)) ?? fallback; }
  catch { return fallback; }
};
const writeLocal = (key, value) => {
  try { localStorage.setItem("sentinel." + key, JSON.stringify(value)); } catch {}
};
const finishedStates = new Set(["stopped", "completed", "done", "failed", "error", "finished", "offline", "idle"]);
const isActive = agent => !finishedStates.has(String(agent.status).toLowerCase());
const activityGroups = {
  coordination: new Set(["agent_started", "agent_stopped", "task_assigned", "agent_message", "user_message", "alert"]),
  results: new Set(["task_completed", "tool_call", "task_failed", "runtime_error"]),
  heartbeat: new Set(["heartbeat"]),
};

function renderAgents(s) {
  const agents = s.agents;
  const live = agents.filter(isActive);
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

function renderReview(s) {
  const visitor = s.access === "public";
  const p = s.prescription;
  const expired = p?.status === "pending" && Date.parse(s.now) >= Date.parse(p.created_at)+60000;
  const status = expired ? "expired" : p?.status || "waiting";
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
    selectedAgent = ""; frozenEvents = null;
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
  text("clock",time(s.now));
  const store = s.storage || {};
  const pending = store.pending > 0 ? numberFormat.format(store.pending) + " awaiting delivery" : "";
  text("storage",[capital(store.status),store.detail,pending].filter(Boolean).join(" · ") || "Waiting for storage status.");
  renderAgents(s); renderEvents(); renderReview(s);
  if (currentView === "explorer") chartExplorer?.update(s);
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
      if (!Array.isArray(data.agents) || !Array.isArray(data.events) || !Array.isArray(data.minutes)) throw new Error("Incomplete runtime response");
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
  text("current-view", viewNames[currentView]);
  document.title = viewNames[currentView] + " · Sentinel";
  mobileMenu(false);
  if (snapshot) {
    if (currentView === "explorer") chartExplorer?.update(snapshot);
  }
  window.scrollTo(0,0);
}

byId("event-query").maxLength = 180;
byId("event-query").addEventListener("input", renderEvents);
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
document.addEventListener("visibilitychange",() => {if (!document.hidden) refresh();});
poll();
