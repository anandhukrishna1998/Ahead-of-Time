/* Individual risk uses the scored security replay. Surge has its own forecast clock. */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const percent = new Intl.NumberFormat("en", {style: "percent", maximumFractionDigits: 2});
  const pct = value => Number.isFinite(value) ? percent.format(value) : "—";
  const displayTime = value => {
    const time = Date.parse(value);
    return Number.isFinite(time) ? new Date(time).toISOString().slice(0, 16).replace("T", " ") : "—";
  };
  const assessment = {elevated: "Elevated", baseline: "Within baseline", insufficient_data: "Insufficient data"};
  const node = (tag, content, className) => {
    const el = document.createElement(tag);
    if (content != null) el.textContent = content;
    if (className) el.className = className;
    return el;
  };
  const unavailable = data => data.status === "warming_up" ? "The risk model is loading." : "Agent risk is unavailable.";

  function summarize(data) {
    if (data.status !== "ready") return {title: unavailable(data), detail: data.detail || "Waiting for scored telemetry."};
    const scored = data.agents.filter(agent => Number.isFinite(agent.probability));
    const elevated = scored.filter(agent => agent.status === "elevated");
    if (!scored.length) return {title: "Insufficient telemetry", detail: "No agent has enough observations for this window."};
    if (!elevated.length) return {title: "No scored agent is elevated", detail: `Highest estimated risk is ${pct(Math.max(...scored.map(agent => agent.probability)))}. The training baseline is ${pct(data.baseline)}.`};
    const peak = Math.max(...elevated.map(agent => agent.probability));
    const leaders = elevated.filter(agent => agent.probability === peak);
    const names = leaders.slice(0, 3).map(agent => agent.agent_id).join(", ");
    const more = leaders.length > 3 ? ` and ${leaders.length - 3} others` : "";
    return {title: `${names}${more}`, score: pct(peak),
      detail: `${leaders.length > 1 ? "Tied for highest risk. " : ""}${leaders[0].evidence || ""} Training baseline ${pct(data.baseline)}.`};
  }

  const pending = new Map();
  function load(asOf = "") {
    if (pending.has(asOf)) return pending.get(asOf);
    const url = asOf ? "/api/agent-risk?as_of=" + encodeURIComponent(asOf) : "/api/agent-risk";
    const request = fetch(url, {cache: "no-store", signal: AbortSignal.timeout(10000)})
      .then(async response => {
        const data = await response.json();
        if (!response.ok && !["warming_up", "unavailable"].includes(data.status)) throw new Error();
        if (data.status === "ready" && !Array.isArray(data.agents)) throw new Error();
        return data;
      }).catch(() => ({status: "unavailable", detail: "The dashboard could not retrieve a score. Retrying automatically."}))
      .finally(() => { pending.delete(asOf); });
    pending.set(asOf, request);
    return request;
  }

  let pinned = "", example = "";
  function render(data) {
    const summary = summarize(data);
    const headline = node("div", null, "risk-answer");
    if (summary.score) headline.append(node("strong", summary.score, "risk-peak"));
    headline.append(node("strong", summary.title, summary.score ? "risk-leader" : "risk-state"));
    $("risk-summary").replaceChildren(headline, node("p", summary.detail, "prediction-note"));
    const ready = data.status === "ready";
    const clockMode = pinned ? "Pinned replay minute · synthetic security replay" : "Synthetic security replay";
    $("risk-clock").textContent = ready ? `${clockMode} · ${displayTime(data.as_of)} → ${displayTime(data.window_end)} UTC` : clockMode;
    if (data.replay?.start && data.replay?.end) {
      const input = $("risk-minute");
      const isoMinute = value => new Date(value).toISOString().slice(0, 16);
      input.min = isoMinute(data.replay.start); input.max = isoMinute(data.replay.end);
      if (!input.value) input.value = isoMinute(data.as_of);
      input.disabled = false; $("risk-pin").disabled = false;
      example = data.replay.example_elevated_cutoff || "";
      $("risk-example").hidden = !example || pinned === example;
    }
    const agents = ready ? data.agents : [];
    $("ranking-table").hidden = !agents.length;
    $("ranking-empty").hidden = !!agents.length;
    $("ranking-empty").textContent = ready ? "No agents were observed in this window." : summary.detail;
    const scored = agents.filter(agent => Number.isFinite(agent.probability)).length;
    $("ranking-scope").textContent = ready ? `${agents.length} observed · ${scored} scored · ${agents.filter(agent => agent.status === "elevated").length} elevated · Sorted by estimated risk` : "Pseudonymous agents in the security telemetry replay";
    $("risk-rows").replaceChildren(...agents.map(agent => {
      const tr = node("tr");
      const id = node("th");
      id.scope = "row";
      id.append(node("strong", agent.agent_id), node("small", agent.workload));
      const score = node("td", pct(agent.probability), "risk-number");
      const badge = node("td");
      badge.append(node("span", assessment[agent.status] || "Unassessed", "risk-status" + (agent.status === "elevated" ? " elevated" : "")));
      tr.append(id, score, badge, node("td", agent.evidence || "—"), node("td", pct(agent.coverage), "risk-number"));
      return tr;
    }));
    if (!ready) {
      $("risk-method").replaceChildren(node("p", "Validation and provenance appear with a scored snapshot."));
      return;
    }

    const facts = node("dl");
    const fact = (label, value) => {
      const group = node("div"); group.append(node("dt", label), node("dd", value)); facts.append(group);
    };
    fact("Target", data.target || "At least one audit-verified policy-denied tool call in the next 10 minutes");
    fact("Source", data.source);
    fact("Estimator", [data.model?.name, data.model?.method].filter(Boolean).join(" · "));
    fact("Interpretation", "A blocked call can result from a mistake or an intentional attempt. Review the evidence before attributing intent.");
    if (data.model?.limitation) fact("Model limits", data.model.limitation);
    fact("Dataset", data.dataset_id);
    fact("Training scenario", data.model?.training_scenario_id);
    fact("Replay / held-out scenario", data.scenario_id);
    const ev = data.evaluation;
    if (ev) {
      fact("Held-out windows", `${ev.positive_windows.toLocaleString("en")} positive / ${ev.scored_windows.toLocaleString("en")} scored`);
      fact("Elevated ahead of first attempt", `${ev.first_elevated_windows} of ${ev.first_positive_windows} positive windows`);
      fact("Elevated ahead of repeat attempt", `${ev.repeat_elevated_windows} of ${ev.repeat_positive_windows} positive windows`);
      fact("Flagged windows", `${ev.true_positives} followed by a denial · ${ev.false_positives} false positives`);
      if (Number.isFinite(ev.brier) && Number.isFinite(ev.baseline_brier)) fact("Brier score · lower is better", `${ev.brier.toFixed(5)} model · ${ev.baseline_brier.toFixed(5)} constant baseline`);
    }
    $("risk-method").replaceChildren(facts);
  }

  const question = $("risk-question").textContent;
  window.SentinelAgentRisk = {question, async answer(agentId) {
    const asOf = $("predictions").hidden ? "" : pinned;
    const data = await load(asOf);
    const clock = data.status === "ready" ? ` ${asOf ? "Pinned replay minute" : "Replay cutoff"} ${displayTime(data.as_of)} UTC.` : "";
    if (agentId && data.status === "ready") {
      const agent = data.agents.find(row => row.agent_id === agentId);
      if (!agent) return `No agent with ID ${agentId} appears in this security replay.` + clock;
      return [agent.agent_id, assessment[agent.status], Number.isFinite(agent.probability) ? pct(agent.probability) + " estimated ten-minute risk" : "", agent.evidence].filter(Boolean).join(" · ") + clock;
    }
    const summary = summarize(data);
    return [summary.title, summary.score, summary.detail].filter(Boolean).join(" · ") + clock;
  }};

  let timer = 0, polling = false;
  async function poll() {
    clearTimeout(timer);
    if (document.hidden || $("predictions").hidden || polling) return;
    polling = true;
    const requested = pinned;
    let ready = false;
    try {
      const data = await load(requested);
      if (requested === pinned) { render(data); ready = data.status === "ready"; }
    }
    finally {
      polling = false;
      if (!document.hidden && !$("predictions").hidden && (!pinned || !ready)) timer = setTimeout(poll, requested === pinned ? 2000 : 0);
    }
  }
  function inspect(cutoff) {
    pinned = cutoff;
    $("risk-follow").hidden = !pinned;
    $("risk-clock").textContent = pinned ? `Loading replay minute · ${displayTime(cutoff)} UTC` : "Following current replay…";
    poll();
  }
  $("risk-window").addEventListener("submit", event => {
    event.preventDefault();
    inspect(new Date($("risk-minute").value + "Z").toISOString());
  });
  $("risk-follow").addEventListener("click", () => { $("risk-minute").value = ""; inspect(""); });
  $("risk-example").addEventListener("click", () => {
    if (!example) return;
    $("risk-minute").value = new Date(example).toISOString().slice(0, 16);
    inspect(example);
  });
  window.addEventListener("hashchange", poll);
  document.addEventListener("visibilitychange", poll);
  poll();
})();
