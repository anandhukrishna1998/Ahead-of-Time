/* Interactive explorer for the current Sentinel run. All chart values come from the live snapshot. */
(() => {
  "use strict";

  const MINUTE = 60000;
  const SIGNALS = {
    review_items: {label: "Source records needing review", unit: "records"},
    tool_calls: {label: "Live tool calls", unit: "calls"},
    flagged_sessions: {label: "Workers with blocked operations", unit: "workers"},
    policy_alert_rate: {label: "Denied calls per 100", unit: "per 100 calls"},
    audit_coverage: {label: "Audit coverage", unit: "%", scale: 100},
  };
  const PALETTES = [
    {observed: "#6094ff", forecast: "#f5c646"},
    {observed: "#ae98f9", forecast: "#55c5bb"},
  ];
  const VIEWS = [
    ["line", "Line/Bar", "M2 14h16 M3 11l4-5 4 2 5-6"],
    ["table", "Table", "M2 3h16v13H2z M2 7h16 M8 3v13"],
    ["number", "Number", "M2 6l2-2v8 M8 6c1-3 5-2 4 1l-4 4h5 M15 5h3l-2 3q4 1 1 4h-2"],
    ["pie", "Pie", "M9 2a7 7 0 1 0 8 8H9z M12 2v5h5a6 6 0 0 0-5-5"],
    ["search", "Search", "M2 4h1 M6 4h12 M2 9h1 M6 9h12 M2 14h1 M6 14h12"],
    ["heatmap", "Heatmap", "M6 2v15 M13 2v15 M2 6h15 M2 13h15"],
    ["markdown", "Markdown", "M1 3h18v13H1z M4 12V7l2 3 2-3v5 M13 6v6l-2-2m2 2 2-2"],
  ];
  const colors = {grid: "#363633", axis: "#aaa99f", muted: "#777970", marker: "#858578"};
  const format = new Intl.NumberFormat("en", {maximumFractionDigits: 2});
  const utc = new Intl.DateTimeFormat("en-GB", {timeZone: "UTC", hour: "2-digit", minute: "2-digit", hour12: false});
  const clock = t => Number.isFinite(t) ? utc.format(t) : "—";
  const number = v => typeof v === "number" && Number.isFinite(v);
  const display = (v, unit = "") => number(v) ? format.format(v) + (unit === "%" ? "%" : "") : "—";
  const workloadName = id => id ? id[0].toUpperCase() + id.slice(1) : "Waiting for workloads";
  const node = (tag, cls, value) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (value !== undefined) el.textContent = value;
    return el;
  };
  function svg(tag, attrs, value) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k,v] of Object.entries(attrs)) el.setAttribute(k, v);
    if (value !== undefined) el.textContent = value;
    return el;
  }
  function table(headers, rows, empty) {
    const wrap = node("div", "ex-table-wrap");
    const t = node("table", "ex-table"), head = t.createTHead().insertRow();
    for (const h of headers) head.append(node("th", "", h));
    const body = t.createTBody();
    for (const values of rows) {
      const tr = body.insertRow();
      for (const value of values) tr.append(node("td", "", value));
    }
    if (!rows.length) {
      const td = body.insertRow().insertCell();
      td.colSpan = headers.length;
      td.textContent = empty;
    }
    wrap.append(t);
    return wrap;
  }
  function consecutive(points, valid) {
    const segments = [];
    let segment = [], previous;
    for (const p of points) {
      if (!valid(p) || (previous !== undefined && p.t - previous > MINUTE)) {
        if (segment.length) segments.push(segment);
        segment = [];
      }
      if (valid(p)) segment.push(p);
      previous = p.t;
    }
    if (segment.length) segments.push(segment);
    return segments;
  }
  const icon = path => '<svg viewBox="0 0 20 18" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="' + path + '"/></svg>';

  class ChartExplorer {
    constructor(root) {
      this.root = root;
      this.view = "line";
      this.style = "line";
      this.mode = "builder";
      this.online = false;
      this.automaticWorkload = true;
      this.applied = {name: "Review demand", signal: "review_items", workload: "", compare: "", range: 30};
      root.innerHTML = `
        <div class="ex-tabs" role="group" aria-label="Visualization">${VIEWS.map(([key,label,path]) =>
          '<button type="button" class="ex-tab" data-view="' + key + '" aria-pressed="' + (key === "line") + '">' + icon(path) + label + '</button>').join("")}</div>
        <div class="ex-name-row"><label class="ex-name"><span class="ex-heading">Chart Name</span><input id="ex-name" maxlength="96" value="Review demand" autocomplete="off"></label>
          <div class="ex-mode" role="group" aria-label="Query view"><button type="button" id="ex-builder-mode" aria-pressed="true">Builder</button><button type="button" id="ex-sql-mode" aria-pressed="false">SQL</button></div></div>
        <div class="ex-builder" id="ex-builder">
          <div class="ex-source-row"><span class="ex-heading">Data Source</span><code class="ex-source">${icon("M7 11l5-5 M4 9a3 3 0 1 0 2 5l2-2 M11 5l2-2a3 3 0 0 1 4 4l-2 2")}<span id="ex-source-name">Live minute journal</span></code></div>
          <div class="ex-query-row"><label class="ex-field"><span>Signal</span><select id="ex-signal"></select></label>
            <label class="ex-field"><span>Where</span><span class="ex-predicate"><code>workload_id</code><span>=</span><select id="ex-workload" aria-label="Workload"></select></span></label></div>
          <div class="ex-compare-row" id="ex-compare-row" hidden><label class="ex-field"><span>Compare</span><span class="ex-predicate"><code>workload_id</code><span>=</span><select id="ex-compare" aria-label="Comparison workload"></select></span></label><button type="button" class="ex-remove" id="ex-remove">Remove Series</button></div>
          <div class="ex-builder-actions"><button type="button" class="ex-add" id="ex-add">＋ Add Series</button></div>
        </div>
        <div class="ex-sql" id="ex-sql" hidden><div class="ex-sql-head"><span>Read-only SQL for the applied observations</span><button type="button" id="ex-copy-sql">Copy SQL</button></div><pre id="ex-query" tabindex="0"></pre></div>
        <div class="ex-actions"><span class="ex-status" id="ex-status" role="status">Connecting to live data</span>
          <label class="ex-range" for="ex-range">History <select id="ex-range"><option value="5">Last 5 minutes</option><option value="15">Last 15 minutes</option><option value="30" selected>Last 30 minutes</option><option value="60">Last 60 minutes</option></select></label>
          <button type="button" class="ex-run" id="ex-run">${icon("M5 2l12 7-12 7z")}Run</button></div>
        <div class="ex-result-head"><h2 id="ex-output-name">Review demand</h2><div class="ex-line-mode" id="ex-line-mode" role="group" aria-label="Time series display"><button type="button" data-line-style="line" aria-pressed="true">${icon(VIEWS[0][2])}Line</button><button type="button" data-line-style="bar" aria-pressed="false">${icon("M3 16v-6h3v6z M8 16V4h3v12z M13 16V7h3v9z")}Bar</button></div></div>
        <label class="ex-search" id="ex-search-row" hidden>Search events <input id="ex-filter" type="search" placeholder="Agent, event type or message" autocomplete="off"></label>
        <div class="ex-plot" id="ex-plot"></div><div class="ex-legend" id="ex-legend" aria-label="Chart legend"></div><p class="ex-foot" id="ex-foot"></p>
        <details class="ex-matches" id="ex-matches"><summary>Sample Matched Events <span id="ex-match-count"></span></summary><div id="ex-match-rows"></div></details>`;
      this.get = id => root.querySelector("#ex-" + id);
      for (const [key, s] of Object.entries(SIGNALS)) this.get("signal").add(new Option(s.label,key));
      this.get("workload").add(new Option("Waiting for agents", ""));
      this.get("add").disabled = true;
      this.get("run").disabled = true;
      root.addEventListener("click", e => this.click(e));
      for (const id of ["signal","workload","compare","range"]) this.get(id).addEventListener("change", () => {
        if (id === "workload") { this.automaticWorkload = false; this.refreshOptions(); }
        this.status();
      });
      this.get("name").addEventListener("input", () => this.status());
      this.get("filter").addEventListener("input", () => this.render(true));
      this.get("matches").addEventListener("toggle", () => this.refreshEvents());
      this.get("name").addEventListener("keydown", e => { if (e.key === "Enter") this.apply(); });
      this.resize = new ResizeObserver(entries => {
        const width = Math.round(entries[0].contentRect.width);
        if (width > 0 && width !== this.width) { this.width = width; this.render(true); }
      });
      this.resize.observe(root);
      this.empty("Waiting for live telemetry.");
    }

    click(event) {
      const button = event.target.closest("button");
      if (!button || !this.root.contains(button)) return;
      if (button.dataset.view) {
        this.view = button.dataset.view;
        this.root.querySelectorAll("[data-view]").forEach(b => b.setAttribute("aria-pressed", String(b === button)));
        this.get("line-mode").hidden = this.view !== "line";
        this.get("search-row").hidden = this.view !== "search";
        this.get("matches").hidden = this.view === "search";
        this.render(true);
      } else if (button.dataset.lineStyle) {
        this.style = button.dataset.lineStyle;
        this.root.querySelectorAll("[data-line-style]").forEach(b => b.setAttribute("aria-pressed", String(b === button)));
        this.render(true);
      } else if (button.id === "ex-add" || button.id === "ex-remove") {
        this.get("compare-row").hidden = button.id === "ex-remove";
        this.refreshOptions();
        this.status();
      } else if (button.id === "ex-builder-mode" || button.id === "ex-sql-mode") {
        this.mode = button.id === "ex-sql-mode" ? "sql" : "builder";
        this.get("sql").hidden = this.mode !== "sql";
        this.get("builder").hidden = this.mode !== "builder";
        this.get("sql-mode").setAttribute("aria-pressed", String(this.mode === "sql"));
        this.get("builder-mode").setAttribute("aria-pressed", String(this.mode === "builder"));
        this.refreshSQL();
      } else if (button.id === "ex-copy-sql" && this.s) {
        navigator.clipboard?.writeText(this.get("query").textContent).then(() => {
          button.textContent = "Copied";
          setTimeout(() => { button.textContent = "Copy SQL"; }, 1600);
        }).catch(() => this.selectQuery());
        if (!navigator.clipboard) this.selectQuery();
      } else if (button.id === "ex-run") {
        this.apply();
      }
    }

    selectQuery() {
      const range = document.createRange();
      range.selectNodeContents(this.get("query"));
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
    }
    draft() {
      return {name: this.get("name").value.trim() || SIGNALS[this.get("signal").value].label,
        signal: this.get("signal").value, workload: this.get("workload").value,
        compare: this.get("compare-row").hidden ? "" : this.get("compare").value,
        range: Number(this.get("range").value)};
    }
    apply() {
      if (!this.s || !this.get("workload").value) return;
      this.applied = this.draft();
      this.get("name").value = this.applied.name;
      this.get("output-name").textContent = this.applied.name;
      this.status(); this.render(true); this.refreshSQL(); this.refreshEvents(true);
    }
    status() {
      const dirty = JSON.stringify(this.draft()) !== JSON.stringify(this.applied);
      const info = !this.s ? "Connecting to live data" : !this.online ? "Offline · last received snapshot" :
        dirty ? "Unapplied changes" : "Live · 1 minute buckets";
      if (this.get("status").textContent !== info) this.get("status").textContent = info;
    }
    setOnline(value) { this.online = Boolean(value); this.status(); }
    refreshOptions() {
      const names = this.names || [];
      const fill = (el, list, selected) => {
        const next = list.length ? list : [""];
        if (next.length !== el.options.length || next.some((w,i) => w !== el.options[i].value)) {
          el.replaceChildren(...next.map(w => new Option(workloadName(w),w)));
        }
        el.value = next.includes(selected) ? selected : next[0];
      };
      const primary = this.get("workload"), secondary = this.get("compare");
      fill(primary, names, primary.value || this.applied.workload);
      fill(secondary, names.filter(w => w !== primary.value), secondary.value || this.applied.compare);
      if (names.length < 2) this.get("compare-row").hidden = true;
      this.get("add").hidden = !this.get("compare-row").hidden;
      this.get("add").disabled = names.length < 2;
      this.get("run").disabled = !names.length;
    }
    update(s) {
      if (!s || !Array.isArray(s.minutes) || !Array.isArray(s.events)) return;
      const newRun = s.run_id !== this.s?.run_id;
      this.s = s;
      this.get("source-name").textContent = s.storage?.status === "local" ? "Local minute journal" : "sentinel.live_records";
      const names = new Set(s.minutes.map(m => m.workload_id));
      for (const a of s.agents || []) if (a.parent_id && a.workload) names.add(a.workload);
      for (const f of s.forecast?.series || []) names.add(f.workload_id);
      if (!newRun) for (const w of this.names || []) names.add(w);
      this.names = [...names].filter(Boolean).sort();
      this.refreshOptions();
      if (!this.applied.workload || (newRun && !names.has(this.applied.workload))) {
        this.applied.workload = this.get("workload").value;
        this.applied.compare = "";
        this.automaticWorkload = true;
      }
      if (this.automaticWorkload && s.forecast?.status === "ready") {
        const available = s.forecast.series.filter(f => f.target === this.applied.signal && f.points?.length)
          .map(f => f.workload_id);
        const relevant = s.prescription?.workload_id;
        const chosen = available.includes(relevant) ? relevant : available.includes(this.applied.workload) ? this.applied.workload : available[0];
        if (chosen) {
          this.applied.workload = this.get("workload").value = chosen;
          this.automaticWorkload = false;
          this.refreshOptions();
        }
      }
      this.status();
      this.render(newRun);
      this.refreshSQL();
      this.refreshEvents();
    }
    selected() { return [this.applied.workload, this.applied.compare].filter(Boolean); }
    bounds() {
      const end = Math.floor(Date.parse(this.s.now) / MINUTE) * MINUTE;
      return {start: end - this.applied.range * MINUTE, end};
    }
    groups() {
      const {signal} = this.applied, unit = SIGNALS[signal], {start,end} = this.bounds();
      const scale = v => number(v) ? v * (unit.scale || 1) : null;
      return this.selected().map((id,i) => {
        const observed = this.s.minutes.filter(row => row.workload_id === id).map(row =>
          ({t: Date.parse(row.bucket) + MINUTE, v: scale(row[signal])}))
          .filter(p => p.t > start && p.t <= end).sort((a,b) => a.t-b.t);
        const series = this.s.forecast?.series?.find(f => f.workload_id === id && f.target === signal);
        const forecast = (series?.points || []).map(p => ({
          t: Date.parse(p.at), v: scale(p.estimate), lo: scale(p.low), hi: scale(p.high),
        })).filter(p => number(p.t)).sort((a,b) => a.t-b.t);
        return {id, label:workloadName(id), observed, forecast, colors: PALETTES[i], series};
      });
    }
    events() {
      const ids = this.selected(), start = Date.parse(this.s.now) - this.applied.range * MINUTE;
      return this.s.events.filter(e => (ids.includes(e.workload) || ids.includes(e.data?.assigned_workload)) && Date.parse(e.ts) >= start);
    }
    refreshSQL() {
      if (this.mode !== "sql" || !this.s) return;
      const quote = value => "'" + String(value).replaceAll("\\","\\\\").replaceAll("'","\\'") + "'";
      const {signal} = this.applied, {start,end} = this.bounds();
      const scale = SIGNALS[signal].scale ? " * 100" : "";
      const query = [
        "WITH", "    parseDateTime64BestEffortOrNull(JSONExtractString(payload, 'bucket'), 3, 'UTC') AS bucket,",
        "    JSONExtractString(payload, 'workload_id') AS workload",
        "SELECT bucket + INTERVAL 1 MINUTE AS minute_end, workload,",
        "       JSONExtract(payload, " + quote(signal) + ", 'Nullable(Float64)')" + scale + " AS observed",
        "FROM sentinel.live_records FINAL", "WHERE kind = 'minute' AND run_id = " + quote(this.s.run_id),
        "  AND workload IN (" + (this.selected().map(quote).join(", ") || "''") + ")",
        "  AND bucket >= parseDateTime64BestEffort(" + quote(new Date(start).toISOString()) + ")",
        "  AND bucket < parseDateTime64BestEffort(" + quote(new Date(end).toISOString()) + ")",
        "ORDER BY minute_end, workload;",
      ].join("\n");
      if (this.get("query").textContent !== query) this.get("query").textContent = query;
    }
    empty(message) {
      this.get("plot").replaceChildren(node("p","ex-empty",message));
    }
    refreshEvents(force = false) {
      if (!this.s) return;
      const events = this.events();
      this.get("match-count").textContent = "· " + events.length;
      if (!this.get("matches").open) { this.eventKey = null; return; }
      const key = this.selected().join("|") + events[0]?.id + events.length;
      if (!force && key === this.eventKey) return;
      this.eventKey = key;
      this.get("match-rows").replaceChildren(this.eventTable(events));
    }
    eventTable(events) {
      return table(["Event time · UTC","Workload","Agent","Event","Message"], events.map(e => [
        new Date(e.ts).toISOString().slice(11,19), e.data?.assigned_workload || e.workload, e.agent_id,
        e.type.replaceAll("_"," "), e.message,
      ]),"No matching events in the received event sample.");
    }
    render(force = false) {
      if (!this.s) return;
      const f = this.s.forecast || {};
      const key = [this.s.run_id, this.view, this.style, this.s.minutes.at(-1)?.bucket, this.s.minutes.length,
        f.origin, f.status, this.bounds().end, JSON.stringify(this.applied),
        this.view === "search" || !this.s.minutes.length ? this.s.events[0]?.id : ""].join("|");
      if (!force && key === this.drawKey) return;
      this.drawKey = key;
      const groups = this.groups(), signal = SIGNALS[this.applied.signal];
      this.get("legend").replaceChildren();
      this.get("plot").dataset.view = this.view;
      const measured = groups.reduce((count,g) => count + g.observed.filter(p => number(p.v)).length, 0);
      const forecastText = this.s.forecast ? " · " + (
        f.status === "ready" ? (f.model || "Forecast") + (groups.some(g => g.forecast.length) ? "" : " · No forecast for this selection") :
        f.status === "unavailable" ? (f.model || "Forecast") + " unavailable" : "Waiting for a completed forecast"
      ) + (f.origin ? " · Forecast cutoff " + clock(Date.parse(f.origin)) + " UTC" : "") : "";
      this.get("foot").textContent = measured + " measured workload-minutes in the received history" + forecastText;
      if (this.view === "search") {
        const q = this.get("filter").value.trim().toLowerCase();
        this.get("plot").replaceChildren(this.eventTable(this.events().filter(e =>
          [e.type.replaceAll("_"," "),e.type,e.agent_id,e.message,e.workload,e.data?.assigned_workload,e.data?.to].join(" ").toLowerCase().includes(q))));
        this.get("foot").textContent = "Search covers the latest " + this.s.events.length + " received run events, filtered by workload and history.";
      } else if (this.view === "table") {
        this.tabulate(groups,signal);
      } else if (this.view === "number") {
        this.numbers(groups,signal);
      } else if (this.view === "pie") {
        this.pie(groups,signal);
      } else if (this.view === "heatmap") {
        this.heatmap(groups,signal);
      } else if (this.view === "markdown") {
        this.report(groups,signal);
      } else {
        this.line(groups,signal);
      }
    }

    legend(items) {
      const list = this.get("legend");
      list.replaceChildren(...items.map(([name,color,kind]) => {
        const span = node("span","ex-legend-item"), swatch = node("i","ex-swatch");
        swatch.setAttribute("aria-hidden","true");
        swatch.style.cssText = "display:inline-block;width:17px;margin-right:6px;vertical-align:middle;" +
          (kind === "band" ? "height:7px;background:"+color+"55" : "border-top:2px "+(kind === "dashed" ? "dashed" : "solid")+" "+color);
        span.append(swatch,document.createTextNode(name));
        return span;
      }));
    }
    figure(height, label) {
      const width = Math.max(265,Math.round(this.get("plot").clientWidth || this.width || 800));
      const figure = svg("svg",{viewBox:"0 0 " + width + " " + height, width:"100%", height,
        role:"img", "aria-label":label, class:"ex-figure", style:"display:block"});
      this.get("plot").replaceChildren(figure);
      return {figure,width};
    }
    tabulate(groups,signal) {
      const rows = [];
      for (const g of groups) {
        for (const p of g.observed) rows.push([p.t,g.label,"Observed",p.v,null,null]);
        for (const p of g.forecast) rows.push([p.t,g.label,"Forecast",p.v,p.lo,p.hi]);
      }
      rows.sort((a,b) => a[0]-b[0] || a[1].localeCompare(b[1]));
      this.get("plot").replaceChildren(table(["Minute end · UTC","Workload","Series",signal.label,"q10","q90"], rows.map(r =>
        [clock(r[0]),r[1],r[2],...r.slice(3).map(v => display(v,signal.unit))]), "Waiting for the first completed minute."));
    }
    numbers(groups, signal) {
      const cards = node("div","ex-numbers");
      for (const g of groups) {
        const card = node("section","ex-number-card"), p = g.observed.at(-1), next = g.forecast[0];
        card.append(node("h3","",g.label),node("strong","ex-big-value",display(p?.v,signal.unit)),
          node("p","",signal.label + (p ? " · " + clock(p.t) + " UTC" : " · Waiting for a completed minute")),
          node("p","ex-next","Next forecast " + display(next?.v,signal.unit) + (next ? " · "+clock(next.t)+" UTC" : "")));
        cards.append(card);
      }
      if (cards.children.length) this.get("plot").replaceChildren(cards);
      else this.empty("Waiting for a workload.");
    }
    report(groups,signal) {
      const lines = ["# " + this.applied.name, "", "**Signal** " + signal.label, "**Run** " + this.s.run_id,
        "**Forecast source** " + (this.s.forecast?.model || "Waiting for forecast"), ""];
      for (const g of groups) {
        const o=g.observed.at(-1), f=g.forecast[0];
        lines.push("## "+g.label,
          "- Latest observation " + display(o?.v,signal.unit) + (o ? " at "+clock(o.t)+" UTC" : ""),
          "- First forecast " + display(f?.v,signal.unit) + (f ? " for "+clock(f.t)+" UTC" : ""),
          "- Measured minutes " + g.observed.filter(p => number(p.v)).length);
        if (number(f?.lo) && number(f?.hi)) lines.push("- q10–q90 " + display(f.lo,signal.unit) + " to " + display(f.hi,signal.unit));
        lines.push("");
      }
      this.get("plot").replaceChildren(node("pre","ex-report",lines.join("\n")));
    }

    line(groups, signal) {
      const usable = g => [...g.observed,...g.forecast].some(p => number(p.v));
      let warmup = false;
      if (!groups.some(usable)) {
        if (this.s.minutes.length || !this.events().length) {
          this.empty(this.s.minutes.length ? "No measured values for this selection yet." : "Waiting for live activity.");
          return;
        }
        warmup = true;
        const events = this.events();
        groups = groups.map(g => {
          const counts = new Map();
          for (const e of events) {
            if ((e.data?.assigned_workload || e.workload) !== g.id) continue;
            const second = Math.floor(Date.parse(e.ts) / 1000) * 1000;
            if (Number.isFinite(second)) counts.set(second,(counts.get(second) || 0)+1);
          }
          const observed = [...counts].sort((a,b) => a[0]-b[0]).map(([t,v]) => ({t,v}));
          return {...g,observed,forecast:[]};
        });
        if (!groups.some(usable)) { this.empty("Waiting for a completed minute."); return; }
        signal = {unit:"events/s", label:"Received event sample"};
        this.get("foot").textContent = "Minute history is warming up. This preview shows timestamped event counts from the received sample.";
      }

      const points = groups.flatMap(g => [...g.observed, ...g.forecast]);
      const values = points.flatMap(p => [p.v,p.lo,p.hi]).filter(number);
      const times = [...new Set(points.map(p => p.t))].sort((a,b) => a-b);
      const tickTime = t => warmup ? new Date(t).toISOString().slice(11,19) : clock(t);
      const height = 265;
      const {figure,width} = this.figure(height,signal.label + " across " + groups.map(g => g.label).join(" and ") + " in UTC");
      const left = width < 450 ? 42 : 53, right = width-18, top=24, bottom=height-31;
      let minT = times[0], maxT = times.at(-1);
      if (minT === maxT) { const delta = warmup ? 1000 : MINUTE; minT -= delta; maxT += delta; }
      const low = Math.min(0,...values), high = Math.max(0,...values);
      const rawStep = (high-low || 1)/4, magnitude = 10 ** Math.floor(Math.log10(rawStep));
      const step = ([1,2,2.5,5,10].find(n => n*magnitude >= rawStep) || 10) * magnitude;
      const yMin = Math.floor(low/step)*step, yMax=Math.max(yMin+step,Math.ceil(high/step)*step);
      const x = t => left+(t-minT)*(right-left)/(maxT-minT);
      const y = v => bottom-(v-yMin)*(bottom-top)/(yMax-yMin);
      const axis = (attrs,text) => svg("text", {fill:colors.axis,"font-family":"ui-monospace, monospace","font-size":10,...attrs},text);
      figure.append(axis({x:left,y:12},signal.unit));
      for (let i=0; i<=Math.round((yMax-yMin)/step); i++) {
        const v = yMin+i*step, py = y(v);
        figure.append(svg("line",{x1:left,x2:right,y1:py,y2:py,stroke:colors.grid,"stroke-width":1}),
          axis({x:left-7,y:py+3,"text-anchor":"end"},display(v, signal.unit)));
      }
      const ticks = Math.min(times.length, width<480 ? 3 : 6);
      const tickIndices = new Set(Array.from({length:ticks},(_,i) => Math.round(i*(times.length-1)/Math.max(1,ticks-1))));
      for (const index of tickIndices) {
        const t = times[index], px = x(t);
        const alignment = index===0 ? "start" : index===times.length-1 ? "end" : "middle";
        figure.append(svg("line",{x1:px,x2:px,y1:bottom,y2:bottom+4,stroke:colors.axis}),
          axis({x:px,y:bottom+19,"text-anchor":alignment},tickTime(t)));
      }
      if (groups.some(g => g.forecast.length)) {
        const cutoff = Date.parse(this.s.forecast.origin);
        if (cutoff >= minT && cutoff <= maxT) {
          figure.append(svg("line",{x1:x(cutoff),x2:x(cutoff),y1:top,y2:bottom,stroke:colors.marker,"stroke-dasharray":"3 5"}));
        }
      }
      const legends = [], lookup = new Map();
      const stepWidth = Math.min(18, (right-left)*(warmup ? 1000 : MINUTE)/(maxT-minT) * .76);
      for (const [gi,g] of groups.entries()) {
        const band = consecutive(g.forecast,p => number(p.lo) && number(p.hi));
        for (const segment of band) {
          const pts = [...segment.map(p => [x(p.t),y(p.hi)]),...segment.slice().reverse().map(p => [x(p.t),y(p.lo)])];
          figure.append(svg("polygon",{points:pts.map(p => p.join(",")).join(" "),fill:g.colors.forecast,"fill-opacity":.13}));
        }
        for (const key of ["observed","forecast"]) {
          const vals = g[key], color=g.colors[key];
          if (!vals.some(p => number(p.v))) continue;
          const label = g.label+" · "+(warmup ? "events/s" : key === "observed" ? "observed" : "forecast");
          legends.push([label,color,key==="forecast" && this.style==="line"?"dashed":"solid"]);
          for (const p of vals) {
            if (!lookup.has(p.t)) lookup.set(p.t,[]);
            const description = label + "  " + display(p.v,signal.unit) + (number(p.lo) && number(p.hi)
              ? "  [" + display(p.lo,signal.unit) + " – " + display(p.hi,signal.unit) + "]" : "");
            lookup.get(p.t).push(description);
          }
          if (this.style === "bar") {
            const w = stepWidth / groups.length;
            for (const p of vals.filter(p => number(p.v))) {
              figure.append(svg("rect",{x:x(p.t)-stepWidth/2+gi*w,y:Math.min(y(0),y(p.v)),width:Math.max(.7,w-1),
                height:Math.max(1,Math.abs(y(0)-y(p.v))),fill:color,"fill-opacity":key === "forecast" ? .72 : .90}));
            }
          } else {
            for (const part of consecutive(vals,p => number(p.v))) {
              if (part.length === 1) {
                figure.append(svg("circle",{cx:x(part[0].t),cy:y(part[0].v),r:3,fill:color}));
              } else {
                const path = part.map((p,i) => (i?"L":"M")+x(p.t).toFixed(2)+" "+y(p.v).toFixed(2)).join(" ");
                figure.append(svg("path",{d:path,stroke:color,fill:"none","stroke-width":2,"stroke-linejoin":"round",
                  "stroke-linecap":"round","stroke-dasharray":key==="forecast"?"5 3":"none"}));
              }
            }
          }
        }
        if (band.length) legends.push([g.label+" · q10–q90",g.colors.forecast,"band"]);
      }
      this.legend(legends);
      this.tracker(figure,times,x,tickTime,lookup,{left,right,top,bottom,width});
    }

    tracker(figure,times,x,tickTime,lookup,box) {
      const overlay = svg("g",{visibility:"hidden","pointer-events":"none"});
      figure.append(overlay);
      const show = t => {
        const px=x(t), lines=[tickTime(t)+" UTC",...(lookup.get(t) || ["No measurement"])];
        const w=Math.min(box.width-8, Math.max(...lines.map(s => s.length))*6.4+22);
        const h=lines.length*17+10, lx=Math.max(4,Math.min(box.width-w-4, px+w+14>box.right ? px-w-8 : px+8));
        overlay.replaceChildren(svg("line",{x1:px,x2:px,y1:box.top,y2:box.bottom,stroke:"#bbbbb2","stroke-dasharray":"2 3"}),
          svg("rect",{x:lx,y:box.top+2,width:w,height:h,fill:"#282824",stroke:"#52524b",rx:3}));
        lines.forEach((s,i) => overlay.append(svg("text",{x:lx+8,y:box.top+18+i*17,
          fill:i?"#dddcd4":"#faf9ef","font-family":"ui-monospace, monospace","font-size":10},s)));
        overlay.setAttribute("visibility","visible");
      };
      figure.addEventListener("pointermove",e => {
        const rect=figure.getBoundingClientRect(), px=(e.clientX-rect.left)*box.width/rect.width;
        const nearest=times.reduce((prev,t) => Math.abs(x(t)-px)<Math.abs(x(prev)-px) ? t : prev);
        show(nearest);
      });
      figure.addEventListener("pointerleave",() => overlay.setAttribute("visibility","hidden"));
    }

    pie(groups,signal) {
      const rows = groups.flatMap(g => g.observed);
      if (!rows.length) { this.empty("Waiting for observed minute summaries."); return; }
      const coverage = this.applied.signal === "audit_coverage";
      const categories = coverage ? ["Full coverage","Partial coverage","Unknown"] : ["Above zero","Zero","Unknown"];
      const counts=[0,0,0], palette=["#6094ff","#f5c646","#82827a"];
      for (const p of rows) {
        const index=!number(p.v) ? 2 : (coverage ? p.v>=100 : p.v>0) ? 0 : 1;
        counts[index]++;
      }
      const {figure,width}=this.figure(245, "Distribution of " + signal.label + " across "+rows.length+" observed workload-minute buckets");
      const cx=width/2, cy=120, r=80, circumference=2*Math.PI*r;
      let offset=0;
      counts.forEach((count,i) => {
        if (!count) return;
        const length=count/rows.length*circumference;
        const ring=svg("circle",{cx,cy,r,fill:"none",stroke:palette[i],"stroke-width":27,
          "stroke-dasharray":length+" "+Math.max(0,circumference-length),"stroke-dashoffset":-offset,
          transform:"rotate(-90 "+cx+" "+cy+")"});
        ring.append(svg("title",{},categories[i]+" · "+count+" measured buckets"));
        figure.append(ring); offset+=length;
      });
      figure.append(svg("text",{x:cx,y:cy+4,"text-anchor":"middle",fill:"#f1f0e9","font-size":35},rows.length),
        svg("text",{x:cx,y:cy+26,"text-anchor":"middle",fill:colors.axis,"font-size":11},"workload-minutes"));
      this.legend(categories.map((c,i) => [c+" · "+counts[i],palette[i],"solid"]));
    }

    heatmap(groups,signal) {
      const lines = groups.flatMap(g => [
        {name:g.label+" · observed",points:g.observed,color:g.colors.observed},
        {name:g.label+" · forecast",points:g.forecast,color:g.colors.forecast},
      ]).filter(row => row.points.length);
      if (!lines.length) { this.empty("Waiting for completed minutes."); return; }
      const times=lines.flatMap(r => r.points.map(p => p.t)), minT=Math.min(...times), maxT=Math.max(...times);
      const maxValue=Math.max(0,...lines.flatMap(r => r.points.filter(p => number(p.v)).map(p => Math.abs(p.v))));
      const h=66+lines.length*38;
      const {figure,width}=this.figure(h,signal.label + " by workload, source and minute");
      const left=width<450 ? 112 : 158, inner=width-left-14;
      const columns=1+Math.round((maxT-minT)/MINUTE), cell=inner/columns;
      lines.forEach((row,i) => {
        const y=18+i*38;
        figure.append(svg("text",{x:left-8,y:y+17,"text-anchor":"end",fill:colors.axis,"font-size":width<450?10:12},row.name));
        for (const p of row.points) {
          const strength=number(p.v) ? .13+.87*Math.min(1,Math.abs(p.v)/(maxValue || 1)) : 0;
          const rect=svg("rect",{x:left+Math.round((p.t-minT)/MINUTE)*cell,y,width:Math.max(.6,cell-.7),height:26,
            fill:p.v<0?"#fa8d8a":row.color,"fill-opacity":strength,stroke:number(p.v)?"none":colors.grid});
          rect.append(svg("title",{},row.name+" · "+clock(p.t)+" UTC · "+display(p.v,signal.unit)));
          figure.append(rect);
        }
      });
      const lbl={y:h-12,fill:colors.axis,"font-family":"ui-monospace, monospace","font-size":10};
      figure.append(svg("text",{...lbl,x:left},clock(minT)+" UTC"));
      if (minT!==maxT) figure.append(svg("text",{...lbl,x:width-14,"text-anchor":"end"},clock(maxT)+" UTC"));
      this.legend([["0 to "+display(maxValue,signal.unit)+" by magnitude","#6094ff","solid"]]);
    }
  }
  window.ChartExplorer = ChartExplorer;
})();
