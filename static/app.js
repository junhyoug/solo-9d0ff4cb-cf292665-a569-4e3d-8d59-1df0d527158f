(() => {
  "use strict";

  // ------------------------------------------------------------ shared utils

  const esc = (value) =>
    String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[ch]);

  const shortTime = (iso) => {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  };

  const toastEl = document.getElementById("toast");
  let toastTimer = null;

  function showToast(message, kind) {
    if (!message) return;
    toastEl.textContent = message;
    toastEl.className = `toast ${kind || "info"}`;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toastEl.hidden = true; }, 7000);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      method: options.method || "GET",
      headers: { "Content-Type": "application/json" },
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch { /* ignore */ }
    if (!res.ok) {
      const msg = (data && data.message) || `请求失败（HTTP ${res.status}）`;
      const error = new Error(msg);
      error.status = res.status;
      error.data = data;
      throw error;
    }
    return data;
  }

  // ------------------------------------------------------------ pure renderers

  function tileCard(tile, compact = false) {
    const artifact = tile.artifact
      ? `<div class="meta" title="${esc(tile.artifact.name)}">成果 ${esc(tile.artifact.name)}</div>`
      : "";
    const pod = tile.pod_id
      ? `<div class="meta">${esc(tile.pod_id)} · ${esc(tile.pod_state_label)}</div>`
      : "";
    return `
      <div class="tile ${compact ? "compact" : ""} state-${esc(tile.state)}">
        <div class="idx">#${tile.index}</div>
        <div class="meta">第 ${tile.epoch} 轮 · 尝试 ${tile.attempts}</div>
        <span class="badge ${esc(tile.state)}">${esc(tile.state_label)}</span>
        ${pod}${artifact}
      </div>`;
  }

  function podActions(pod, base) {
    if (pod.state === "exited") {
      return `<span class="badge exited">已退出 · 已释放名额</span>`;
    }
    const deliver = pod.state === "running"
      ? `<button class="btn small primary" data-act="deliver" data-id="${esc(pod.id)}">交件</button>`
      : `<button class="btn small" disabled title="退出中的 Pod 交件不入清单">交件</button>`;
    const exit = pod.state === "running"
      ? `<button class="btn small" data-act="exit" data-id="${esc(pod.id)}">请求退出</button>`
      : `<button class="btn small" data-act="finish-exit" data-id="${esc(pod.id)}">完成退出</button>`;
    return `${deliver}${exit}`;
  }

  // ------------------------------------------------------------ drill view

  class DrillView {
    constructor(config) {
      this.key = config.key;
      this.root = config.root;
      this.paths = config.paths; // { state, total, reset, pod(id, act) }
      this.onState = config.onState || null;
      this.state = null;
      this.busy = false;
      this.els = {};
      for (const [name, id] of Object.entries(config.ids)) {
        this.els[name] = document.getElementById(id);
      }
      this._bindForm();
    }

    _bindForm() {
      if (this.els.totalForm) {
        this.els.totalForm.addEventListener("submit", (event) => {
          event.preventDefault();
          const raw = this.els.totalInput.value.trim();
          const max = this.state ? this.state.max_total : 100;
          if (raw === "") { showToast("请填写切片总数。", "error"); return; }
          const total = Number(raw);
          if (!Number.isInteger(total) || total < 0 || total > max) {
            showToast(`切片总数必须是 0 到 ${max} 之间的整数。`, "error");
            return;
          }
          this.run(() => api(this.paths.total, { method: "POST", body: { total } }), "范围已调整。");
        });
      }
      if (this.els.resetBtn) {
        this.els.resetBtn.addEventListener("click", () => {
          const raw = this.els.totalInput.value.trim();
          const parsed = Number(raw);
          const fallback = this.state ? this.state.total : 6;
          const total = raw !== "" && Number.isInteger(parsed) && parsed >= 0 && parsed <= (this.state.max_total || 100)
            ? parsed
            : fallback;
          this.run(() => api(this.paths.reset, { method: "POST", body: { total } }), "演练已重置。");
        });
      }
      if (this.els.refreshBtn) {
        this.els.refreshBtn.addEventListener("click", () => this.refresh());
      }
    }

    async refresh() {
      try {
        const data = await api(this.paths.state);
        // Rehearsal state endpoint wraps the snapshot in {active, state};
        // primary /api/state returns the snapshot directly.
        this.state = data.state && this.key === "rehearsal" ? data.state : data;
        if (this.key === "rehearsal" && data.active === false) {
          rehearsalController.hide();
          return;
        }
        this.render();
        if (this.onState) this.onState(this.state, data);
      } catch (err) {
        showToast(err.message, "error");
      }
    }

    setState(state) {
      this.state = state;
      this.render();
    }

    async run(actionFactory, successFallback) {
      if (this.busy) return;
      this.busy = true;
      this.setControlsEnabled(false);
      try {
        const data = await actionFactory();
        showToast((data && data.message) || successFallback, (data && data.kind) || "success");
        if (data && data.state) this.state = data.state;
        if (this.onState) this.onState(this.state, data);
      } catch (err) {
        if (err.data && err.data.state) this.state = err.data.state;
        showToast(err.message, "error");
        if (this.onState) this.onState(this.state, err.data || {}, err);
      } finally {
        this.busy = false;
        this.setControlsEnabled(true);
        this.render();
      }
    }

    podAction(id, act) {
      const path = this.paths.pod(id, act);
      this.run(() => api(path, { method: "POST", body: {} }), "操作完成。");
    }

    setControlsEnabled(enabled) {
      if (this.els.totalInput) this.els.totalInput.disabled = !enabled;
      if (this.els.totalForm) {
        const btn = this.els.totalForm.querySelector("button");
        if (btn) btn.disabled = !enabled;
      }
      if (this.els.resetBtn) this.els.resetBtn.disabled = !enabled;
    }

    renderStats(s) {
      const items = [
        ["名额占用", `${s.stats.occupied} / ${s.max_slots}`, s.stats.occupied >= s.max_slots ? "warn" : ""],
        ["空余名额", s.stats.free, s.stats.free > 0 ? "ok" : ""],
        ["成果清单", s.stats.accepted, "ok"],
        ["已完成切片", `${s.stats.completed} / ${s.total}`, ""],
        ["待派发", s.stats.pending, ""],
        ["运行中 Pod", s.stats.running_pods, ""],
        ["退出中 Pod", s.stats.terminating_pods, s.stats.terminating_pods ? "warn" : ""],
        ["撤下成果", s.stats.revoked, s.stats.revoked ? "warn" : ""],
      ];
      this.els.stats.innerHTML = items.map(([k, v, cls]) => `
        <div class="stat"><div class="k">${esc(k)}</div><div class="v ${cls}">${esc(v)}</div></div>
      `).join("");
    }

    renderSlots(s) {
      if (!this.els.slotText) return;
      this.els.slotText.textContent = `${s.stats.occupied} / ${s.max_slots}`;
      const terminating = s.pods.filter((p) => p.state === "terminating").length;
      const dots = [];
      for (let i = 0; i < s.max_slots; i += 1) {
        let cls = "";
        if (i < s.stats.occupied) cls = i < s.stats.occupied - terminating ? "on" : "term";
        dots.push(`<span class="dot ${cls}"></span>`);
      }
      this.els.slotDots.innerHTML = dots.join("");
    }

    renderTiles(s) {
      this.els.scopeNote.textContent = s.scope
        ? `当前范围 #0 – #${s.scope.to}（${s.total} 片）`
        : "当前范围为空（0 片）";
      this.els.tileGrid.innerHTML = s.tiles.length
        ? s.tiles.map((t) => tileCard(t)).join("")
        : `<div class="empty">当前没有切片。把总数调大即可纳入。</div>`;

      if (s.out_of_scope_tiles.length) {
        this.els.outScope.hidden = false;
        this.els.outScopeGrid.innerHTML = s.out_of_scope_tiles.map((t) => tileCard(t, true)).join("");
      } else {
        this.els.outScope.hidden = true;
        this.els.outScopeGrid.innerHTML = "";
      }
    }

    renderPods(s) {
      if (!s.pods.length) {
        this.els.podList.innerHTML = `<div class="empty">还没有 Pod。调整切片总数会自动派发。</div>`;
        return;
      }
      this.els.podList.innerHTML = s.pods.map((pod) => {
        const flags = [];
        if (pod.holds_slot) flags.push(pod.state === "terminating" ? "占名额（退出中）" : "占名额");
        else flags.push("不占名额");
        if (pod.stale) flags.push("旧轮次 Pod");
        if (!pod.tile_in_scope) flags.push("越界切片");
        const delivery = pod.delivery_name
          ? ` · 已交件 <span class="name">${esc(pod.delivery_name)}</span>`
          : "";
        return `
          <div class="pod ${pod.stale ? "stale" : ""}">
            <div class="row1">
              <span class="id">${esc(pod.id)}</span>
              <span class="badge ${esc(pod.state)}">${esc(pod.state_label)}</span>
              ${flags.map((f) => `<span class="badge pending">${esc(f)}</span>`).join("")}
            </div>
            <div class="row2">
              切片 #${pod.index} · 第 ${pod.epoch} 轮 · 尝试 ${pod.attempt}${delivery}
              ${pod.exit_requested_at ? ` · 退出请求 ${shortTime(pod.exit_requested_at)}` : ""}
              ${pod.exited_at ? ` · 已退出 ${shortTime(pod.exited_at)}` : ""}
            </div>
            <div class="actions">${podActions(pod, this.paths.podBase)}</div>
          </div>`;
      }).join("");
    }

    renderArtifacts(s) {
      this.els.artifactCount.textContent = `共 ${s.artifacts.length} 份`;
      this.els.artifactList.innerHTML = s.artifacts.length
        ? s.artifacts.map((a) => `
            <li>
              <span class="name">${esc(a.name)}</span>
              <span class="meta">切片 #${a.index} · 第 ${a.epoch} 轮 · ${esc(a.pod_id)} · ${shortTime(a.delivered_at)}</span>
            </li>`).join("")
        : `<li class="empty">暂无成果。让运行中的 Pod 交件。</li>`;

      this.els.revokedList.innerHTML = s.revoked.length
        ? s.revoked.map((r) => `
            <li>
              <span class="name">${esc(r.name)}</span>
              <span class="meta">切片 #${r.index} · ${esc(r.reason)} · ${shortTime(r.revoked_at)}</span>
            </li>`).join("")
        : `<li class="empty">暂无撤下记录。</li>`;
    }

    renderEvents(s) {
      this.els.eventList.innerHTML = s.events.length
        ? s.events.map((e) => `
            <li class="${esc(e.level)}">
              <span class="t">${shortTime(e.at)}</span>
              <span class="m">${esc(e.message)}</span>
            </li>`).join("")
        : `<li class="empty">暂无事件。</li>`;
    }

    render() {
      if (!this.state) return;
      const s = this.state;
      this.renderSlots(s);
      this.renderStats(s);
      this.renderTiles(s);
      this.renderPods(s);
      this.renderArtifacts(s);
      this.renderEvents(s);
      if (this.els.totalInput && document.activeElement !== this.els.totalInput) {
        this.els.totalInput.value = String(s.total);
      }
      if (this.els.totalInput) this.els.totalInput.max = String(s.max_total);
    }
  }

  // ------------------------------------------------------------ instantiate views

  const mainView = new DrillView({
    key: "main",
    root: document.getElementById("main-scene"),
    ids: {
      totalInput: "total-input",
      totalForm: "total-form",
      resetBtn: "reset-btn",
      stats: "stats",
      tileGrid: "tile-grid",
      outScope: "out-scope",
      outScopeGrid: "out-scope-grid",
      scopeNote: "scope-note",
      podList: "pod-list",
      artifactList: "artifact-list",
      artifactCount: "artifact-count",
      revokedList: "revoked-list",
      eventList: "event-list",
      slotText: "slot-text",
      slotDots: "slot-dots",
    },
    paths: {
      state: "/api/state",
      total: "/api/total",
      reset: "/api/reset",
      pod: (id, act) => `/api/pods/${encodeURIComponent(id)}/${act}`,
    },
    onState: (state) => operationsController.renderFromState(state),
  });

  const rehearsalView = new DrillView({
    key: "rehearsal",
    root: document.getElementById("rehearsal-scene"),
    ids: {
      totalInput: "r-total-input",
      totalForm: "r-total-form",
      resetBtn: "r-reset-btn",
      refreshBtn: "r-refresh-btn",
      stats: "r-stats",
      tileGrid: "r-tile-grid",
      outScope: "r-out-scope",
      outScopeGrid: "r-out-scope-grid",
      scopeNote: "r-scope-note",
      podList: "r-pod-list",
      artifactList: "r-artifact-list",
      artifactCount: "r-artifact-count",
      revokedList: "r-revoked-list",
      eventList: "r-event-list",
      slotText: "r-slot-text",
      slotDots: "r-slot-dots",
    },
    paths: {
      state: "/api/rehearsal",
      total: "/api/rehearsal/total",
      reset: "/api/rehearsal/reset",
      pod: (id, act) => `/api/rehearsal/pods/${encodeURIComponent(id)}/${act}`,
    },
  });

  // Scoped event delegation for pod action buttons in either scene.
  document.addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-act]");
    if (!btn || btn.disabled) return;
    const rootEl = btn.closest("[data-scene-root]");
    const key = rootEl ? rootEl.getAttribute("data-scene-root") : "main";
    const view = key === "rehearsal" ? rehearsalView : mainView;
    view.podAction(btn.dataset.id, btn.dataset.act);
  });

  // ------------------------------------------------------------ operations panel

  const KIND_CLASS = {
    reset: "kind-reset",
    total: "kind-total",
    deliver: "kind-deliver",
    exit: "kind-exit",
    finish_exit: "kind-finish",
  };

  const operationsController = {
    ops: [],
    selectedId: null,
    stale: false,
    listEl: document.getElementById("op-list"),
    openBtn: document.getElementById("op-open-btn"),
    selectedEl: document.getElementById("op-selected"),
    reselectHint: document.getElementById("op-reselect-hint"),
    sceneEl: document.getElementById("rehearsal-scene"),
    closeBtn: document.getElementById("rehearsal-close-btn"),
    sourceTitle: document.getElementById("r-source-title"),
    sourceMessage: document.getElementById("r-source-message"),

    renderFromState(state) {
      if (state && Array.isArray(state.operations)) {
        this.ops = state.operations;
        this.render();
      }
    },

    render() {
      // Drop the selection if it has left the current 20-item list.
      const stillListed = this.selectedId
        && this.ops.some((op) => op.id === this.selectedId);
      if (this.selectedId && !stillListed) this.stale = true;
      if (stillListed) this.stale = false;

      if (!this.ops.length) {
        this.listEl.innerHTML = `<li class="empty">本场还没有成功操作。调整范围、交件或退出后，这里会列出最近 20 次。</li>`;
      } else {
        this.listEl.innerHTML = this.ops.map((op) => {
          const selected = op.id === this.selectedId;
          return `
            <li class="op-item ${selected ? "selected" : ""}" data-op-id="${esc(op.id)}"
                title="点击选择，再点「从此步另开演练副本」；也可直接点右侧另开">
              <label class="op-radio"><input type="radio" name="op-pick" ${selected ? "checked" : ""} tabindex="-1"></label>
              <span class="op-seq">#${esc(op.seq)}</span>
              <span class="badge op-kind ${KIND_CLASS[op.kind] || ""}">${esc(op.label || op.kind)}</span>
              <span class="op-message">${esc(op.message)}</span>
              <span class="op-time">${shortTime(op.at)}</span>
              <button type="button" class="btn small primary" data-op-open="${esc(op.id)}">另开</button>
            </li>`;
        }).join("");
      }

      this.reselectHint.hidden = !this.stale;
      const selectedOp = this.ops.find((op) => op.id === this.selectedId);
      const rehearsalOpen = !this.sceneEl.hidden;
      if (this.stale) {
        this.selectedEl.textContent = "原选择已移出列表，请重新选择。";
      } else if (selectedOp) {
        this.selectedEl.textContent = `已选 ${selectedOp.id} · ${selectedOp.label} · ${selectedOp.message}`;
      } else {
        this.selectedEl.textContent = "尚未选择操作点。";
      }
      this.openBtn.disabled = !selectedOp || rehearsalOpen;
      this.openBtn.textContent = rehearsalOpen
        ? "已有副本进行中，请先关闭副本"
        : "从此步另开演练副本";
    },

    select(id) {
      this.selectedId = id;
      this.stale = false;
      this.render();
    },

    async open(id) {
      const opId = id || this.selectedId;
      if (!opId) {
        showToast("请先在列表中选择一步成功操作。", "warning");
        return;
      }
      if (!this.sceneEl.hidden) {
        showToast("副本一次只能开一场，请先关闭当前副本。", "warning");
        return;
      }
      this.openBtn.disabled = true;
      try {
        const data = await api("/api/rehearsals", {
          method: "POST",
          body: { operation_id: opId },
        });
        this.stale = false;
        this.showRehearsal(data);
        showToast(data.message || "演练副本已开启。", data.kind || "success");
      } catch (err) {
        const code = err.data && err.data.code;
        if (err.data && (err.data.reselect || code === "operation_unavailable")) {
          this.stale = true;
          this.selectedId = null;
          showToast(err.message, "error");
          try {
            const fresh = await api("/api/operations");
            this.ops = fresh.operations || [];
          } catch { /* keep old list */ }
          this.render();
        } else if (code === "rehearsal_conflict") {
          showToast(err.message, "warning");
          await rehearsalController.refresh();
        } else {
          showToast(err.message, "error");
        }
      } finally {
        this.render();
      }
    },

    showRehearsal(data) {
      const info = data.rehearsal || data;
      const state = data.state || (info && info.state);
      const source = info.source_operation || data.source_operation || null;
      this.sceneEl.hidden = false;
      if (source) {
        this.sourceTitle.textContent = `从 ${source.id} · ${source.label} 刚完成时的状态`;
        this.sourceMessage.textContent = source.message || "";
      } else {
        this.sourceTitle.textContent = `副本 ${info.id || info.rehearsal_id || ""}`;
        this.sourceMessage.textContent = "";
      }
      rehearsalView.setState(state);
      this.render();
      this.sceneEl.scrollIntoView({ behavior: "smooth", block: "start" });
    },

    hideRehearsal() {
      this.sceneEl.hidden = true;
      rehearsalView.state = null;
      this.render();
    },
  };

  // Rehearsal-level controller (initial probe / refresh / close).
  const rehearsalController = {
    async refresh() {
      try {
        const data = await api("/api/rehearsal");
        if (data && data.active && data.state) {
          operationsController.showRehearsal(data);
        } else {
          operationsController.hideRehearsal();
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    },
    hide() {
      operationsController.hideRehearsal();
    },
  };

  operationsController.listEl.addEventListener("click", (event) => {
    const openBtn = event.target.closest("[data-op-open]");
    if (openBtn) {
      event.stopPropagation();
      operationsController.open(openBtn.getAttribute("data-op-open"));
      return;
    }
    const item = event.target.closest(".op-item[data-op-id]");
    if (item) operationsController.select(item.getAttribute("data-op-id"));
  });

  operationsController.openBtn.addEventListener("click", () => {
    operationsController.open();
  });

  operationsController.closeBtn.addEventListener("click", async () => {
    try {
      const data = await api("/api/rehearsal/close", { method: "POST", body: {} });
      operationsController.hideRehearsal();
      showToast((data && data.message) || "副本已关闭，可以另开。", "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // ------------------------------------------------------------ boot

  mainView.refresh().then(() => operationsController.render());
  rehearsalController.refresh();
})();
