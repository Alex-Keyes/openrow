(() => {
  const $ = (id) => document.getElementById(id);

  let latestSnapshot = null;
  let latestWorkouts = [];
  let latestDetailSamples = null;
  let activeTankLevelL = 18.0;
  let viewMode = "detailed";
  let wakeLock = null;
  let ws = null;
  let wsRetryTimer = null;
  let sse = null;
  let toastTimer = null;

  const STANDARD_TANK_L = 17.0;
  const BASE_POWER_COEFF = 2.80;
  const PRESET_TARGET_SPLITS = [110, 120, 135, 150, 165];

  function splitToWatts(splitSec, tankL = activeTankLevelL) {
    if (!splitSec || splitSec <= 0) return 0;
    const v = 500.0 / splitSec;
    const factor = (tankL > 0 ? tankL : 18.0) / STANDARD_TANK_L;
    return Math.round(BASE_POWER_COEFF * factor * v * v * v);
  }

  function getPresetTargets(tankL = activeTankLevelL) {
    return PRESET_TARGET_SPLITS.map((split) => ({
      split,
      label: `Target ${fmtSplit(split)} /500m (${splitToWatts(split, tankL)} W)`,
    }));
  }

  function fmtSplit(s) {
    if (!s || s <= 0 || s > 3600) return "--:--";
    const mins = Math.floor(s / 60);
    const secs = (s - mins * 60).toFixed(1).padStart(4, "0");
    return `${mins}:${secs}`;
  }

  function fmtSplitShort(s) {
    if (!s || s <= 0 || s > 7200) return "--:--";
    const total = Math.round(s);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const sec = total % 60;
    if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
    return `${m}:${String(sec).padStart(2, "0")}`;
  }

  function fmtDuration(sec) {
    const total = Math.max(0, Math.round(sec || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function fmtRatio(r) {
    if (!r || r <= 0) return "--";
    return `1:${Number(r).toFixed(1)}`;
  }

  function fmtSec(s) {
    if (!s || s <= 0) return "--";
    return `${Number(s).toFixed(2)}s`;
  }

  function fmtDeltaMeters(m) {
    if (m === null || m === undefined || !Number.isFinite(Number(m))) return "--";
    const val = Number(m);
    const sign = val > 0.05 ? "+" : val < -0.05 ? "-" : "";
    return `${sign}${Math.abs(val).toFixed(1)} m`;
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

  function escapeHtml(s) {
    return String(s || "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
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

  // ---------- DPR-Safe Canvas Helper ----------

  function prepareCanvas(canvas) {
    if (!canvas) return null;
    const host = canvas.parentElement || canvas;
    const rect = host.getBoundingClientRect();
    const w = Math.floor(rect.width);
    const h = Math.floor(rect.height);
    if (w <= 0 || h <= 0) return null;

    const dpr = Math.min(window.devicePixelRatio || 1, 3);
    const pixelW = Math.max(1, Math.round(w * dpr));
    const pixelH = Math.max(1, Math.round(h * dpr));
    if (canvas.width !== pixelW || canvas.height !== pixelH) {
      canvas.width = pixelW;
      canvas.height = pixelH;
    }

    const ctx = canvas.getContext("2d");
    if (!ctx) return null;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    return { ctx, w, h };
  }

  // ---------- Live & Detail Canvas Chart (with optional Ghost Reference Line) ----------

  function drawChart(canvas, pts, ghostRef = null) {
    const prep = prepareCanvas(canvas);
    if (!prep) return;
    const { ctx, w, h } = prep;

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
    let hasGhostSeries = false;
    for (let i = 0; i < pts.length; i++) {
      const pw = Math.max(0, Number(pts[i].w ?? pts[i].watts ?? 0) || 0);
      const pr = Math.max(0, Number(pts[i].r ?? pts[i].stroke_rate ?? 0) || 0);
      const pgw = Number(pts[i].gw ?? 0) || 0;
      if (pw > rawMaxW) rawMaxW = pw;
      if (pr > rawMaxR) rawMaxR = pr;
      if (pgw > 0) {
        hasGhostSeries = true;
        if (pgw > rawMaxW) rawMaxW = pgw;
      }
    }
    const ghostFlatW = ghostRef && ghostRef.active && ghostRef.avg_watts > 0 ? Number(ghostRef.avg_watts) : 0;
    if (!hasGhostSeries && ghostFlatW > rawMaxW) {
      rawMaxW = ghostFlatW;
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

    // Ghost reference line (dashed lavender)
    if (hasGhostSeries) {
      ctx.save();
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < pts.length; i++) {
        const val = Number(pts[i].gw ?? 0) || 0;
        if (val <= 0) continue;
        const x = padX + (i / (pts.length - 1)) * plotW;
        const y = padTop + plotH - (val / maxW) * plotH;
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = "rgba(167, 139, 250, 0.9)";
      ctx.lineWidth = 1.6;
      ctx.stroke();
      ctx.restore();
    } else if (ghostFlatW > 0) {
      ctx.save();
      ctx.setLineDash([5, 4]);
      const gy = padTop + plotH - (ghostFlatW / maxW) * plotH;
      ctx.beginPath();
      ctx.moveTo(padX, gy);
      ctx.lineTo(padX + plotW, gy);
      ctx.strokeStyle = "rgba(167, 139, 250, 0.85)";
      ctx.lineWidth = 1.5;
      ctx.stroke();
      ctx.restore();
    }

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

  // ---------- Per-Stroke Flywheel Pulse Sparkline ----------

  function drawStrokeCurve(canvas, curve) {
    const prep = prepareCanvas(canvas);
    if (!prep) return;
    const { ctx, w, h } = prep;

    const padX = 6;
    const padTop = 18;
    const padBottom = 16;
    const plotW = Math.max(1, w - padX * 2);
    const plotH = Math.max(1, h - padTop - padBottom);

    // Subtle baseline grid
    ctx.strokeStyle = "rgba(142, 161, 184, 0.12)";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 2; i++) {
      const y = Math.round(padTop + (plotH / 2) * i) + 0.5;
      ctx.beginPath();
      ctx.moveTo(padX, y);
      ctx.lineTo(w - padX, y);
      ctx.stroke();
    }

    const pts = curve && Array.isArray(curve.points) ? curve.points : [];
    if (pts.length < 3) {
      ctx.fillStyle = "rgba(142, 161, 184, 0.55)";
      ctx.font = "11px system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("Take a stroke to plot flywheel pulse curve", w / 2, h / 2 + 4, w - 16);
      return;
    }

    const maxT = Math.max(pts[pts.length - 1].t || 1, 200);
    const maxV = Math.max(curve.peak_pps || 40, 40) * 1.12;
    const seMs = Number(curve.se_ms || 0);

    const xOf = (t) => padX + (Math.min(maxT, Math.max(0, t)) / maxT) * plotW;
    const yOf = (v) => padTop + plotH - (Math.max(0, v) / maxV) * plotH;

    // Drive highlight fill (up to SE or points with d=1)
    const drivePts = pts.filter((p) => (seMs > 0 ? p.t <= seMs + 30 : p.d === 1));
    if (drivePts.length >= 2) {
      ctx.beginPath();
      drivePts.forEach((p, i) => {
        const x = xOf(p.t);
        const y = yOf(p.v);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.lineTo(xOf(drivePts[drivePts.length - 1].t), padTop + plotH);
      ctx.lineTo(xOf(drivePts[0].t), padTop + plotH);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, padTop, 0, padTop + plotH);
      grad.addColorStop(0, "rgba(34, 211, 238, 0.42)");
      grad.addColorStop(1, "rgba(34, 211, 238, 0.04)");
      ctx.fillStyle = grad;
      ctx.fill();
    }

    // Full pulse curve stroke
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.beginPath();
    pts.forEach((p, i) => {
      const x = xOf(p.t);
      const y = yOf(p.v);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#22d3ee";
    ctx.lineWidth = 2;
    ctx.stroke();

    // SE (drive finish) vertical marker
    if (seMs > 0 && seMs < maxT) {
      const seX = Math.round(xOf(seMs)) + 0.5;
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(seX, padTop);
      ctx.lineTo(seX, padTop + plotH);
      ctx.strokeStyle = "rgba(52, 211, 153, 0.85)";
      ctx.lineWidth = 1.2;
      ctx.stroke();
      ctx.restore();

      ctx.font = "10px ui-monospace, monospace";
      ctx.fillStyle = "rgba(52, 211, 153, 0.9)";
      ctx.textAlign = seX > w * 0.72 ? "right" : "left";
      ctx.fillText(`SE ${(seMs / 1000).toFixed(2)}s`, seX + (seX > w * 0.72 ? -4 : 4), padTop + 10);
    }

    // Top-left peak & bottom duration labels
    ctx.font = "10px ui-monospace, monospace";
    ctx.fillStyle = "rgba(34, 211, 238, 0.85)";
    ctx.textAlign = "left";
    ctx.fillText(`Peak ${Math.round(curve.peak_pps || 0)} p/s`, padX, 12);

    ctx.fillStyle = "rgba(142, 161, 184, 0.65)";
    ctx.textAlign = "left";
    ctx.fillText("SS 0.0s", padX, h - 3);
    ctx.textAlign = "right";
    ctx.fillText(`${(maxT / 1000).toFixed(2)}s`, w - padX, h - 3);
  }

  function redrawCharts() {
    if (viewMode === "rower") return;
    if (latestSnapshot) {
      const w = latestSnapshot.workout;
      drawChart($("live-chart"), w.chart || [], w.ghost);
      drawStrokeCurve($("stroke-chart"), w.stroke_curve);
    }
    if (latestDetailSamples && !$("detail-modal").classList.contains("hidden")) {
      drawChart($("detail-chart"), latestDetailSamples);
    }
  }

  // ---------- View Mode ("On the Rower" vs "Detailed") ----------

  async function syncWakeLock(wantLock) {
    if (!("wakeLock" in navigator) || !navigator.wakeLock) return;
    try {
      if (wantLock && !wakeLock && document.visibilityState === "visible") {
        wakeLock = await navigator.wakeLock.request("screen");
        wakeLock.addEventListener("release", () => { wakeLock = null; });
      } else if (!wantLock && wakeLock) {
        const wl = wakeLock;
        wakeLock = null;
        await wl.release();
      }
    } catch {
      // Ignore if unsupported or denied on non-HTTPS origins
    }
  }

  function applyViewMode(mode, persist = true) {
    const next = mode === "rower" ? "rower" : "detailed";
    viewMode = next;
    const isRower = next === "rower";

    document.body.classList.toggle("view-rower", isRower);
    $("rower-view").classList.toggle("hidden", !isRower);
    $("detailed-view").classList.toggle("hidden", isRower);

    const btnRower = $("btn-view-rower");
    const btnDetailed = $("btn-view-detailed");
    if (btnRower && btnDetailed) {
      btnRower.classList.toggle("active", isRower);
      btnRower.setAttribute("aria-pressed", isRower ? "true" : "false");
      btnDetailed.classList.toggle("active", !isRower);
      btnDetailed.setAttribute("aria-pressed", !isRower ? "true" : "false");
    }

    if (persist) {
      try { localStorage.setItem("openrow_view_mode", next); } catch {}
    }

    syncWakeLock(isRower);

    if (!isRower) {
      requestAnimationFrame(() => redrawCharts());
    }
  }

  document.querySelectorAll(".view-toggle-btn").forEach((btn) => {
    btn.addEventListener("click", () => applyViewMode(btn.dataset.view, true));
  });
  $("rv-btn-detailed").addEventListener("click", () => applyViewMode("detailed", true));

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && viewMode === "rower") {
      syncWakeLock(true);
    }
  });

  const initialViewMode = (() => {
    try {
      const q = new URLSearchParams(location.search).get("view");
      if (q === "rower" || q === "detailed") return q;
    } catch {}
    try { return localStorage.getItem("openrow_view_mode"); } catch { return null; }
  })();
  if (initialViewMode === "rower" || initialViewMode === "detailed") {
    applyViewMode(initialViewMode, false);
  }

  // ---------- Tabs & Hardware Drawer ----------

  function selectTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("hidden", panel.id !== `tab-${tabName}`);
    });
    try { localStorage.setItem("openrow_active_tab", tabName); } catch {}
    requestAnimationFrame(redrawCharts);
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => selectTab(btn.dataset.tab));
  });

  const savedTab = (() => {
    try { return localStorage.getItem("openrow_active_tab"); } catch { return null; }
  })();
  if (savedTab && $(`tab-${savedTab}`)) {
    selectTab(savedTab);
  }

  function toggleHwDrawer(forceState) {
    const drawer = $("hw-drawer");
    const pill = $("s4-pill");
    const open = typeof forceState === "boolean" ? forceState : drawer.classList.contains("hidden");
    drawer.classList.toggle("hidden", !open);
    pill.setAttribute("aria-expanded", open ? "true" : "false");
  }
  $("s4-pill").addEventListener("click", () => toggleHwDrawer());
  $("btn-close-hw").addEventListener("click", () => toggleHwDrawer(false));
  $("ghost-tile").addEventListener("click", () => selectTab("ghost"));

  // ---------- Render Splits Table ----------

  function renderSplitsRows(tbody, splits) {
    if (!splits || !splits.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="table-empty">500m splits populate live as you row.</td></tr>`;
      return;
    }

    const completed = splits.filter((s) => !s.in_progress && s.pace_500m_s > 0);
    const bestPace = completed.length > 1
      ? Math.min(...completed.map((s) => s.pace_500m_s))
      : null;

    tbody.innerHTML = splits.map((sp) => {
      const isLive = Boolean(sp.in_progress);
      const isBest = !isLive && bestPace !== null && sp.pace_500m_s === bestPace;
      const cls = isLive ? "split-live" : (isBest ? "split-best" : "");
      const distLabel = isLive
        ? `${Math.round(sp.distance_m)} / 500m`
        : `${Math.round(sp.end_m)}m`;
      const liveBadge = isLive ? `<span class="live-chip">Live</span>` : "";
      return `
        <tr class="${cls}">
          <td>${sp.split_num}${liveBadge}</td>
          <td>${distLabel}</td>
          <td>${fmtSplit(sp.pace_500m_s)}</td>
          <td>${Math.round(sp.avg_watts || 0)} W</td>
          <td>${sp.avg_spm > 0 ? Math.round(sp.avg_spm) : "--"}</td>
          <td>${sp.strokes || 0}</td>
        </tr>
      `;
    }).join("");
  }

  // ---------- Ghost Pacer Selector ----------

  function populateGhostSelector(workouts, currentMode) {
    const sel = $("ghost-select");
    if (!sel) return;
    const prevVal = currentMode || sel.value || "auto";

    let html = `
      <option value="auto">Auto PB (Fastest Saved Pace)</option>
      <option value="off">Off</option>
    `;

    if (workouts && workouts.length) {
      html += `<optgroup label="Saved Workouts">`;
      for (const w of workouts) {
        const lbl = `${w.name} — ${Math.round(w.distance_m).toLocaleString()}m · ${fmtSplit(w.avg_split_500m_s)}/500m`;
        html += `<option value="${escapeHtml(w.id)}">${escapeHtml(lbl)}</option>`;
      }
      html += `</optgroup>`;
    }

    html += `<optgroup label="Virtual Target Pace">`;
    for (const t of getPresetTargets(activeTankLevelL)) {
      html += `<option value="target:${t.split}">${escapeHtml(t.label)}</option>`;
    }
    html += `</optgroup>`;

    sel.innerHTML = html;
    if ([...sel.options].some((o) => o.value === prevVal)) {
      sel.value = prevVal;
    } else {
      sel.value = "auto";
    }
  }

  async function setGhostMode(mode) {
    try {
      const res = await api("/api/ghost", {
        method: "PUT",
        body: JSON.stringify({ mode }),
      });
      if (res.snapshot) renderSnapshot(res.snapshot);
      const lbl = res.ghost && res.ghost.label ? res.ghost.label : mode;
      showToast(`Ghost pacer: ${lbl}`);
    } catch (err) {
      showToast(`Ghost pacer error: ${err.message}`, true);
    }
  }

  $("ghost-select").addEventListener("change", (e) => {
    setGhostMode(e.target.value);
  });

  // ---------- Render Live State ----------

  function flashStroke() {
    const ring = $("stroke-ring");
    if (ring) {
      ring.classList.add("stroke-flash");
      setTimeout(() => ring.classList.remove("stroke-flash"), 190);
    }
    const rvRing = $("rv-stroke-ring");
    const rvSplitCard = $("rv-split-card");
    if (rvRing) {
      rvRing.classList.add("stroke-flash");
      setTimeout(() => rvRing.classList.remove("stroke-flash"), 190);
    }
    if (rvSplitCard) {
      rvSplitCard.classList.add("stroke-flash");
      setTimeout(() => rvSplitCard.classList.remove("stroke-flash"), 220);
    }
  }

  function renderRowerView(s4, workout, proj, ghost, dpsVal) {
    const active = workout.status === "active";
    const rvRing = $("rv-stroke-ring");
    const rvState = $("rv-state-text");
    rvRing.classList.toggle("active", active);
    rvState.className = "rv-state";

    if (!s4.connected) {
      rvState.textContent = "S4 OFFLINE";
      rvState.classList.add("offline");
    } else if (active) {
      rvState.classList.add("active");
      rvState.textContent = workout.idle_for_s > 6
        ? `PAUSED · SAVE ${Math.ceil(workout.auto_finish_in_s)}S`
        : "LIVE";
    } else {
      rvState.textContent = "READY";
    }

    const calL = Number(s4.configured_tank_volume_l || activeTankLevelL || 18.0);
    const calLabel = Number.isInteger(calL) ? `${calL}L` : `${calL.toFixed(1)}L`;
    $("rv-tank-badge").textContent = calLabel;

    $("rv-btn-start").classList.toggle("hidden", active);
    $("rv-btn-save").classList.toggle("hidden", !active);

    // Hero & quad metrics
    $("rv-split").textContent = fmtSplit(workout.split_500m_s);
    $("rv-avg-split").textContent = fmtSplit(workout.avg_split_500m_s);
    $("rv-watts").textContent = Math.round(workout.watts || 0);
    $("rv-avg-watts").textContent = Math.round(workout.avg_watts || 0);
    $("rv-spm").textContent = workout.stroke_rate || 0;
    $("rv-avg-spm").textContent = Math.round(workout.avg_spm || 0);
    const phase = (s4.stroke_phase || "idle").toUpperCase();
    $("rv-phase").textContent = phase;
    $("rv-distance").textContent = Math.round(workout.distance_m || 0).toLocaleString();
    $("rv-dps").textContent = dpsVal !== "—" ? dpsVal : "--";
    $("rv-time").textContent = fmtDuration(workout.elapsed_s);

    if (active && !proj.completed_2k && proj.eta_2k_avg_s > 0) {
      $("rv-time-sub").textContent = `2K ETA ${fmtSplitShort(proj.eta_2k_avg_s)}`;
    } else if (active && !proj.completed_5k && proj.eta_5k_avg_s > 0) {
      $("rv-time-sub").textContent = `5K ETA ${fmtSplitShort(proj.eta_5k_avg_s)}`;
    } else {
      $("rv-time-sub").textContent = active ? `${Math.round(workout.calories_kcal || 0)} KCAL` : "AUTO-DETECT";
    }

    // Compact bottom strip: Drive:Recovery, HR, Ghost delta, Strokes
    $("rv-ratio").textContent = fmtRatio(workout.drive_recovery_ratio);
    $("rv-ratio-times").textContent = workout.drive_time_s > 0 && workout.recovery_time_s > 0
      ? `${workout.drive_time_s.toFixed(2)}/${workout.recovery_time_s.toFixed(2)}s`
      : "";

    const rvHr = $("rv-hr");
    if (workout.heart_rate > 0) {
      rvHr.textContent = String(workout.heart_rate);
      rvHr.classList.add("hr-live");
    } else {
      rvHr.textContent = "--";
      rvHr.classList.remove("hr-live");
    }

    const ghostStrip = $("rv-strip-ghost");
    const rvGhost = $("rv-ghost");
    rvGhost.className = "rv-strip-v";
    if (ghost && ghost.active) {
      ghostStrip.classList.remove("hidden");
      if (active) {
        rvGhost.textContent = fmtDeltaMeters(ghost.delta_m);
        rvGhost.classList.add(ghost.delta_m > 0.5 ? "delta-ahead" : (ghost.delta_m < -0.5 ? "delta-behind" : "delta-even"));
        const ds = Number(ghost.delta_s || 0);
        $("rv-ghost-sub").textContent = `${ds >= 0 ? "+" : "-"}${Math.abs(ds).toFixed(1)}s`;
      } else {
        rvGhost.textContent = fmtSplit(ghost.avg_split_500m_s);
        rvGhost.classList.add("delta-even");
        $("rv-ghost-sub").textContent = "target";
      }
    } else {
      ghostStrip.classList.add("hidden");
    }

    $("rv-strokes").textContent = (workout.strokes || 0).toLocaleString();
  }

  function renderSnapshot(snap, eventKind) {
    if (!snap) return;
    latestSnapshot = snap;
    const { s4, workout, opengym } = snap;
    const proj = workout.projections || {};
    const ghost = workout.ghost || {};

    const nextTankL = Number(s4.configured_tank_volume_l || 18.0);
    if (nextTankL > 0 && Math.abs(nextTankL - activeTankLevelL) > 0.01) {
      activeTankLevelL = nextTankL;
      populateGhostSelector(latestWorkouts, ghost.mode || null);
    }

    // S4 pill & header hardware summary
    const s4Dot = $("s4-dot");
    const s4Text = $("s4-status-text");
    const portLbl = $("s4-port-label");
    s4Dot.className = "dot " + (s4.connected ? (s4.battery_low ? "warn" : "ok") : "err");
    if (s4.connected) {
      const ver = s4.firmware ? ` v${s4.firmware}` : "";
      s4Text.textContent = `${s4.model || "S4"}${ver}`;
      const hwBits = [];
      const shownTank = s4.configured_tank_volume_l || s4.tank_volume_l;
      if (shownTank > 0) hwBits.push(`${Number(shownTank).toFixed(1)}L tank`);
      if (s4.battery_status && s4.battery_status !== "Unknown") {
        hwBits.push(s4.battery_low ? "Bat LOW" : "Bat OK");
      }
      if (!hwBits.length) hwBits.push(s4.port || "WaterRower S4");
      portLbl.textContent = hwBits.join(" · ");
    } else {
      s4Text.textContent = "S4 Disconnected";
      portLbl.textContent = s4.error || "Waiting for USB…";
    }

    // S4 Hardware Drawer
    $("hw-firmware").textContent = s4.connected ? (s4.firmware ? `v${s4.firmware}` : "Connected") : "Offline";
    $("hw-model").textContent = `WaterRower ${s4.model || "S4"}${s4.s4_workout_mode ? ` · ${s4.s4_workout_mode}` : ""}`;
    const calL = Number(s4.configured_tank_volume_l || 18.0);
    const calFactor = Number(s4.watt_calibration_factor || (calL / STANDARD_TANK_L));
    $("hw-tank").textContent = `${calL.toFixed(1)} L`;
    const s4RegTxt = s4.tank_volume_l > 0 ? `S4 0x0A9: ${s4.tank_volume_l.toFixed(1)}L` : "S4 0x0A9: --";
    $("hw-tank-sub").textContent = `${s4RegTxt} · ${calFactor.toFixed(3)}× vs 17L`;
    const batEl = $("hw-battery");
    batEl.className = "hw-val";
    if (!s4.connected) {
      batEl.textContent = "--";
      $("hw-battery-sub").textContent = "Connect S4 over USB";
    } else if (s4.battery_low === true) {
      batEl.textContent = "LOW";
      batEl.classList.add("err");
      $("hw-battery-sub").textContent = "Replace 4×AA batteries (0x049)";
    } else if (s4.battery_low === false) {
      batEl.textContent = "OK (4×AA)";
      batEl.classList.add("ok");
      $("hw-battery-sub").textContent = "S4 low-bat flag clear (0x049)";
    } else {
      batEl.textContent = "Reading…";
      $("hw-battery-sub").textContent = "S4 flag 0x049";
    }
    $("hw-odometer").textContent = s4.odometer_m > 0 ? `${(s4.odometer_m / 1000).toFixed(1)} km` : (s4.s4_workout_mode || "Standard");
    $("hw-port").textContent = s4.port || s4.error || "Not detected";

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
      if (!proj.completed_2k && proj.eta_2k_avg_s > 0) {
        $("m-idle-note").textContent = `2k ETA ${fmtSplitShort(proj.eta_2k_avg_s)} · 5k ${fmtSplitShort(proj.eta_5k_avg_s)}`;
      } else if (!proj.completed_5k && proj.eta_5k_avg_s > 0) {
        $("m-idle-note").textContent = `5k ETA ${fmtSplitShort(proj.eta_5k_avg_s)} · ${workout.sample_count}s`;
      } else {
        $("m-idle-note").textContent = `${workout.sample_count} samples recorded`;
      }
    } else {
      $("session-state-text").textContent = s4.connected
        ? "Ready — Pull handle to start"
        : "Waiting for WaterRower S4…";
      $("m-idle-note").textContent = "Auto-detect active";
    }

    if (eventKind === "stroke_start") {
      flashStroke();
    }

    // Hero metrics
    $("m-split").textContent = fmtSplit(workout.split_500m_s);
    $("m-avg-split").textContent = fmtSplit(workout.avg_split_500m_s);
    $("m-hero-2k").textContent = fmtSplitShort(workout.split_2000m_s);
    $("m-distance").textContent = Math.round(workout.distance_m || 0).toLocaleString();
    $("m-speed").textContent = (workout.speed_mps || 0).toFixed(2);
    const dpsVal = workout.dist_per_stroke_m > 0
      ? workout.dist_per_stroke_m.toFixed(1)
      : (workout.strokes > 0 ? (workout.distance_m / workout.strokes).toFixed(1) : "—");
    $("m-hero-dps").textContent = dpsVal;
    $("m-time").textContent = fmtDuration(workout.elapsed_s);

    // 8 Simultaneous S4 metric tiles
    $("m-watts").textContent = Math.round(workout.watts || 0);
    $("m-avg-watts").textContent = Math.round(workout.avg_watts || 0);
    $("m-spm").textContent = workout.stroke_rate || 0;
    $("m-avg-spm").textContent = Math.round(workout.avg_spm || 0);
    const phaseEl = $("m-phase");
    const phase = s4.stroke_phase || "idle";
    phaseEl.textContent = phase;
    phaseEl.className = `phase-tag ${phase}`;

    $("m-ratio").textContent = fmtRatio(workout.drive_recovery_ratio);
    $("m-drive-s").textContent = fmtSec(workout.drive_time_s);
    $("m-rec-s").textContent = fmtSec(workout.recovery_time_s);

    $("m-strokes").textContent = (workout.strokes || 0).toLocaleString();
    const lastDpsNote = workout.last_stroke_distance_m > 0
      ? `${dpsVal} m/str · last ${workout.last_stroke_distance_m.toFixed(1)}`
      : `${dpsVal} m/stroke`;
    $("m-dist-per-stroke").textContent = lastDpsNote;

    $("m-kcal").textContent = Math.round(workout.calories_kcal || 0);
    $("m-kcal-hr").textContent = Math.round(workout.kcal_per_hr || 0).toLocaleString();

    $("m-split-2k").textContent = fmtSplitShort(workout.split_2000m_s);
    $("m-avg-split-2k").textContent = fmtSplitShort(workout.avg_split_2000m_s);

    $("m-hr").textContent = workout.heart_rate > 0 ? workout.heart_rate : "--";

    // Ghost tile + legend + Ghost tab
    const ghostTileVal = $("m-ghost-delta");
    ghostTileVal.className = "metric-value";
    $("leg-ghost").classList.toggle("hidden", !ghost.active);
    if (ghost.active && active) {
      ghostTileVal.textContent = fmtDeltaMeters(ghost.delta_m);
      ghostTileVal.classList.add(ghost.delta_m > 0.5 ? "delta-ahead" : (ghost.delta_m < -0.5 ? "delta-behind" : "delta-even"));
      $("m-ghost-label").textContent = ghost.label || "Ghost";
    } else if (ghost.active) {
      ghostTileVal.textContent = fmtSplit(ghost.avg_split_500m_s);
      ghostTileVal.classList.add("delta-even");
      $("m-ghost-label").textContent = ghost.label || "Ghost ready";
    } else {
      ghostTileVal.textContent = ghost.mode === "off" ? "Off" : "--";
      $("m-ghost-label").textContent = ghost.label || "Select ghost";
    }

    // Tab 1: Stroke Mechanics
    const drv = Number(workout.drive_time_s || 0);
    const rec = Number(workout.recovery_time_s || 0);
    const totalCycle = drv + rec;
    const drivePct = totalCycle > 0 ? Math.max(12, Math.min(80, (drv / totalCycle) * 100)) : 33;
    $("ratio-bar-drive").style.width = `${drivePct.toFixed(1)}%`;
    $("ratio-bar-rec").style.width = `${(100 - drivePct).toFixed(1)}%`;
    $("mech-drive").textContent = fmtSec(drv);
    $("mech-rec").textContent = fmtSec(rec);
    $("mech-ratio").textContent = fmtRatio(workout.drive_recovery_ratio);
    $("mech-last-dps").textContent = workout.last_stroke_distance_m > 0 ? `${workout.last_stroke_distance_m.toFixed(1)} m` : "--";
    $("mech-avg-dps").textContent = dpsVal !== "—" ? `${dpsVal} m` : "--";
    $("mech-total-strokes").textContent = (workout.strokes || 0).toLocaleString();
    $("mech-source").textContent = workout.drive_recovery_source === "ss_se"
      ? "SS/SE live events"
      : (workout.drive_recovery_source === "s4_avg" ? "S4 avg timer" : "Waiting for stroke");
    const curve = workout.stroke_curve;
    $("curve-meta").textContent = curve && curve.peak_pps
      ? `Peak ${Math.round(curve.peak_pps)} p/s · ${(curve.total_ms / 1000).toFixed(2)}s`
      : "P pulses (25ms)";

    // Tab 2: 500m Splits & Projected Finish Times
    $("eta-2k-rem").textContent = proj.completed_2k ? "Completed ✓" : `${Math.round(proj.rem_2k_m || 2000).toLocaleString()} m left`;
    $("eta-2k-avg").textContent = proj.completed_2k ? "Done" : fmtSplitShort(proj.eta_2k_avg_s);
    $("eta-2k-cur").textContent = proj.completed_2k ? "Done" : fmtSplitShort(proj.eta_2k_cur_s);
    $("eta-5k-rem").textContent = proj.completed_5k ? "Completed ✓" : `${Math.round(proj.rem_5k_m || 5000).toLocaleString()} m left`;
    $("eta-5k-avg").textContent = proj.completed_5k ? "Done" : fmtSplitShort(proj.eta_5k_avg_s);
    $("eta-5k-cur").textContent = proj.completed_5k ? "Done" : fmtSplitShort(proj.eta_5k_cur_s);
    renderSplitsRows($("live-splits-body"), workout.splits_500m || []);

    // Tab 3: Ghost Pacer panel
    const sel = $("ghost-select");
    if (ghost.mode && sel && [...sel.options].some((o) => o.value === ghost.mode)) {
      sel.value = ghost.mode;
    }
    const gBig = $("ghost-delta-big");
    gBig.className = "ghost-big";
    if (!ghost.active) {
      gBig.textContent = ghost.mode === "off" ? "Pacer Off" : "No Saved PB Yet";
      $("ghost-delta-sub").textContent = ghost.mode === "off"
        ? "Select a workout or virtual target pace above"
        : "Finish a workout to set your PB, or choose a Virtual Target Pace above";
      $("ghost-marker").style.left = "50%";
      $("ghost-name").textContent = ghost.label || "--";
      $("ghost-split").textContent = "--:--";
      $("ghost-watts").textContent = "--";
      $("ghost-dist").textContent = "--";
    } else {
      const dm = Number(ghost.delta_m || 0);
      const ds = Number(ghost.delta_s || 0);
      if (active) {
        const statusWord = dm > 0.5 ? "ahead" : (dm < -0.5 ? "behind" : "even");
        gBig.textContent = `${fmtDeltaMeters(dm)} ${statusWord}`;
        gBig.classList.add(dm > 0.5 ? "delta-ahead" : (dm < -0.5 ? "delta-behind" : "delta-even"));
        const timeDelta = `${ds >= 0 ? "+" : "-"}${Math.abs(ds).toFixed(1)}s`;
        $("ghost-delta-sub").textContent = `${timeDelta} · ${ghost.extrapolated ? "extrapolated at ghost avg pace" : "live synced to ghost curve"}`;
        const clamped = Math.max(-100, Math.min(100, dm));
        $("ghost-marker").style.left = `${(50 + (clamped / 100) * 46).toFixed(1)}%`;
      } else {
        gBig.textContent = `${fmtSplit(ghost.avg_split_500m_s)} /500m`;
        gBig.classList.add("delta-even");
        $("ghost-delta-sub").textContent = "Pull the handle to race against this ghost";
        $("ghost-marker").style.left = "50%";
      }
      $("ghost-name").textContent = ghost.label || "--";
      $("ghost-split").textContent = fmtSplit(ghost.avg_split_500m_s);
      $("ghost-watts").textContent = ghost.avg_watts > 0 ? `${Math.round(ghost.avg_watts)} W` : "--";
      $("ghost-dist").textContent = active ? `${Math.round(ghost.distance_m || 0).toLocaleString()} m` : (ghost.workout_distance_m ? `${Math.round(ghost.workout_distance_m).toLocaleString()} m` : "Target");
    }

    renderRowerView(s4, workout, proj, ghost, dpsVal);

    if (viewMode !== "rower") {
      drawChart($("live-chart"), workout.chart || [], ghost);
      drawStrokeCurve($("stroke-chart"), curve);
    }
  }

  // ---------- History ----------

  async function loadHistory() {
    try {
      const data = await api("/api/workouts");
      latestWorkouts = data.workouts || [];
      renderHistory(latestWorkouts);
      const currentMode = latestSnapshot && latestSnapshot.workout && latestSnapshot.workout.ghost
        ? latestSnapshot.workout.ghost.mode
        : null;
      populateGhostSelector(latestWorkouts, currentMode);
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
          <div class="w-meta">${fmtDate(w.started_at)}${w.avg_ratio > 0 ? ` · ${fmtRatio(w.avg_ratio)}` : ""}${w.opengym_error && !w.opengym_synced ? ` · <span style="color:var(--amber)">Sync note: ${escapeHtml(w.opengym_error)}</span>` : ""}</div>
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
          <button class="btn btn-outline btn-sm" data-act="ghost" title="Race against this workout as your Ghost Pacer">Ghost</button>
          <a class="btn btn-outline btn-sm" href="/api/workouts/${encodeURIComponent(w.id)}/fit" download>.fit</a>
          <a class="btn btn-outline btn-sm" href="/api/workouts/${encodeURIComponent(w.id)}/tcx" download>.tcx</a>
          ${!w.opengym_synced ? `<button class="btn btn-primary btn-sm" data-act="sync">Sync OpenGym</button>` : ""}
          <button class="btn btn-danger btn-sm" data-act="delete" title="Delete workout">×</button>
        </div>
      `;

      row.querySelector('[data-act="detail"]').addEventListener("click", () => openDetail(w.id));
      row.querySelector('[data-act="ghost"]').addEventListener("click", async () => {
        await setGhostMode(w.id);
        selectTab("ghost");
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
      const syncBtn = row.querySelector('[data-act="sync"]');
      if (syncBtn) {
        syncBtn.addEventListener("click", () => syncWorkout(w.id, syncBtn));
      }
      row.querySelector('[data-act="delete"]').addEventListener("click", () => deleteWorkout(w.id, w.name));
      list.appendChild(row);
    }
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
      const splits = data.splits_500m || [];
      $("detail-title").textContent = w.name;
      const dps = w.strokes > 0 ? `${(w.distance_m / w.strokes).toFixed(1)} m/stroke` : "";
      const ratioTxt = w.avg_ratio > 0 ? ` · ${fmtRatio(w.avg_ratio)}` : "";
      $("detail-date").textContent = `${fmtDate(w.started_at)} · ${w.strokes} strokes${dps ? ` (${dps})` : ""} · ${Math.round(w.calories_kcal)} kcal${ratioTxt}`;

      $("detail-stats").innerHTML = `
        <div class="metric-box"><div class="metric-label">Distance</div><div class="metric-value">${Math.round(w.distance_m).toLocaleString()} <span class="unit">m</span></div></div>
        <div class="metric-box"><div class="metric-label">Duration</div><div class="metric-value">${fmtDuration(w.duration_s)}</div></div>
        <div class="metric-box"><div class="metric-label">Avg Split</div><div class="metric-value">${fmtSplit(w.avg_split_500m_s)}</div></div>
        <div class="metric-box"><div class="metric-label">Avg / Max W</div><div class="metric-value">${Math.round(w.avg_watts)} <span class="unit">/ ${Math.round(w.max_watts)}</span></div></div>
      `;

      const splitsWrap = $("detail-splits-wrap");
      if (splits.length) {
        splitsWrap.classList.remove("hidden");
        renderSplitsRows($("detail-splits-body"), splits);
      } else {
        splitsWrap.classList.add("hidden");
      }

      $("detail-actions").innerHTML = `
        <button class="btn btn-outline" id="detail-ghost-btn">Race as Ghost</button>
        <a class="btn btn-outline" href="/api/workouts/${encodeURIComponent(w.id)}/fit" download>Download .FIT</a>
        <a class="btn btn-outline" href="/api/workouts/${encodeURIComponent(w.id)}/tcx" download>Download .TCX</a>
        ${!w.opengym_synced
          ? `<button class="btn btn-primary" id="detail-sync-btn">Sync to OpenGym</button>`
          : `<span class="badge-synced" style="padding:8px 12px">✓ Synced to OpenGym</span>`}
      `;
      $("detail-ghost-btn").addEventListener("click", async () => {
        await setGhostMode(w.id);
        closeModal("detail-modal");
        selectTab("ghost");
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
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

  function updateTankCalHint(val) {
    const hint = $("tank-cal-hint");
    if (!hint) return;
    const num = parseFloat(val);
    const L = Number.isFinite(num) ? Math.max(13, Math.min(21, num)) : 18.0;
    const factor = L / STANDARD_TANK_L;
    const coeff = (BASE_POWER_COEFF * factor).toFixed(2);
    const pct = ((factor - 1) * 100);
    const sign = pct >= 0 ? "+" : "";
    hint.innerHTML = `Active: <strong>${L.toFixed(1)} L</strong> (${sign}${pct.toFixed(1)}% vs 17.0 L std · <code>P = ${coeff} × v³</code>). Raw S4 watts (<code>0x088</code>) are scaled only if S4 register <code>0x0A9</code> differs from this level.`;
  }

  async function openSettings() {
    try {
      const s = await api("/api/settings");
      $("set-opengym-url").value = s.opengym_url || "";
      $("set-opengym-token").value = "";
      $("set-opengym-token").placeholder = s.opengym_token_set
        ? `Saved (${s.opengym_token_hint}) — paste new token to replace`
        : "Paste token from OpenGym Settings → Integrations → API tokens";
      $("set-opengym-auto").checked = !!s.opengym_auto_sync;
      $("set-tank-level").value = s.tank_water_level_l != null ? s.tank_water_level_l : 18.0;
      updateTankCalHint($("set-tank-level").value);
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
      const tankVal = parseFloat($("set-tank-level").value);
      const payload = {
        opengym_url: $("set-opengym-url").value.trim(),
        opengym_auto_sync: $("set-opengym-auto").checked,
        tank_water_level_l: Number.isFinite(tankVal) ? tankVal : 18.0,
        auto_finish_idle_sec: parseInt($("set-idle-sec").value, 10) || 120,
        min_workout_meters: parseInt($("set-min-meters").value, 10) || 50,
        serial_port: $("set-serial-port").value.trim(),
      };
      const tok = $("set-opengym-token").value.trim();
      if (tok) payload.opengym_token = tok;

      const updated = await api("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
      if (updated && updated.tank_water_level_l) {
        activeTankLevelL = Number(updated.tank_water_level_l);
      }
      showToast(`Settings saved (${activeTankLevelL.toFixed(1)}L tank calibration).`);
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

  async function handleStartClick() {
    try {
      const res = await api("/api/workout/start", { method: "POST" });
      renderSnapshot(res.snapshot);
      showToast("Workout started.");
    } catch (err) { showToast(err.message, true); }
  }

  async function handleSaveClick() {
    try {
      const res = await api("/api/workout/save", { method: "POST", body: JSON.stringify({}) });
      renderSnapshot(res.snapshot);
      showToast(`Saved "${res.workout.name}" (.fit & .tcx exported)`);
      await loadHistory();
    } catch (err) { showToast(err.message, true); }
  }

  async function handleResetClick() {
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
  }

  $("btn-start").addEventListener("click", handleStartClick);
  $("rv-btn-start").addEventListener("click", handleStartClick);

  $("btn-save").addEventListener("click", handleSaveClick);
  $("rv-btn-save").addEventListener("click", handleSaveClick);

  $("btn-discard").addEventListener("click", async () => {
    if (!confirm("Discard the current active workout without saving?")) return;
    try {
      const res = await api("/api/workout/discard", { method: "POST" });
      renderSnapshot(res.snapshot);
      showToast("Active workout discarded.");
    } catch (err) { showToast(err.message, true); }
  });

  $("btn-reset").addEventListener("click", handleResetClick);
  $("rv-btn-reset").addEventListener("click", handleResetClick);

  $("set-tank-level").addEventListener("input", (e) => updateTankCalHint(e.target.value));
  $("rv-tank-badge").addEventListener("click", openSettings);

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
  populateGhostSelector([], "auto");
  api("/api/status").then((snap) => renderSnapshot(snap)).catch(() => {});
  loadHistory();
  connectWS();
})();
