/* Live agent topology. The runtime supplies every node, relationship and transfer. */
(() => {
  "use strict";

  const colors = {
    coordinator: "#faff69", analyst: "#6399ff", verifier: "#c99aff", worker: "#c2c2b9",
    assignment: "#faff69", message: "#6399ff",
  };
  const ended = new Set(["stopped", "completed", "done", "failed", "error", "finished", "offline", "idle"]);
  const active = a => !ended.has(String(a.status).toLowerCase());
  const clamp = (n, low, high) => Math.min(high, Math.max(low, n));
  const slots = [
    [-1.28, .40, .40], [1.32, .12, -.46], [-.72, -.83, -.46], [.73, .88, .18],
    [1.03, -.69, .58], [-.44, .91, -.71], [-1.39, -.36, .12], [.10, -.81, .89],
    [.40, .20, 1.28], [.05, .34, -1.27], [-.86, .08, -.93], [1.31, .55, .50],
  ];
  const overlap = (a, b) => a.x < b.x+b.w && a.x+a.w > b.x && a.y < b.y+b.h && a.y+a.h > b.y;

  class AgentGraph {
    constructor(canvas, {onSelect = () => {}} = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      if (!this.ctx) throw new Error("Canvas rendering is unavailable.");
      this.onSelect = onSelect;
      this.nodes = new Map();
      this.positions = new Map();
      this.transfers = [];
      this.births = new Map();
      this.pointers = new Map();
      this.hits = [];
      this.selected = "";
      this.hover = "";
      this.focusId = "";
      this.visible = true;
      this.reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

      this.resize = new ResizeObserver(() => this.schedule());
      this.resize.observe(canvas);
      this.intersection = new IntersectionObserver(([entry]) => {
        this.visible = entry.isIntersecting;
        if (!this.visible) this.disconnect();
        else this.schedule();
      });
      this.intersection.observe(canvas);
      this.visibilityChange = () => {
        if (document.hidden) this.disconnect();
        else this.schedule();
      };
      document.addEventListener("visibilitychange", this.visibilityChange);
      this.resizeScreen = () => this.schedule();
      window.addEventListener("resize", this.resizeScreen);
      this.bindControls();
      this.reset();
    }

    reset() {
      this.yaw = -.18;
      this.pitch = -.10;
      this.zoom = 1;
      this.schedule();
    }

    zoomBy(factor) {
      this.zoom = clamp(this.zoom * factor, .65, 2.25);
      this.schedule();
    }

    select(id) {
      this.selected = id || "";
      this.schedule();
    }

    disconnect() {
      this.seen = null;
      this.transfers = [];
      this.births.clear();
      this.schedule();
    }

    update(snapshot, selected = this.selected) {
      const {agents, events, run_id: run} = snapshot;
      const clock = performance.now();
      const serverTime = Date.parse(snapshot.now);
      if (run !== this.run) {
        this.run = run;
        this.positions.clear();
        this.focusId = this.hover = "";
        this.disconnect();
      }
      this.selected = selected || "";
      const byId = new Map(agents.map(a => [a.id, a]));
      const recent = agents.filter(a => !active(a)).sort((a,b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
      const retain = new Map();
      const include = agent => {
        while (agent && !retain.has(agent.id)) {
          retain.set(agent.id, agent);
          agent = byId.get(agent.parent_id);
        }
      };
      agents.filter(active).forEach(include);
      include(byId.get(this.selected));
      recent.slice(0, 7).forEach(include);
      this.nodes = retain;
      this.layout();
      if (!retain.has(this.focusId)) this.focusId = "";
      if (!retain.has(this.hover)) this.hover = "";

      const isContinuous = this.seen && clock - this.lastPoll < 3500 && serverTime >= this.serverTime &&
        serverTime - this.serverTime < 3500 && events.some(e => this.seen.has(e.id));
      if (isContinuous && !document.hidden && this.visible) {
        const routes = new Set();
        for (const e of events) {
          const age = serverTime - Date.parse(e.ingested_at || e.ts);
          if (this.seen.has(e.id) || !Number.isFinite(age) || age < 0 || age > 2500) continue;
          if (e.type === "agent_started" && retain.has(e.agent_id)) this.births.set(e.agent_id, clock);
          if (e.type !== "task_assigned" && e.type !== "agent_message") continue;
          const from = e.agent_id, to = e.data?.to;
          if (!retain.has(from) || !retain.has(to) || from === to) continue;
          const route = JSON.stringify([from, to, e.type]);
          if (routes.has(route)) continue;
          routes.add(route);
          this.transfers.push({from, to, color: e.type === "task_assigned" ? colors.assignment : colors.message, at: clock});
        }
      }
      this.seen = !document.hidden && this.visible ? new Set(events.map(e => e.id)) : null;
      this.lastPoll = clock;
      this.serverTime = serverTime;
      this.schedule();
    }

    layout() {
      for (const id of this.positions.keys()) if (!this.nodes.has(id)) this.positions.delete(id);
      const used = new Set(Array.from(this.positions.values(), p => p.slot));
      for (const a of this.nodes.values()) {
        if (this.positions.has(a.id)) continue;
        // The coordinator owns the centre. Stable slots keep workers in place as siblings arrive and leave.
        if (!a.parent_id && !used.has(-1)) {
          this.positions.set(a.id, {slot: -1, point: [0, .04, 0]});
          used.add(-1);
        } else {
          let slot = 0;
          while (used.has(slot)) slot++;
          used.add(slot);
          const turn = Math.floor(slot / slots.length);
          const [x,y,z] = slots[slot % slots.length];
          const angle = turn * 2.4;
          const point = [x*Math.cos(angle)+z*Math.sin(angle), y+turn*.12, z*Math.cos(angle)-x*Math.sin(angle)];
          this.positions.set(a.id, {slot, point});
        }
      }
    }

    project([x,y,z]) {
      const viewX = x*this.cosYaw - z*this.sinYaw;
      const yawZ = x*this.sinYaw + z*this.cosYaw;
      const viewY = y*this.cosPitch - yawZ*this.sinPitch;
      const depth = y*this.sinPitch + yawZ*this.cosPitch;
      const scale = 4.65 / (4.65 - depth);
      return {x: this.width*.5 + viewX*this.unit*scale, y: this.height*.49 - viewY*this.unit*scale, depth, scale};
    }

    schedule() {
      if (!this.ctx || this.frame || !this.visible || document.hidden) return;
      this.frame = requestAnimationFrame(t => {
        this.frame = 0;
        if (this.visible && !document.hidden) this.draw(t);
      });
    }

    draw(t) {
      const c = this.ctx;
      const w = this.canvas.clientWidth, h = this.canvas.clientHeight;
      if (!w || !h) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
      if (this.canvas.width !== Math.round(w*dpr) || this.canvas.height !== Math.round(h*dpr)) {
        this.canvas.width = Math.round(w*dpr);
        this.canvas.height = Math.round(h*dpr);
      }
      c.setTransform(dpr, 0, 0, dpr, 0, 0);
      this.width = w; this.height = h; this.unit = Math.min(w*.265,h*.35) * this.zoom;
      this.cosYaw = Math.cos(this.yaw); this.sinYaw = Math.sin(this.yaw);
      this.cosPitch = Math.cos(this.pitch); this.sinPitch = Math.sin(this.pitch);
      const background = c.createRadialGradient(w*.53,h*.42,0,w*.5,h*.5,Math.max(w,h)*.70);
      background.addColorStop(0, "#282822"); background.addColorStop(1, "#1b1b19");
      c.fillStyle = background; c.fillRect(0,0,w,h);
      this.drawGrid();

      const projected = new Map();
      for (const a of this.nodes.values()) {
        const pos = this.project(this.positions.get(a.id).point);
        const radius = !a.parent_id ? 15 : active(a) ? 11 : 6.5;
        projected.set(a.id, {...pos, a, r: clamp(radius*pos.scale*Math.sqrt(this.zoom),4,24)});
      }
      const sorted = [...projected.values()].sort((a,b) => a.depth-b.depth);
      for (const p of sorted) {
        const parent = projected.get(p.a.parent_id);
        if (!parent) continue;
        const selected = this.selected && (p.a.id === this.selected || p.a.parent_id === this.selected);
        c.strokeStyle = selected ? "#faff69c0" : active(p.a) ? "#b3b0a694" : "#8a88803d";
        c.lineWidth = selected || active(p.a) ? 1.4 : 1;
        this.line(parent,p);
      }
      this.transfers = this.transfers.filter(m => t-m.at < 1250 && projected.has(m.from) && projected.has(m.to));
      for (const m of this.transfers) {
        const from = projected.get(m.from), to = projected.get(m.to);
        const progress = this.reducedMotion.matches ? .55 : clamp((t-m.at)/1250, 0, 1);
        c.strokeStyle = m.color+"ab"; c.lineWidth = 2; this.line(from,to);
        const x = from.x+(to.x-from.x)*progress, y = from.y+(to.y-from.y)*progress;
        c.fillStyle = m.color+"35"; this.circle(x,y,7); c.fill();
        c.fillStyle = m.color; this.circle(x,y,3.2); c.fill();
      }
      for (const [id, at] of this.births) if (t-at >= 1050 || !projected.has(id)) this.births.delete(id);
      for (const p of sorted) this.drawNode(p,t);
      this.hits = sorted;
      this.drawLabels(sorted);
      clearTimeout(this.fadeTimer);
      if (!this.reducedMotion.matches && (this.transfers.length || this.births.size)) this.schedule();
      else if (this.transfers.length || this.births.size) {
        const ends = [...this.transfers.map(m => m.at + 1250), ...Array.from(this.births.values(), at => at + 1050)];
        this.fadeTimer = setTimeout(() => this.schedule(), Math.max(12, Math.min(...ends) - t));
      }
    }

    line(a,b) {
      const c = this.ctx;
      c.beginPath(); c.moveTo(a.x,a.y); c.lineTo(b.x,b.y); c.stroke();
    }

    circle(x,y,r) {
      this.ctx.beginPath();
      this.ctx.arc(x,y,r,0,Math.PI*2);
    }

    drawGrid() {
      const c = this.ctx, extent = 1.6;
      c.strokeStyle = "rgba(184,183,165,.16)"; c.lineWidth = .7;
      for (let i=-4; i<=4; i++) {
        const n = i*.4;
        this.line(this.project([n,-1.05,-extent]),this.project([n,-1.05,extent]));
        this.line(this.project([-extent,-1.05,n]),this.project([extent,-1.05,n]));
      }
    }

    drawNode(p,t) {
      const c = this.ctx, {a,x,y,r} = p;
      const color = colors[a.role] || colors.worker;
      const running = active(a), selected = a.id === this.selected;
      const focus = a.id === this.hover || a.id === this.focusId;
      if (running) {
        const halo = c.createRadialGradient(x,y,r*.2,x,y,r*2.35);
        halo.addColorStop(0,color+"61"); halo.addColorStop(1,color+"00");
        c.fillStyle = halo; this.circle(x,y,r*2.35); c.fill();
      }
      const sphere = c.createRadialGradient(x-r*.32,y-r*.42,r*.04,x+r*.15,y+r*.25,r*1.35);
      sphere.addColorStop(0,running ? "#ffffed" : "#b2b1ab");
      sphere.addColorStop(.33,running ? color : "#7c7b74"); sphere.addColorStop(1,"#32322f");
      c.fillStyle = sphere; this.circle(x,y,r); c.fill();
      c.strokeStyle = running ? color : "#99988c94"; c.lineWidth = 1; c.stroke();
      if (!a.parent_id || selected || focus) {
        c.strokeStyle = selected ? "#ffffff" : focus ? "#eeeee5" : color+"9c";
        c.lineWidth = selected ? 2 : 1;
        this.circle(x,y,r+4); c.stroke();
      }
      if (this.births.has(a.id)) {
        const age = clamp((t-this.births.get(a.id))/1050,0,1);
        c.save(); c.globalAlpha = this.reducedMotion.matches ? .65 : 1-age;
        c.strokeStyle = color; c.lineWidth = 1.5;
        this.circle(x,y,r+(this.reducedMotion.matches ? 7 : 4+14*age)); c.stroke(); c.restore();
      }
    }

    drawLabels(points) {
      const c = this.ctx, occupied = [];
      const priority = p => (p.a.id === this.selected ? 16 : 0) + (p.a.id === this.hover || p.a.id === this.focusId ? 8 : 0)
        + (!p.a.parent_id ? 4 : 0) + (active(p.a) ? 2 : 0);
      const nodes = points.map(p => ({x:p.x-p.r-1,y:p.y-p.r-1,w:p.r*2+2,h:p.r*2+2}));
      for (const p of [...points].sort((a,b) => priority(b)-priority(a) || b.depth-a.depth)) {
        const important = active(p.a) || priority(p)>=8;
        const name = p.a.name || p.a.id;
        const label = name.length>30 ? name.slice(0,29)+"…" : name;
        c.font = (important ? "600 12px" : "11px") + ' "Inter", "Segoe UI", system-ui, sans-serif';
        const w = Math.ceil(c.measureText(label).width)+12, h = 20;
        const positions = [[p.x-w/2,p.y+p.r+7],[p.x-w/2,p.y-p.r-h-6],[p.x+p.r+8,p.y-h/2],[p.x-p.r-w-8,p.y-h/2]];
        const options = positions.map(([x,y])=>({x,y,w,h})).filter(b=>b.x>=2 && b.x+w<=this.width-2 && b.y>=2 && b.y+h<=this.height-2);
        const box = options.find(b=>![...nodes,...occupied].some(o=>overlap(o,b)));
        if (!box) continue;
        occupied.push(box);
        c.fillStyle = important ? "#232321f5" : "#20201ddc";
        c.beginPath();
        if (c.roundRect) c.roundRect(box.x,box.y,w,h,2); else c.rect(box.x,box.y,w,h);
        c.fill();
        c.fillStyle = important ? "#fafaf3" : "#b4b3a9";
        c.textBaseline = "middle"; c.textAlign = "left"; c.fillText(label,box.x+6,box.y+h*.50);
      }
    }

    hit(event) {
      const box = this.canvas.getBoundingClientRect();
      const x = (event.clientX-box.left)*this.width/box.width, y = (event.clientY-box.top)*this.height/box.height;
      for (let i=this.hits.length-1; i>=0; i--) {
        const p = this.hits[i];
        if (Math.hypot(x-p.x,y-p.y) <= p.r+6) return p.a.id;
      }
      return "";
    }

    pick(id) {
      this.select(id === this.selected ? "" : id);
      this.onSelect(this.selected);
    }

    bindControls() {
      const canvas = this.canvas;
      canvas.style.touchAction = "none";
      canvas.style.cursor = "grab";
      if (!canvas.hasAttribute("tabindex")) canvas.tabIndex = 0;
      canvas.addEventListener("pointerdown", e => {
        if (e.button !== 0) return;
        canvas.focus({preventScroll:true});
        canvas.setPointerCapture(e.pointerId);
        this.pointers.set(e.pointerId, {x:e.clientX,y:e.clientY,startX:e.clientX,startY:e.clientY});
        this.dragged = this.pointers.size > 1;
        canvas.style.cursor = "grabbing";
      });
      canvas.addEventListener("pointermove", e => {
        const point = this.pointers.get(e.pointerId);
        if (!point) {
          const target = this.hit(e);
          if (this.hover !== target) {
            this.hover = target;
            canvas.style.cursor = target ? "pointer" : "grab";
            canvas.title = this.nodes.get(target)?.id || "";
            this.schedule();
          }
          return;
        }
        const dx = e.clientX-point.x, dy = e.clientY-point.y;
        if (this.pointers.size > 1) {
          const other = [...this.pointers.values()].find(p => p !== point);
          const old = Math.hypot(point.x-other.x,point.y-other.y);
          const distance = Math.hypot(e.clientX-other.x,e.clientY-other.y);
          if (old > 4 && distance > 4) this.zoomBy(distance/old);
          this.dragged = true;
        } else if (this.dragged || Math.hypot(e.clientX-point.startX,e.clientY-point.startY)>4) {
          this.dragged = true;
          this.yaw -= dx*.009; this.pitch = clamp(this.pitch + dy*.009,-1.38,1.38);
        }
        point.x=e.clientX; point.y=e.clientY;
        this.schedule();
      });
      const release = e => {
        if (!this.pointers.delete(e.pointerId)) return;
        if (e.type === "pointerup" && !this.dragged) this.pick(this.hit(e));
        if (canvas.hasPointerCapture(e.pointerId)) canvas.releasePointerCapture(e.pointerId);
        if (!this.pointers.size) canvas.style.cursor = this.hover ? "pointer" : "grab";
      };
      canvas.addEventListener("pointerup", release);
      canvas.addEventListener("pointercancel", release);
      canvas.addEventListener("lostpointercapture", release);
      canvas.addEventListener("pointerleave", () => { this.hover=""; canvas.title=""; this.schedule(); });
      canvas.addEventListener("wheel", e => {
        e.preventDefault();
        const delta = e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? this.height : 1);
        this.zoomBy(Math.exp(clamp(-delta*.0016,-.5,.5)));
      }, {passive:false});
      canvas.addEventListener("blur", () => { this.focusId=""; this.schedule(); });
      canvas.addEventListener("keydown", e => {
        const ids = [...this.nodes.keys()];
        switch (e.key) {
          case "ArrowLeft": this.yaw -= .15; break;
          case "ArrowRight": this.yaw += .15; break;
          case "ArrowUp": this.pitch = clamp(this.pitch+.13,-1.38,1.38); break;
          case "ArrowDown": this.pitch = clamp(this.pitch-.13,-1.38,1.38); break;
          case "+": case "=": this.zoomBy(1.15); break;
          case "-": this.zoomBy(1/1.15); break;
          case "Home": this.reset(); break;
          case "Escape": this.focusId=""; this.pick(""); break;
          case "[": case "]": {
            if (!ids.length) break;
            const current = ids.indexOf(this.focusId || this.selected);
            const next = current < 0 ? (e.key === "]" ? 0 : ids.length-1) : (current+(e.key === "]" ? 1 : -1)+ids.length)%ids.length;
            this.focusId = ids[next]; canvas.title = this.focusId;
            break;
          }
          case "Enter": case " ": this.pick(this.focusId || this.selected || ids[0] || ""); break;
          default: return;
        }
        e.preventDefault(); this.schedule();
      });
    }
  }
  window.AgentGraph = AgentGraph;
})();
