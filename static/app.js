(() => {
  const $ = (id) => document.getElementById(id);

  let latestSnapshot = null;
  let latestDetailSamples = null;
  let ws = null;
  let wsRetryTimer = null;
  let sse = null;
  let toastTimer = null;

  function fmtSplit(s) {
    if (!s || s <= 0 || s > 3600) return "--:--";
    const mins = Math.floor(s / 60);
    const secs = (s - mins * 60).toFixed(1).padStart(4, "0");
    return `${mins}:${secs}`;
  }

  function fmtDuration(sec) {
    const total = Math.max(0, Math.round(sec || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function fmtDate(ts) {
    if (!ts) return "";
    return new Date(ts * 1000).toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  }

  function showToast(msg, isErr = false) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.toggle("err", isErr);
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 4200);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    let body = null;
    try { body = await res.json(); } catch {}
    if (!res.ok) {
      throw new Error((body && (body.detail || body.error)) || `HTTP ${res.status}`);
    }
    return body;
  }

  // ---------- Live Canvas Chart ----------

  function drawChart(canvas, pts) {
    if (!canvas) return;
    const host = canvas.parentElement || canvas;
    const rect = host.getBoundingClientRect();
    const w = Math.floor(rect.width);
    const h = Math.floor(rect.height);
    if (w <= 0 || h <= 0) return;

    const dpr = Math.min(window.devicePixelRatio || 1, 3);
    const pixelW = Math.max(1, Math.round(w * dpr));
    const pixelH = Math.max(1, Math.round(h * dpr));
    if (canvas.width !== pixelW || canvas.height !== pixelH) {
      canvas.width = pixelW;
      canvas.height = pixelH;
    }

    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const padX = 6;
    const padTop = 22;
    const hasTimeAxis = Boolean(
      pts && pts.length >= 2 &&
      Number.isFinite(Number(pts[0].e ?? pts[0].elapsed_s)) &&
      Number.isFinite(Number(pts[pts.length - 1].e ?? pts[pts.length - 1].elapsed_s)) &&
      Number(pts[pts.length - 1].e ?? pts[pts.length - 1].elapsed_s) > Number(pts[0].e ?? pts[0].elapsed_s)
    );
    const padBottom = hasTimeAxis ? 18 : 10;
    const plotW = Math.max(1, w - padX * 2);
    const plotH = Math.max(1, h - padTop - padBottom);

    // Subtle grid
    ctx.strokeStyle = "rgba(142, 161, 184, 0.12)";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 3; i++) {
      const y = Math.round(padTop + (plotH / 3) * i) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padX, y);
      ctx.lineTo(w - padX, y);
      ctx.stroke();
    }

    if (!pts || pts.length < 2) {
      ctx.fillStyle = "rgba(142, 161, 184, 0.55)";
      ctx.font = "12px system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("Pull the handle to chart live watts & stroke rate", w / 2, h / 2 + 4, w - 16);
      return;
    }

    let rawMaxW = 100;
    let rawMaxR = 36;
    for (let i = 0; i < pts.length; i++) {
      const pw = Math.max(0, Number(pts[i].w ?? pts[i].watts ?? 0) || 0);
      const pr = Math.max(0, Number(pts[i].r ?? pts[i].stroke_rate ?? 0) || 0);
      if (pw > rawMaxW) rawMaxW = pw;
      if (pr > rawMaxR) rawMaxR = pr;
    }
    const maxW = rawMaxW * 1.1;
    const maxR = rawMaxR * 1.1;

    ctx.lineJoin = "round";
    ctx.lineCap = "round";

    // Watts filled area
    ctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      const x = padX + (i / (pts.length - 1)) * plotW;
      const val = Math.max(0, Number(pts[i].w ?? pts[i].watts ?? 0) || 0);
      const y = padTop + plotH - (val / maxW) * plotH;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.lineTo(padX + plotW, padTop + plotH);
    ctx.lineTo(padX, padTop + plotH);
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, padTop, 0, padTop + plotH);
    grad.addColorStop(0, "rgba(34, 211, 238, 0.34)");
    grad.addColorStop(1, "rgba(34, 211, 238, 0.02)");
    ctx.fillStyle = grad;
    ctx.fill();

    // Watts line
    ctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      const x = padX + (i / (pts.length - 1)) * plotW;
      const val = Math.max(0, Number(pts[i].w ?? pts[i].watts ?? 0) || 0);
      const y = padTop + plotH - (val / maxW) * plotH;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = "#22d3ee";
    ctx.lineWidth = 2;
    ctx.stroke();

    // Stroke rate line (amber)
    ctx.beginPath();
    for (let i = 0; i < pts.length; i++) {
      const x = padX + (i / (pts.length - 1)) * plotW;
      const val = Math.max(0, Number(pts[i].r ?? pts[i].stroke_rate ?? 0) || 0);
      const y = padTop + plotH - (val / maxR) * plotH;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = "rgba(245, 158, 11, 0.85)";
    ctx.lineWidth = 1.6;
    ctx.stroke();

    // Top scale labels
    ctx.font = "11px ui-monospace, monospace";
    ctx.fillStyle = "rgba(34, 211, 238, 0.85)";
    ctx.textAlign = "left";
    ctx.fillText(`${Math.round(maxW)} W`, padX, 13);
    ctx.fillStyle = "rgba(245, 158, 11, 0.85)";
    ctx.textAlign = "right";
    ctx.fillText(`${Math.round(maxR)} spm`, w - padX, 13);

    // Bottom time span labels
    if (hasTimeAxis) {
      const firstE = Number(pts[0].e ?? pts[0].elapsed_s);
      const lastE = Number(pts[pts.length - 1].e ?? pts[pts.length - 1].elapsed_s);
      ctx.font = "10px ui-monospace, monospace";
      ctx.fillStyle = "rgba(142, 161, 184, 0.65)";
      ctx.textAlign = "left";
      ctx.fillText(fmtDuration(firstE), padX, h - 4);
      ctx.textAlign = "right";
      ctx.fillText(fmtDuration(lastE), w - padX, h - 4);
    }
  }

  function redrawCharts() {
    if (latestSnapshot) {
      drawChart($("live-chart"), latestSnapshot.workout.chart || []);
    }
    if (latestDetailSamples && !$("detail-modal").classList.contains("hidden")) {
      drawChart($("detail-chart"), latestDetailSamples);
    }
  }

  // ---------- Render Live State ----------

  function flashStroke() {
    const ring = $("stroke-ring");
    ring.classList.add("stroke-flash");
    setTimeout(() => ring.classList.remove("stroke-flash"), 190);
  }

  function renderSnapshot(snap, eventKind) {
    if (!snap) return;
    latestSnapshot = snap;
    const { s4, workout, opengym } = snap;

    // S4 pill
    const s4Dot = $("s4-dot");
    const s4Text = $("s4-status-text");
    const portLbl = $("s4-port-label");
    s4Dot.className = "dot " + (s4.connected ? "ok" : "err");
    if (s4.connected) {
      const ver = s4.firmware ? ` v${s4.firmware}` : "";
      s4Text.textContent = `${s4.model || "S4"}${ver} Connected`;
      portLbl.textContent = s4.port || "WaterRower S4";
    } else {
      s4Text.textContent = "S4 Disconnected";
      portLbl.textContent = s4.error || "Waiting for USB…";
    }

    // OpenGym pill
    const ogDot = $("og-dot");
    const ogText = $("og-status-text");
    ogDot.className = "dot " + (opengym.configured ? "ok" : "warn");
    ogText.textContent = opengym.configured
      ? (opengym.auto_sync ? "OpenGym Auto" : "OpenGym Ready")
      : "OpenGym Setup";

    // Session state & controls
    const active = workout.status === "active";
    $("session-badge").classList.toggle("active", active);
    $("stroke-ring").classList.toggle("active", active);
    $("btn-start").classList.toggle("hidden", active);
    $("btn-save").classList.toggle("hidden", !active);
    $("btn-discard").classList.toggle("hidden", !active);

    if (active) {
      if (workout.idle_for_s > 6) {
        $("session-state-text").textContent = `Paused · Auto-save in ${Math.ceil(workout.auto_finish_in_s)}s`;
      } else {
        $("session-state-text").textContent = "Recording Workout";
      }
      $("m-idle-note").textContent = `${workout.sample_count} samples recorded`;
    } else {
      $("session-state-text").textContent = s4.connected
        ? "Ready — Pull handle to start"
        : "Waiting for WaterRower S4…";
      $("m-idle-note").textContent = "Auto-detect active";
    }

    if (eventKind === "stroke_start") {
      flashStroke();
    }

    // Metrics
    $("m-split").textContent = fmtSplit(workout.split_500m_s);
    $("m-avg-split").textContent = fmtSplit(workout.avg_split_500m_s);
    $("m-distance").textContent = Math.round(workout.distance_m || 0).toLocaleString();
    $("m-speed").textContent = (workout.speed_mps || 0).toFixed(2);
    $("m-time").textContent = fmtDuration(workout.elapsed_s);
    $("m-watts").textContent = Math.round(workout.watts || 0);
    $("m-avg-watts").textContent = Math.round(workout.avg_watts || 0);
    $("m-spm").textContent = workout.stroke_rate || 0;
    $("m-avg-spm").textContent = Math.round(workout.avg_spm || 0);
    $("m-phase").textContent = s4.stroke_phase || "idle";
    $("m-strokes").textContent = (workout.strokes || 0).toLocaleString();
    const dps = workout.strokes > 0 ? (workout.distance_m / workout.strokes).toFixed(1) : "—";
    $("m-dist-per-stroke").textContent = `${dps} m/stroke`;
    $("m-kcal").textContent = Math.round(workout.calories_kcal || 0);
    $("m-hr").textContent = workout.heart_rate > 0 ? workout.heart_rate : "--";

    drawChart($("live-chart"), workout.chart || []);
  }

  // ---------- History ----------

  async function loadHistory() {
    try {
      const data = await api("/api/workouts");
      renderHistory(data.workouts || []);
    } catch (err) {
      console.error("Failed loading workouts", err);
    }
  }

  function renderHistory(workouts) {
    const list = $("history-list");
    const summary = $("history-summary");
    if (!workouts.length) {
      summary.textContent = "Saved locally as .fit & .tcx";
      list.innerHTML = `<div class="empty-state">No saved workouts yet. Pull the handle or click Start to record a row.</div>`;
      return;
    }

    const totalMeters = workouts.reduce((a, w) => a + (w.distance_m || 0), 0);
    summary.textContent = `${workouts.length} session${workouts.length === 1 ? "" : "s"} · ${(totalMeters / 1000).toFixed(1)} km total`;

    list.innerHTML = "";
    for (const w of workouts) {
      const row = document.createElement("div");
      row.className = "workout-row";

      const syncedBadge = w.opengym_synced
        ? `<span class="badge-synced" title="Synced to OpenGym (${w.opengym_workout_id})">✓ OpenGym</span>`
        : "";

      row.innerHTML = `
        <div class="w-main">
          <div class="w-title">${escapeHtml(w.name)} ${syncedBadge}</div>
          <div class="w-meta">${fmtDate(w.started_at)}${w.opengym_error && !w.opengym_synced ? ` · <span style="color:var(--amber)">Sync note: ${escapeHtml(w.opengym_error)}</span>` : ""}</div>
        </div>
        <div class="w-stats">
          <div class="w-stat"><small>Dist</small><span>${Math.round(w.distance_m).toLocaleString()} m</span></div>
          <div class="w-stat"><small>Time</small><span>${fmtDuration(w.duration_s)}</span></div>
          <div class="w-stat"><small>/500m</small><span>${fmtSplit(w.avg_split_500m_s)}</span></div>
          <div class="w-stat"><small>Power</small><span>${Math.round(w.avg_watts)} W</span></div>
          <div class="w-stat"><small>Rate</small><span>${Math.round(w.avg_spm)} spm</span></div>
        </div>
        <div class="w-actions">
          <button class="btn btn-outline btn-sm" data-act="detail">Details</button>
          <a class="btn btn-outline btn-sm" href="/api/workouts/${encodeURIComponent(w.id)}/fit" download>.fit</a>
          <a class="btn btn-outline btn-sm" href="/api/workouts/${encodeURIComponent(w.id)}/tcx" download>.tcx</a>
          ${!w.opengym_synced ? `<button class="btn btn-primary btn-sm" data-act="sync">Sync OpenGym</button>` : ""}
          <button class="btn btn-danger btn-sm" data-act="delete" title="Delete workout">×</button>
        </div>
      `;

      row.querySelector('[data-act="detail"]').addEventListener("click", () => openDetail(w.id));
      const syncBtn = row.querySelector('[data-act="sync"]');
      if (syncBtn) {
        syncBtn.addEventListener("click", () => syncWorkout(w.id, syncBtn));
      }
      row.querySelector('[data-act="delete"]').addEventListener("click", () => deleteWorkout(w.id, w.name));
      list.appendChild(row);
    }
  }

  function escapeHtml(s) {
    return String(s || "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  async function syncWorkout(id, btn) {
    if (btn) { btn.disabled = true; btn.textContent = "Syncing…"; }
    try {
      await api(`/api/workouts/${encodeURIComponent(id)}/sync-opengym`, { method: "POST" });
      showToast("Synced workout to OpenGym!");
      await loadHistory();
    } catch (err) {
      showToast(`OpenGym sync failed: ${err.message}`, true);
      if (btn) { btn.disabled = false; btn.textContent = "Sync OpenGym"; }
    }
  }

  async function deleteWorkout(id, name) {
    if (!confirm(`Delete "${name}" and its exported files?`)) return;
    try {
      await api(`/api/workouts/${encodeURIComponent(id)}`, { method: "DELETE" });
      showToast("Workout deleted.");
      await loadHistory();
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function openDetail(id) {
    try {
      const data = await api(`/api/workouts/${encodeURIComponent(id)}`);
      const w = data.workout;
      const samples = data.samples || [];
      $("detail-title").textContent = w.name;
      $("detail-date").textContent = `${fmtDate(w.started_at)} · ${w.strokes} strokes · ${Math.round(w.calories_kcal)} kcal`;

      $("detail-stats").innerHTML = `
        <div class="metric-box"><div class="metric-label">Distance</div><div class="metric-value">${Math.round(w.distance_m).toLocaleString()} <span class="unit">m</span></div></div>
        <div class="metric-box"><div class="metric-label">Duration</div><div class="metric-value">${fmtDuration(w.duration_s)}</div></div>
        <div class="metric-box"><div class="metric-label">Avg Split</div><div class="metric-value">${fmtSplit(w.avg_split_500m_s)}</div></div>
        <div class="metric-box"><div class="metric-label">Avg / Max W</div><div class="metric-value">${Math.round(w.avg_watts)} <span class="unit">/ ${Math.round(w.max_watts)}</span></div></div>
      `;

      $("detail-actions").innerHTML = `
        <a class="btn btn-outline" href="/api/workouts/${encodeURIComponent(w.id)}/fit" download>Download .FIT (Strava / Garmin)</a>
        <a class="btn btn-outline" href="/api/workouts/${encodeURIComponent(w.id)}/tcx" download>Download .TCX</a>
        ${!w.opengym_synced
          ? `<button class="btn btn-primary" id="detail-sync-btn">Sync to OpenGym</button>`
          : `<span class="badge-synced" style="padding:8px 12px">✓ Synced to OpenGym</span>`}
      `;
      const dSync = $("detail-sync-btn");
      if (dSync) {
        dSync.addEventListener("click", async () => {
          await syncWorkout(w.id, dSync);
          closeModal("detail-modal");
        });
      }

      latestDetailSamples = samples;
      openModal("detail-modal");
      requestAnimationFrame(() => drawChart($("detail-chart"), samples));
    } catch (err) {
      showToast(err.message, true);
    }
  }

  // ---------- Settings ----------

  async function openSettings() {
    try {
      const s = await api("/api/settings");
      $("set-opengym-url").value = s.opengym_url || "";
      $("set-opengym-token").value = "";
      $("set-opengym-token").placeholder = s.opengym_token_set
        ? `Saved (${s.opengym_token_hint}) — paste new token to replace`
        : "Paste token from OpenGym Settings → Integrations → API tokens";
      $("set-opengym-auto").checked = !!s.opengym_auto_sync;
      $("set-idle-sec").value = s.auto_finish_idle_sec || 120;
      $("set-min-meters").value = s.min_workout_meters || 50;
      $("set-serial-port").value = s.serial_port || "";
      $("test-opengym-result").textContent = "";
      $("test-opengym-result").className = "test-result";
      openModal("settings-modal");
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function saveSettings(ev) {
    ev.preventDefault();
    try {
      const payload = {
        opengym_url: $("set-opengym-url").value.trim(),
        opengym_auto_sync: $("set-opengym-auto").checked,
        auto_finish_idle_sec: parseInt($("set-idle-sec").value, 10) || 120,
        min_workout_meters: parseInt($("set-min-meters").value, 10) || 50,
        serial_port: $("set-serial-port").value.trim(),
      };
      const tok = $("set-opengym-token").value.trim();
      if (tok) payload.opengym_token = tok;

      await api("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
      showToast("Settings saved.");
      closeModal("settings-modal");
      const snap = await api("/api/status");
      renderSnapshot(snap);
    } catch (err) {
      showToast(err.message, true);
    }
  }

  async function testOpenGym() {
    const out = $("test-opengym-result");
    out.textContent = "Testing…";
    out.className = "test-result";
    try {
      const res = await api("/api/settings/test-opengym", {
        method: "POST",
        body: JSON.stringify({
          opengym_url: $("set-opengym-url").value.trim() || null,
          opengym_token: $("set-opengym-token").value.trim() || null,
        }),
      });
      if (res.ok) {
        out.textContent = res.warning
          ? `Connected (${res.user}), but: ${res.warning}`
          : `✓ Connected as ${res.user} (${res.mode})`;
        out.className = "test-result " + (res.warning ? "err" : "ok");
      } else {
        out.textContent = res.error || "Connection failed";
        out.className = "test-result err";
      }
    } catch (err) {
      out.textContent = err.message;
      out.className = "test-result err";
    }
  }

  // ---------- Modals ----------

  function openModal(id) { $(id).classList.remove("hidden"); }
  function closeModal(id) {
    $(id).classList.add("hidden");
    if (id === "detail-modal") latestDetailSamples = null;
  }

  document.addEventListener("click", (e) => {
    const target = e.target.closest("[data-close]");
    if (target) closeModal(target.getAttribute("data-close"));
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeModal("settings-modal");
      closeModal("detail-modal");
    }
  });

  // ---------- Controls ----------

  $("btn-start").addEventListener("click", async () => {
    try {
      const res = await api("/api/workout/start", { method: "POST" });
      renderSnapshot(res.snapshot);
      showToast("Workout started.");
    } catch (err) { showToast(err.message, true); }
  });

  $("btn-save").addEventListener("click", async () => {
    try {
      const res = await api("/api/workout/save", { method: "POST", body: JSON.stringify({}) });
      renderSnapshot(res.snapshot);
      showToast(`Saved "${res.workout.name}" (.fit & .tcx exported)`);
      await loadHistory();
    } catch (err) { showToast(err.message, true); }
  });

  $("btn-discard").addEventListener("click", async () => {
    if (!confirm("Discard the current active workout without saving?")) return;
    try {
      const res = await api("/api/workout/discard", { method: "POST" });
      renderSnapshot(res.snapshot);
      showToast("Active workout discarded.");
    } catch (err) { showToast(err.message, true); }
  });

  $("btn-reset").addEventListener("click", async () => {
    if (!confirm("Reset the WaterRower S4 monitor to zero? (Any active workout over the minimum distance will be saved first.)")) return;
    try {
      const res = await api("/api/s4/reset", { method: "POST" });
      renderSnapshot(res.snapshot);
      if (res.saved_workout) {
        showToast(`Saved "${res.saved_workout.name}" and reset S4.`);
        await loadHistory();
      } else {
        showToast("WaterRower S4 reset.");
      }
    } catch (err) { showToast(err.message, true); }
  });

  $("btn-refresh").addEventListener("click", loadHistory);
  $("btn-settings").addEventListener("click", openSettings);
  $("opengym-pill").addEventListener("click", openSettings);
  $("settings-form").addEventListener("submit", saveSettings);
  $("btn-test-opengym").addEventListener("click", testOpenGym);

  // ---------- Realtime Transport (WebSocket with SSE fallback) ----------

  function handleMessage(msg) {
    if (!msg) return;
    if (msg.data) renderSnapshot(msg.data, msg.event);
    if (msg.type === "workout_saved" && msg.workout) {
      showToast(`Workout saved: ${msg.workout.name}`);
      loadHistory();
    } else if (msg.type === "sync_updated") {
      loadHistory();
    }
  }

  function connectWS() {
    clearTimeout(wsRetryTimer);
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${location.host}/ws`;
    try {
      ws = new WebSocket(url);
    } catch {
      connectSSE();
      return;
    }

    let opened = false;
    ws.onopen = () => { opened = true; };
    ws.onmessage = (ev) => {
      try { handleMessage(JSON.parse(ev.data)); } catch {}
    };
    ws.onclose = () => {
      if (!opened && !sse) {
        connectSSE();
      } else {
        wsRetryTimer = setTimeout(connectWS, 2000);
      }
    };
    ws.onerror = () => {
      try { ws.close(); } catch {}
    };
  }

  function connectSSE() {
    if (sse) return;
    sse = new EventSource("/api/events");
    sse.onmessage = (ev) => {
      try { handleMessage(JSON.parse(ev.data)); } catch {}
    };
    sse.onerror = () => {
      sse.close();
      sse = null;
      wsRetryTimer = setTimeout(connectWS, 3000);
    };
  }

  if (typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver(() => redrawCharts());
    document.querySelectorAll(".chart-stage").forEach((el) => ro.observe(el));
  }
  window.addEventListener("resize", redrawCharts);
  window.addEventListener("orientationchange", () => setTimeout(redrawCharts, 120));

  // Boot
  api("/api/status").then((snap) => renderSnapshot(snap)).catch(() => {});
  loadHistory();
  connectWS();
})();
