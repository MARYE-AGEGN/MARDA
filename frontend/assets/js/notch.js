(() => {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";

  const state = {
    initialized: false,
    expanded: false,
    activeTab: "system",
    prefs: {
      weather_city: "Addis Ababa",
      weather_unit: "C",
      notch_theme: "minimal",
      notch_scale: "default",
      notch_tagline: "",
      notch_enabled: true,
      clipboard_capture_enabled: true,
      screen_time_enabled: true,
      water_reminder_minutes: 0,
    },
    system: null,
    weather: null,
    pulse: null,
    pulseWindow: "today",
    pulseSource: "combined",
    analytics: null,
    analyticsPeriod: "today",
    nowPlaying: null,
    nowPlayingFetchedAtMs: 0,
    filesData: null,
    screenTime: null,
    screenTimePeriod: "today",
    founderRevenue: null,
    founderRevenuePeriod: "30d",
    founderWeb: null,
    founderWebPeriod: "today",
    founderLastSaleId: "",
    founderEditingRev: false,
    founderEditingWeb: false,
    clipboard: [],
    clipboardSearch: "",
    shelf: [],
    scratchpad: { title: "Quick Scratchpad", content: "", updated_at: "" },
    focusSessions: [],
    // Client-side timer state
    timer: {
      mode: "focus",
      plannedMinutes: 25,
      remainingSec: 25 * 60,
      elapsedSec: 0,
      running: false,
      label: "",
      startedAtMs: 0,
      tickId: null,
    },
    waterNextAtMs: 0,
    colors: ["#9c8cff", "#57c7f5", "#38d97c", "#f59e0b", "#ef6b4b"],
    selectedHex: "#9c8cff",
    sysPollId: null,
    clockTickId: null,
    weatherPollId: null,
    editingCity: false,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs = {}) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      node.setAttribute(k, String(v));
    }
    return node;
  }

  function iconSvg(pathData) {
    const s = svgEl("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" });
    for (const d of Array.isArray(pathData) ? pathData : [pathData]) {
      s.appendChild(svgEl("path", { d }));
    }
    return s;
  }

  function weatherEmoji(iconKey) {
    const map = {
      sun: "☀️",
      moon: "🌙",
      partly_cloudy: "⛅",
      cloudy: "☁️",
      fog: "🌫️",
      rain: "🌧️",
      snow: "❄️",
      storm: "⛈️",
    };
    return map[iconKey] || "☁️";
  }

  function fmtTokens(n) {
    const v = Number(n || 0);
    if (v >= 1_000_000_000) return `${(v / 1_000_000_000).toFixed(1)}B`;
    if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
    if (v >= 1_000) return `${(v / 1_000).toFixed(1)}k`;
    return String(v);
  }

  function fmtBytes(b) {
    const v = Number(b || 0);
    if (v >= 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(1)} MB`;
    if (v >= 1024) return `${(v / 1024).toFixed(1)} KB`;
    return `${v} B`;
  }

  function fmtMMSS(totalSec) {
    const s = Math.max(0, Math.floor(totalSec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function toast(msg) {
    if (typeof window.showToast === "function") {
      window.showToast(msg);
    }
  }

  async function api(path, options = {}) {
    if (typeof window.request === "function") {
      return window.request(path, options);
    }
    const resp = await fetch(path, {
      credentials: "same-origin",
      headers: {
        ...(options.body && !(options.body instanceof FormData) ? { "Content-Type": "application/json" } : {}),
        ...options.headers,
      },
      ...options,
    });
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}));
      throw new Error(body.detail || `Request failed (${resp.status}).`);
    }
    return resp.status === 204 ? null : resp.json();
  }

  async function apiFormData(path, formData) {
    const resp = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      body: formData,
    });
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}));
      throw new Error(body.detail || `Upload failed (${resp.status}).`);
    }
    return resp;
  }

  function playGentleChime() {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      [523.25, 659.25, 783.99].forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        gain.gain.setValueAtTime(0.001, ctx.currentTime + idx * 0.14);
        gain.gain.exponentialRampToValueAtTime(0.11, ctx.currentTime + idx * 0.14 + 0.04);
        gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + idx * 0.14 + 0.7);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(ctx.currentTime + idx * 0.14);
        osc.stop(ctx.currentTime + idx * 0.14 + 0.75);
      });
    } catch (_err) {
      // ignore audio context errors
    }
  }

  // -------------------------------------------------------------------
  // SVG Builders (CSP-safe)
  // -------------------------------------------------------------------
  function buildRingSvg(pct, ringClass) {
    const clamped = Math.max(0, Math.min(100, Number(pct || 0)));
    const r = 27;
    const c = 2 * Math.PI * r;
    const offset = c * (1 - clamped / 100);
    const svg = svgEl("svg", { viewBox: "0 0 68 68", class: "mn-ring-svg" });
    svg.appendChild(svgEl("circle", { cx: 34, cy: 34, r, class: "mn-ring-track" }));
    svg.appendChild(
      svgEl("circle", {
        cx: 34,
        cy: 34,
        r,
        class: `mn-ring-fill ${ringClass}`,
        "stroke-dasharray": c.toFixed(2),
        "stroke-dashoffset": offset.toFixed(2),
      })
    );
    const txt = svgEl("text", { x: 34, y: 34, class: "mn-ring-text" });
    txt.textContent = `${Math.round(clamped)}%`;
    svg.appendChild(txt);
    return svg;
  }

  function buildNetworkSvg(history) {
    const w = 320;
    const h = 72;
    const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, class: "mn-net-svg", preserveAspectRatio: "none" });
    const pts = Array.isArray(history) && history.length ? history : [{ rx_kbps: 0, tx_kbps: 0 }];
    const maxVal = Math.max(10, ...pts.map((p) => Math.max(Number(p.rx_kbps || 0), Number(p.tx_kbps || 0))));

    const toPath = (key) => {
      if (pts.length === 1) {
        const y = h - 4 - (Number(pts[0][key] || 0) / maxVal) * (h - 14);
        return { line: `M 0 ${y.toFixed(1)} L ${w} ${y.toFixed(1)}`, area: `M 0 ${h} L 0 ${y.toFixed(1)} L ${w} ${y.toFixed(1)} L ${w} ${h} Z` };
      }
      const coords = pts.map((p, idx) => {
        const x = (idx / (pts.length - 1)) * w;
        const y = h - 4 - (Number(p[key] || 0) / maxVal) * (h - 14);
        return [x, y];
      });
      const line = coords.map(([x, y], i) => `${i === 0 ? "M" : "L"} ${x.toFixed(1)} ${y.toFixed(1)}`).join(" ");
      const area = `${line} L ${w} ${h} L 0 ${h} Z`;
      return { line, area };
    };

    const rx = toPath("rx_kbps");
    const tx = toPath("tx_kbps");
    svg.appendChild(svgEl("path", { d: rx.area, class: "mn-net-rx-area" }));
    svg.appendChild(svgEl("path", { d: rx.line, class: "mn-net-rx-line" }));
    svg.appendChild(svgEl("path", { d: tx.line, class: "mn-net-tx-line" }));
    return svg;
  }

  function buildAreaSvg(series) {
    const w = 300;
    const h = 110;
    const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, class: "mn-area-svg", preserveAspectRatio: "none" });
    const pts = Array.isArray(series) && series.length ? series : [{ count: 0 }, { count: 0 }];
    const maxVal = Math.max(1, ...pts.map((p) => Number(p.count || 0)));
    const coords = pts.map((p, idx) => {
      const x = pts.length === 1 ? w / 2 : (idx / (pts.length - 1)) * w;
      const y = h - 10 - (Number(p.count || 0) / maxVal) * (h - 24);
      return [x, y];
    });
    const line = coords.map(([x, y], i) => `${i === 0 ? "M" : "L"} ${x.toFixed(1)} ${y.toFixed(1)}`).join(" ");
    const area = `${line} L ${w} ${h} L 0 ${h} Z`;
    svg.appendChild(svgEl("path", { d: area, class: "mn-area-fill" }));
    svg.appendChild(svgEl("path", { d: line, class: "mn-area-line" }));
    return svg;
  }

  // -------------------------------------------------------------------
  // Shared Widget Renderers (used in both Command Notch and Page Tabs)
  // -------------------------------------------------------------------
  function renderSystemInto(container, { includeMedia = false } = {}) {
    container.replaceChildren();
    const s = state.system;
    if (!s) {
      container.append(el("p", "muted small", "Sampling live Windows hardware metrics…"));
      return;
    }

    const wrap = el("div", "mn-stack");
    const topGrid = el("div", "mn-grid-3");

    const cpuCard = el("div", "mn-card mn-ring-card");
    cpuCard.append(
      buildRingSvg(s.cpu_pct, "mn-ring-cpu"),
      (() => {
        const info = el("div");
        info.append(
          el("div", "mn-pulse-label", "CPU"),
          el("div", "mn-metric-big", `${s.cpu_pct.toFixed(1)}% in use`),
          el("div", "mn-metric-sub", `${s.logical_processors} logical processors`)
        );
        return info;
      })()
    );

    const memCard = el("div", "mn-card mn-ring-card");
    memCard.append(
      buildRingSvg(s.memory_load_pct, "mn-ring-mem"),
      (() => {
        const info = el("div");
        info.append(
          el("div", "mn-pulse-label", "Memory"),
          el("div", "mn-metric-big", `${s.memory_used_gb} / ${s.memory_total_gb} GB`),
          el("div", "mn-metric-sub", `${s.memory_avail_gb} GB available`)
        );
        return info;
      })()
    );

    const diskCard = el("div", "mn-card mn-ring-card");
    diskCard.append(
      buildRingSvg(s.disk_used_pct, "mn-ring-disk"),
      (() => {
        const info = el("div");
        info.append(
          el("div", "mn-pulse-label", "Disk"),
          el("div", "mn-metric-big", `${s.disk_free_gb} GB free`),
          el("div", "mn-metric-sub", `of ${s.disk_total_gb} GB on ${s.disk_drive}`)
        );
        return info;
      })()
    );

    topGrid.append(cpuCard, memCard, diskCard);
    wrap.append(topGrid);

    const bottomGrid = el("div", "mn-grid-sys-bottom");

    const netCard = el("div", "mn-card");
    netCard.append(el("div", "mn-card-title", "Network"));
    const netWrap = el("div", "mn-net-wrap");
    const netStats = el("div", "mn-stack");
    netStats.append(
      el("div", "mn-rx-label", "↓ Download"),
      el("div", "mn-metric-big", `${s.network_rx_kbps} KB/s`),
      el("div", "mn-tx-label", "↑ Upload"),
      el("div", "mn-metric-big", `${s.network_tx_kbps} KB/s`)
    );
    netWrap.append(netStats, buildNetworkSvg(s.network_history));
    netCard.append(netWrap);

    const batCard = el("div", "mn-card");
    batCard.append(el("div", "mn-card-title", "Battery & Power"));
    const batRow = el("div", "mn-row");
    const pctText = s.battery_pct !== null && s.battery_pct !== undefined ? `${s.battery_pct}%` : "AC";
    batRow.append(el("div", "mn-metric-big", pctText));
    const batMeta = el("div");
    batMeta.append(el("div", "mn-metric-sub", s.ac_power ? "Plugged in" : s.battery_life_minutes ? `On battery · ~${s.battery_life_minutes}m left` : "On battery"));
    if (s.battery_health_pct !== null || s.battery_cycles !== null) {
      const parts = [];
      if (s.battery_health_pct !== null) parts.push(`Health ${s.battery_health_pct}%`);
      if (s.battery_cycles !== null) parts.push(`${s.battery_cycles} cycles`);
      const hCls = s.battery_health_pct !== null && s.battery_health_pct < 70 ? "mn-health-warn" : "mn-health-ok";
      batMeta.append(el("div", hCls, parts.join(" · ")));
    }
    batRow.append(batMeta);
    batCard.append(batRow);

    const track = el("div", "mn-bat-bar-track");
    const fill = el("div", "mn-bat-bar-fill");
    fill.style.width = `${s.battery_pct !== null && s.battery_pct !== undefined ? s.battery_pct : 100}%`;
    track.append(fill);
    batCard.append(track);

    bottomGrid.append(netCard, batCard);
    wrap.append(bottomGrid);

    if (includeMedia) {
      const ctlCard = el("div", "mn-card");
      ctlCard.append(el("div", "mn-card-title", "Media & Keep-Awake Controls"));
      const row = el("div", "mn-row");
      const mediaBtns = [
        ["prev", "⏮ Prev"],
        ["play_pause", "⏯ Play / Pause"],
        ["next", "⏭ Next"],
        ["volume_down", "🔉 Vol -"],
        ["volume_up", "🔊 Vol +"],
        ["volume_mute", "🔇 Mute"],
      ];
      for (const [act, label] of mediaBtns) {
        const b = el("button", "mn-btn", label);
        b.type = "button";
        b.addEventListener("click", () => sendMediaAction(act));
        row.append(b);
      }
      const awakeBtn = el(
        "button",
        s.keep_awake_active ? "mn-btn mn-btn-primary" : "mn-btn",
        s.keep_awake_active ? "☕ Keep-Awake ON" : "☕ Keep-Awake OFF"
      );
      awakeBtn.type = "button";
      awakeBtn.addEventListener("click", () => toggleKeepAwake(!s.keep_awake_active));
      row.append(awakeBtn);
      ctlCard.append(row);
      wrap.append(ctlCard);
    }

    container.append(wrap);
  }

  function renderWeatherInto(container) {
    container.replaceChildren();
    const w = state.weather;
    if (!w) {
      container.append(el("p", "muted small", "Fetching live Open-Meteo forecast…"));
      return;
    }

    if (!w.ok || !w.current) {
      const errCard = el("div", "mn-card mn-stack");
      errCard.append(el("div", "mn-card-title", `Weather · ${w.city || state.prefs.weather_city}`));
      errCard.append(el("p", "muted small", w.error || "Weather data is currently unavailable."));
      const row = el("div", "mn-row");
      const cityInput = el("input", "mn-input");
      cityInput.value = state.prefs.weather_city;
      cityInput.placeholder = "Enter city name…";
      const saveBtn = el("button", "mn-btn mn-btn-primary", "Retry / Change City");
      saveBtn.type = "button";
      saveBtn.addEventListener("click", async () => {
        await saveWeatherLocation(cityInput.value, state.prefs.weather_unit);
      });
      row.append(cityInput, saveBtn);
      errCard.append(row);
      container.append(errCard);
      return;
    }

    const cur = w.current;
    const grid = el("div", "mn-grid-2");

    // Left: Current card
    const left = el("div", "mn-card");
    const head = el("div", "mn-card-title");
    head.append(el("span", "", `${w.city}${w.country ? `, ${w.country}` : ""}`));
    const refreshBtn = el("button", "mn-btn", "↻");
    refreshBtn.type = "button";
    refreshBtn.title = "Refresh weather";
    refreshBtn.addEventListener("click", () => loadWeather(true));
    head.append(refreshBtn);
    left.append(head);

    const hero = el("div", "mn-weather-hero");
    hero.append(el("div", "mn-weather-temp", `${cur.temp}°`), el("div", "mn-weather-icon", weatherEmoji(cur.icon)));
    left.append(
      hero,
      el("div", "", cur.condition),
      el("div", "mn-metric-sub", `H ${cur.high}°   L ${cur.low}°`)
    );

    const stats = el("div", "mn-weather-stats");
    [
      ["Feels like", `${cur.feels_like}°`],
      ["Humidity", `${cur.humidity}%`],
      ["Wind", `${cur.wind_kmh} km/h`],
      ["Rain", `${cur.rain_prob_today}% today`],
    ].forEach(([lbl, val]) => {
      const box = el("div", "mn-weather-stat");
      box.append(el("span", "", lbl), el("strong", "", val));
      stats.append(box);
    });
    left.append(stats);

    const foot = el("div", "mn-weather-foot");
    const cityWrap = el("div", "mn-row");
    const changeBtn = el("button", "mn-btn", "Change city");
    changeBtn.type = "button";
    changeBtn.addEventListener("click", () => {
      state.editingCity = !state.editingCity;
      renderWeatherInto(container);
    });
    cityWrap.append(changeBtn, el("span", "mn-metric-sub", `Updated ${w.updated_at || ""}`));

    const seg = el("div", "mn-seg");
    ["C", "F"].forEach((u) => {
      const b = el("button", `mn-seg-btn${w.unit === u ? " active" : ""}`, `°${u}`);
      b.type = "button";
      b.addEventListener("click", () => saveWeatherLocation(w.city, u));
      seg.append(b);
    });
    foot.append(cityWrap, seg);
    left.append(foot);

    if (state.editingCity) {
      const editRow = el("form", "mn-row");
      const inp = el("input", "mn-input");
      inp.value = w.city;
      inp.placeholder = "City (e.g. Addis Ababa, London)";
      inp.required = true;
      const go = el("button", "mn-btn mn-btn-primary", "Save");
      go.type = "submit";
      editRow.append(inp, go);
      editRow.addEventListener("submit", async (e) => {
        e.preventDefault();
        state.editingCity = false;
        await saveWeatherLocation(inp.value, w.unit);
      });
      left.append(editRow);
    }

    // Right: Hourly + 7-day
    const right = el("div", "mn-stack");
    const hCard = el("div", "mn-card");
    hCard.append(el("div", "mn-card-title", "Next 12 hours"));
    const strip = el("div", "mn-hourly-strip");
    (w.hourly || []).forEach((h, i) => {
      const cell = el("div", `mn-hour-cell${i === 0 ? " now" : ""}`);
      cell.append(
        el("span", "mn-hour-lbl", h.label),
        el("span", "", weatherEmoji(h.icon)),
        el("span", "mn-hour-temp", `${h.temp}°`)
      );
      strip.append(cell);
    });
    hCard.append(strip);

    const dCard = el("div", "mn-card");
    dCard.append(el("div", "mn-card-title", "7-day range"));
    const dList = el("div", "mn-daily-list");
    const wkMin = Number(w.week_min ?? 0);
    const wkMax = Number(w.week_max ?? wkMin + 1);
    const span = Math.max(1, wkMax - wkMin);

    (w.daily || []).forEach((d, i) => {
      const row = el("div", `mn-daily-row${i === 0 ? " today" : ""}`);
      const track = el("div", "mn-range-track");
      const bar = el("div", "mn-range-fill");
      const leftPct = Math.max(0, Math.min(95, ((d.min - wkMin) / span) * 100));
      const widthPct = Math.max(8, Math.min(100 - leftPct, ((d.max - d.min) / span) * 100));
      bar.style.left = `${leftPct.toFixed(1)}%`;
      bar.style.width = `${widthPct.toFixed(1)}%`;
      track.append(bar);
      row.append(
        el("span", "mn-daily-day", d.label),
        el("span", "", weatherEmoji(d.icon)),
        el("span", "mn-daily-min", `${d.min}°`),
        track,
        el("span", "mn-daily-max", `${d.max}°`)
      );
      dList.append(row);
    });
    dCard.append(dList);
    right.append(hCard, dCard);

    grid.append(left, right);
    container.append(grid);
  }

  function renderAiPulseInto(container) {
    container.replaceChildren();
    const p = state.pulse;
    if (!p) {
      container.append(el("p", "muted small", "Loading AI & productivity consistency pulse…"));
      return;
    }
    const t = p.today || {};
    const grid = el("div", "mn-grid-2");

    // Left stack: top metrics + 16-week heatmap
    const left = el("div", "mn-stack");
    const mCard = el("div", "mn-card");
    const mGrid = el("div", "mn-pulse-metrics");

    const tokCol = el("div");
    tokCol.append(
      el("div", "mn-pulse-label", "Tokens today"),
      el("div", "mn-pulse-val big", fmtTokens(t.tokens)),
      el("div", "mn-metric-sub", `+ ${fmtTokens(t.cached_tokens)} cache reads`)
    );
    mGrid.append(tokCol);
    [
      ["Messages", t.messages],
      ["Tool calls", t.tool_calls],
      ["Sessions", t.sessions],
      ["Streak", `${t.streak_days || 0}d`],
    ].forEach(([lbl, val]) => {
      const col = el("div");
      col.append(el("div", "mn-pulse-label", lbl), el("div", "mn-pulse-val", String(val ?? 0)));
      mGrid.append(col);
    });
    mCard.append(mGrid);

    const hCard = el("div", "mn-card");
    const hHead = el("div", "mn-card-title");
    const srcSeg = el("div", "mn-seg");
    [
      ["combined", "All AI"],
      ["marda", "MARDA"],
      ["claude_code", "Claude Code"],
    ].forEach(([sk, slbl]) => {
      const sb = el("button", `mn-seg-btn${state.pulseSource === sk ? " active" : ""}`, slbl);
      sb.type = "button";
      sb.addEventListener("click", () => loadAiPulse(state.pulseWindow, sk));
      srcSeg.append(sb);
    });
    hHead.append(el("span", "", "Consistency · last 16 weeks"), srcSeg);
    const refBtn = el("button", "mn-btn", "↻");
    refBtn.type = "button";
    refBtn.addEventListener("click", () => loadAiPulse(state.pulseWindow, state.pulseSource));
    hHead.append(refBtn);
    hCard.append(hHead);

    const hWrap = el("div", "mn-heatmap-wrap");
    const hGrid = el("div", "mn-heatmap-grid");
    (p.heatmap || []).forEach((cell) => {
      const sq = el("div", `mn-heat-cell mn-heat-${cell.level || 0}`);
      sq.title = `${cell.date}: ${fmtTokens(cell.tokens)} tokens · ${cell.events} activity event(s)`;
      hGrid.append(sq);
    });
    const side = el("div", "mn-stack");
    const bDay = p.busiest_day;
    side.append(
      el("div", "mn-pulse-label", "Busiest day"),
      el("div", "mn-metric-big", bDay ? (bDay.tokens > 0 ? `${fmtTokens(bDay.tokens)} tok` : `${bDay.events} acts`) : "—"),
      el("div", "mn-metric-sub", bDay ? bDay.date : "No activity yet"),
      el("div", "mn-pulse-label", "Active days"),
      el("div", "mn-metric-big", `${p.active_days || 0} of ${p.total_days || 112}`)
    );
    hWrap.append(hGrid, side);
    hCard.append(hWrap);
    left.append(mCard, hCard);

    // Right: Projects breakdown
    const right = el("div", "mn-card mn-stack");
    const rHead = el("div", "mn-card-title");
    rHead.append(el("span", "", `Projects (${p.projects_scope === "all_time" ? "all-time" : p.project_window})`));
    const seg = el("div", "mn-seg");
    [
      ["today", "Today"],
      ["7d", "7 days"],
    ].forEach(([winKey, label]) => {
      const b = el("button", `mn-seg-btn${state.pulseWindow === winKey ? " active" : ""}`, label);
      b.type = "button";
      b.addEventListener("click", () => loadAiPulse(winKey));
      seg.append(b);
    });
    rHead.append(seg);
    right.append(rHead);

    if (p.current_project) {
      right.append(
        el("div", "mn-pulse-label", "Current project"),
        el("div", "mn-metric-big", p.current_project.name),
        el("div", "mn-metric-sub", `${p.current_project.activity_count} item(s) · ${p.current_project.focus_minutes}m focus`)
      );
    }

    const pList = el("div", "mn-stack");
    if (!p.projects || p.projects.length === 0) {
      pList.append(el("p", "muted small", "Create a project in Projects to track focus & task distribution here."));
    } else {
      p.projects.forEach((pr) => {
        const row = el("div", "mn-proj-row");
        const bar = el("div", "mn-proj-bar");
        bar.style.width = `${Math.max(4, Math.min(100, pr.share_pct || 0))}%`;
        const metricTxt = pr.tokens > 0 ? `${fmtTokens(pr.tokens)} · ${Math.round(pr.share_pct || 0)}%` : `${pr.activity_count} · ${Math.round(pr.share_pct || 0)}%`;
        row.append(
          bar,
          el("span", "", pr.name),
          el("span", "mn-metric-sub", metricTxt)
        );
        pList.append(row);
      });
    }
    right.append(pList);
    grid.append(left, right);
    container.append(grid);
  }

  function renderAnalyticsInto(container) {
    container.replaceChildren();
    const a = state.analytics;
    if (!a) {
      container.append(el("p", "muted small", "Loading workspace analytics…"));
      return;
    }

    const wrap = el("div", "mn-stack");
    const topBar = el("div", "mn-row");
    const seg = el("div", "mn-seg");
    [
      ["today", "Today"],
      ["7d", "7 days"],
      ["30d", "30 days"],
    ].forEach(([pk, lbl]) => {
      const b = el("button", `mn-seg-btn${state.analyticsPeriod === pk ? " active" : ""}`, lbl);
      b.type = "button";
      b.addEventListener("click", () => loadAnalytics(pk));
      seg.append(b);
    });
    const refBtn = el("button", "mn-btn", "↻ Refresh");
    refBtn.type = "button";
    refBtn.addEventListener("click", () => loadAnalytics(state.analyticsPeriod));
    topBar.append(seg, el("span", "mn-metric-sub", `${a.date_from} → ${a.date_to}`), refBtn);
    wrap.append(topBar);

    const kpiGrid = el("div", "mn-grid-5");
    (a.kpis || []).forEach((k, idx) => {
      const card = el("div", "mn-card");
      const top = el("div", "mn-kpi-top");
      top.append(el("span", "", k.label));
      let dCls = "mn-delta-flat";
      let dTxt = "—";
      if (k.delta_pct !== null && k.delta_pct !== undefined) {
        if (k.delta_pct > 0) {
          dCls = "mn-delta-pos";
          dTxt = `▲ ${k.delta_pct}%`;
        } else if (k.delta_pct < 0) {
          dCls = "mn-delta-neg";
          dTxt = `▼ ${Math.abs(k.delta_pct)}%`;
        } else {
          dTxt = "0%";
        }
      }
      top.append(el("span", dCls, dTxt));
      card.append(top, el("div", `mn-kpi-val${idx === 0 ? " accent" : ""}`, `${k.value}${k.unit || ""}`));
      kpiGrid.append(card);
    });
    wrap.append(kpiGrid);

    const bot = el("div", "mn-grid-analytics-bottom");
    const chartCard = el("div", "mn-card");
    chartCard.append(el("div", "mn-card-title", "Activity trend"), buildAreaSvg(a.series));
    const axis = el("div", "mn-row");
    const sArr = a.series || [];
    axis.append(
      el("span", "mn-metric-sub", sArr[0]?.label || ""),
      el("span", "mn-metric-sub", sArr[sArr.length - 1]?.label || "")
    );
    chartCard.append(axis);

    const buildBarsCard = (title, items, emptyText) => {
      const card = el("div", "mn-card");
      card.append(el("div", "mn-card-title", title));
      const list = el("div", "mn-bar-list");
      if (!items || items.length === 0) {
        list.append(el("p", "muted small", emptyText));
      } else {
        const maxC = Math.max(1, ...items.map((i) => Number(i.count || 0)));
        items.forEach((it) => {
          const row = el("div", "mn-bar-row");
          const fill = el("div", "mn-bar-fill");
          fill.style.width = `${Math.max(4, Math.round((Number(it.count || 0) / maxC) * 100))}%`;
          row.append(fill, el("span", "", it.label), el("span", "mn-metric-sub", String(it.count)));
          list.append(row);
        });
      }
      card.append(list);
      return card;
    };

    bot.append(
      chartCard,
      buildBarsCard("Top projects / areas", a.top_areas, "No active projects yet."),
      buildBarsCard("Sources", a.sources, "No recorded activity in this range.")
    );
    wrap.append(bot);
    container.append(wrap);
  }

  function renderFocusInto(container) {
    container.replaceChildren();
    const grid = el("div", "mn-grid-2");

    const timerCard = el("div", "mn-card mn-stack");
    timerCard.append(el("div", "mn-card-title", "Focus Timer & Stopwatch"));

    const modeSeg = el("div", "mn-seg");
    [
      ["focus", "Focus 25m", 25],
      ["short_break", "Break 5m", 5],
      ["long_break", "Deep 50m", 50],
      ["stopwatch", "Stopwatch", 0],
    ].forEach(([mKey, lbl, mins]) => {
      const b = el("button", `mn-seg-btn${state.timer.mode === mKey ? " active" : ""}`, lbl);
      b.type = "button";
      b.addEventListener("click", () => {
        stopTimerTick();
        state.timer.mode = mKey;
        state.timer.plannedMinutes = mins || 25;
        state.timer.remainingSec = mins * 60;
        state.timer.elapsedSec = 0;
        state.timer.running = false;
        renderActiveSurfaces();
      });
      modeSeg.append(b);
    });
    timerCard.append(modeSeg);

    const displayText = state.timer.mode === "stopwatch" ? fmtMMSS(state.timer.elapsedSec) : fmtMMSS(state.timer.remainingSec);
    const disp = el("div", "mn-timer-display", displayText);
    disp.id = "mn-live-timer-val";
    timerCard.append(disp);

    const lblInput = el("input", "mn-input");
    lblInput.placeholder = "Session label (e.g. Literature review)";
    lblInput.value = state.timer.label;
    lblInput.addEventListener("input", () => {
      state.timer.label = lblInput.value;
    });
    timerCard.append(lblInput);

    const btns = el("div", "mn-row");
    const toggleBtn = el("button", "mn-btn mn-btn-primary", state.timer.running ? "Pause" : "Start");
    toggleBtn.type = "button";
    toggleBtn.addEventListener("click", () => {
      if (state.timer.running) {
        stopTimerTick();
        state.timer.running = false;
      } else {
        startTimerTick();
      }
      renderActiveSurfaces();
    });
    const completeBtn = el("button", "mn-btn", "Save & Finish");
    completeBtn.type = "button";
    completeBtn.addEventListener("click", () => finishFocusSession("completed"));
    const resetBtn = el("button", "mn-btn", "Reset");
    resetBtn.type = "button";
    resetBtn.addEventListener("click", () => {
      stopTimerTick();
      state.timer.running = false;
      state.timer.remainingSec = state.timer.plannedMinutes * 60;
      state.timer.elapsedSec = 0;
      renderActiveSurfaces();
    });
    btns.append(toggleBtn, completeBtn, resetBtn);
    timerCard.append(btns);

    // Right: Hydration + Caffeine + Recent Sessions
    const rightCard = el("div", "mn-card mn-stack");
    rightCard.append(el("div", "mn-card-title", "Keep-Awake & Hydration"));
    const awakeRow = el("div", "mn-row");
    const isAwake = Boolean(state.system?.keep_awake_active);
    const awakeBtn = el("button", isAwake ? "mn-btn mn-btn-primary" : "mn-btn", isAwake ? "☕ Keep-Awake ON" : "☕ Keep-Awake OFF");
    awakeBtn.type = "button";
    awakeBtn.addEventListener("click", () => toggleKeepAwake(!isAwake));
    const waterSel = el("select", "mn-select");
    [0, 30, 45, 60, 90].forEach((m) => {
      const opt = el("option", "", m === 0 ? "Water reminder: Off" : `Water every ${m}m`);
      opt.value = String(m);
      if (Number(state.prefs.water_reminder_minutes) === m) opt.selected = true;
      waterSel.append(opt);
    });
    waterSel.addEventListener("change", async () => {
      await savePreferences({ water_reminder_minutes: Number(waterSel.value) });
    });
    awakeRow.append(awakeBtn, waterSel);
    rightCard.append(awakeRow);

    rightCard.append(el("div", "mn-card-title", "Recent sessions"));
    const list = el("div", "mn-stack");
    if (!state.focusSessions.length) {
      list.append(el("p", "muted small", "Completed focus sessions appear here and feed your 16-week streak."));
    } else {
      state.focusSessions.slice(0, 5).forEach((s) => {
        const row = el("div", "mn-item-card");
        row.append(
          el("strong", "", `${s.label || s.mode.replace("_", " ")} · ${Math.round(s.actual_seconds / 60)}m`),
          el("span", "mn-metric-sub", s.completed_at)
        );
        list.append(row);
      });
    }
    rightCard.append(list);

    grid.append(timerCard, rightCard);
    container.append(grid);
  }

  function renderClipboardInto(container) {
    container.replaceChildren();
    const wrap = el("div", "mn-stack");

    const top = el("div", "mn-row");
    const search = el("input", "mn-input");
    search.placeholder = "Search clipboard history…";
    search.value = state.clipboardSearch;
    const goSearch = el("button", "mn-btn", "Refresh");
    goSearch.type = "button";
    goSearch.addEventListener("click", () => {
      state.clipboardSearch = search.value;
      loadClipboard(true);
    });
    const clearBtn = el("button", "mn-btn mn-btn-danger", "Clear Unpinned");
    clearBtn.type = "button";
    clearBtn.addEventListener("click", async () => {
      await api("/api/v1/notch/clipboard/clear", { method: "POST" });
      await loadClipboard(false);
    });
    top.append(search, goSearch, clearBtn);

    // Quick Add / Clean Link bar
    const addForm = el("form", "mn-row");
    const addInp = el("input", "mn-input");
    addInp.placeholder = "Paste text or URL to save / strip tracking params…";
    const addBtn = el("button", "mn-btn mn-btn-primary", "Save");
    addBtn.type = "submit";
    const cleanBtn = el("button", "mn-btn", "Clean Link");
    cleanBtn.type = "button";
    cleanBtn.addEventListener("click", async () => {
      if (!addInp.value.trim()) return;
      try {
        const res = await api("/api/v1/notch/clean-link", {
          method: "POST",
          body: JSON.stringify({ url: addInp.value.trim() }),
        });
        addInp.value = res.cleaned_url;
        await navigator.clipboard?.writeText(res.cleaned_url).catch(() => {});
        toast(`Cleaned URL (removed ${res.removed_params.length} tracker(s)).`);
      } catch (err) {
        toast(err.message);
      }
    });
    addForm.append(addInp, addBtn, cleanBtn);
    addForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!addInp.value.trim()) return;
      try {
        await api("/api/v1/notch/clipboard/capture", {
          method: "POST",
          body: JSON.stringify({ content: addInp.value.trim(), clean_if_url: false }),
        });
        addInp.value = "";
        await loadClipboard(false);
      } catch (err) {
        toast(err.message);
      }
    });

    wrap.append(top, addForm);

    const list = el("div", "mn-stack");
    if (!state.clipboard.length) {
      list.append(el("p", "muted small", "No clipboard items yet. Copy text on Windows and click Refresh (secrets/API keys are skipped automatically)."));
    } else {
      state.clipboard.slice(0, 20).forEach((item) => {
        const card = el("div", "mn-item-card");
        card.append(el("div", "mn-item-content", item.content));
        const acts = el("div", "mn-row");
        acts.append(el("span", "mn-metric-sub", `${item.pinned ? "📌 Pinned · " : ""}${item.kind.toUpperCase()} · ${item.updated_at}`));

        const copyBtn = el("button", "mn-btn", "Copy");
        copyBtn.type = "button";
        copyBtn.addEventListener("click", async () => {
          await api(`/api/v1/notch/clipboard/${item.id}/copy`, { method: "POST" });
          await navigator.clipboard?.writeText(item.content).catch(() => {});
          toast("Copied to clipboard.");
        });
        const pinBtn = el("button", "mn-btn", item.pinned ? "Unpin" : "Pin");
        pinBtn.type = "button";
        pinBtn.addEventListener("click", async () => {
          await api(`/api/v1/notch/clipboard/${item.id}/pin`, { method: "POST" });
          await loadClipboard(false);
        });
        if (item.kind === "url") {
          const clBtn = el("button", "mn-btn", "Clean URL");
          clBtn.type = "button";
          clBtn.addEventListener("click", async () => {
            try {
              const res = await api("/api/v1/notch/clean-link", {
                method: "POST",
                body: JSON.stringify({ url: item.content }),
              });
              await navigator.clipboard?.writeText(res.cleaned_url).catch(() => {});
              toast(`Copied clean URL (${res.removed_params.length} tracker(s) removed).`);
            } catch (err) {
              toast(err.message);
            }
          });
          acts.append(clBtn);
        }
        const delBtn = el("button", "mn-btn mn-btn-danger", "Delete");
        delBtn.type = "button";
        delBtn.addEventListener("click", async () => {
          await api(`/api/v1/notch/clipboard/${item.id}`, { method: "DELETE" });
          await loadClipboard(false);
        });
        acts.append(copyBtn, pinBtn, delBtn);
        card.append(acts);
        list.append(card);
      });
    }
    wrap.append(list);
    container.append(wrap);
  }

  function renderShelfInto(container) {
    container.replaceChildren();
    const wrap = el("div", "mn-stack");

    const dz = el("div", "mn-dropzone", "Drop files here or click to upload to your private local Drop Shelf (max 25 MB)");
    const fileInput = el("input");
    fileInput.type = "file";
    fileInput.hidden = true;
    const uploadFile = async (file) => {
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      try {
        await apiFormData("/api/v1/notch/shelf/file", fd);
        toast(`Added '${file.name}' to Drop Shelf.`);
        await loadShelf();
      } catch (err) {
        toast(err.message);
      }
    };
    dz.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => uploadFile(fileInput.files?.[0]));
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      const f = e.dataTransfer?.files?.[0];
      if (f) uploadFile(f);
    });

    const textForm = el("form", "mn-row");
    const txtInp = el("input", "mn-input");
    txtInp.placeholder = "Quick text snippet for shelf…";
    const addTxtBtn = el("button", "mn-btn mn-btn-primary", "Add Text");
    addTxtBtn.type = "submit";
    const clearBtn = el("button", "mn-btn mn-btn-danger", "Clear Shelf");
    clearBtn.type = "button";
    clearBtn.addEventListener("click", async () => {
      await api("/api/v1/notch/shelf/clear", { method: "POST" });
      await loadShelf();
    });
    textForm.append(txtInp, addTxtBtn, clearBtn);
    textForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!txtInp.value.trim()) return;
      await api("/api/v1/notch/shelf/text", {
        method: "POST",
        body: JSON.stringify({ label: "", text_content: txtInp.value.trim() }),
      });
      txtInp.value = "";
      await loadShelf();
    });

    wrap.append(dz, fileInput, textForm);

    const list = el("div", "mn-stack");
    if (!state.shelf.length) {
      list.append(el("p", "muted small", "Shelf is empty."));
    } else {
      state.shelf.forEach((it) => {
        const card = el("div", "mn-item-card");
        card.append(
          el("strong", "", `${it.item_type === "file" ? "📎" : "📝"} ${it.label}`),
          el("span", "mn-metric-sub", `${fmtBytes(it.size_bytes)} · ${it.created_at}`)
        );
        if (it.item_type === "text") {
          card.append(el("div", "mn-item-content", it.text_content));
        }
        const acts = el("div", "mn-row");
        if (it.item_type === "file") {
          const dl = el("a", "mn-btn", "Download");
          dl.href = `/api/v1/notch/shelf/${it.id}/download`;
          dl.download = it.label;
          acts.append(dl);
        } else {
          const cp = el("button", "mn-btn", "Copy");
          cp.type = "button";
          cp.addEventListener("click", () => {
            navigator.clipboard?.writeText(it.text_content).catch(() => {});
            toast("Snippet copied.");
          });
          acts.append(cp);
        }
        const del = el("button", "mn-btn mn-btn-danger", "Remove");
        del.type = "button";
        del.addEventListener("click", async () => {
          await api(`/api/v1/notch/shelf/${it.id}`, { method: "DELETE" });
          await loadShelf();
        });
        acts.append(del);
        card.append(acts);
        list.append(card);
      });
    }
    wrap.append(list);
    container.append(wrap);
  }

  function renderConverterInto(container) {
    container.replaceChildren();
    const card = el("div", "mn-card mn-stack");
    card.append(el("div", "mn-card-title", "Local Image Converter (100% private — never leaves your PC)"));

    let selectedFile = null;
    const dz = el("div", "mn-dropzone", "Choose or drop an image (PNG, JPG, WEBP, BMP, ICO)");
    const fileInput = el("input");
    fileInput.type = "file";
    fileInput.accept = "image/*";
    fileInput.hidden = true;
    const setFile = (f) => {
      if (!f) return;
      selectedFile = f;
      dz.textContent = `Selected: ${f.name} (${fmtBytes(f.size)})`;
    };
    dz.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => setFile(fileInput.files?.[0]));
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      setFile(e.dataTransfer?.files?.[0]);
    });

    const opts = el("div", "mn-row");
    const fmtSel = el("select", "mn-select");
    ["webp", "png", "jpeg", "bmp", "ico"].forEach((fmt) => {
      const o = el("option", "", fmt.toUpperCase());
      o.value = fmt;
      fmtSel.append(o);
    });
    const qualInp = el("input", "mn-input");
    qualInp.type = "number";
    qualInp.min = "10";
    qualInp.max = "100";
    qualInp.value = "88";
    qualInp.placeholder = "Quality (10-100)";
    const maxW = el("input", "mn-input");
    maxW.type = "number";
    maxW.min = "16";
    maxW.max = "4096";
    maxW.placeholder = "Max width px (optional)";
    const convertBtn = el("button", "mn-btn mn-btn-primary", "Convert & Download");
    convertBtn.type = "button";
    const status = el("div", "mn-metric-sub", "");

    convertBtn.addEventListener("click", async () => {
      if (!selectedFile) return toast("Select an image first.");
      convertBtn.disabled = true;
      status.textContent = "Converting locally…";
      try {
        const fd = new FormData();
        fd.append("file", selectedFile);
        fd.append("target_format", fmtSel.value);
        fd.append("quality", qualInp.value || "88");
        if (maxW.value.trim()) fd.append("max_width", maxW.value.trim());
        const resp = await apiFormData("/api/v1/notch/image-convert", fd);
        const blob = await resp.blob();
        const outName = resp.headers.get("X-Converted-Filename") || `converted.${fmtSel.value}`;
        const outW = resp.headers.get("X-Converted-Width") || "?";
        const outH = resp.headers.get("X-Converted-Height") || "?";
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = outName;
        a.click();
        setTimeout(() => URL.revokeObjectURL(url), 1500);
        status.textContent = `Done: ${outName} (${outW}×${outH}, ${fmtBytes(blob.size)})`;
      } catch (err) {
        status.textContent = err.message;
      } finally {
        convertBtn.disabled = false;
      }
    });

    opts.append(fmtSel, qualInp, maxW, convertBtn);
    card.append(dz, fileInput, opts, status);
    container.append(card);
  }

  function renderScratchpadInto(container) {
    container.replaceChildren();
    const card = el("div", "mn-card mn-stack");
    const head = el("div", "mn-card-title");
    head.append(el("span", "", "Quick Scratchpad (saved locally in SQLite)"));
    const meta = el("span", "mn-metric-sub", state.scratchpad.updated_at ? `Saved ${state.scratchpad.updated_at}` : "");
    head.append(meta);
    const ta = el("textarea", "mn-textarea");
    ta.rows = 6;
    ta.placeholder = "Jot down quick ideas, meeting snippets, drafts, or temporary notes…";
    ta.value = state.scratchpad.content || "";
    const row = el("div", "mn-row");
    const saveBtn = el("button", "mn-btn mn-btn-primary", "Save Note");
    saveBtn.type = "button";
    saveBtn.addEventListener("click", async () => {
      const res = await api("/api/v1/notch/scratchpad", {
        method: "PUT",
        body: JSON.stringify({ title: "Quick Scratchpad", content: ta.value }),
      });
      state.scratchpad = res;
      meta.textContent = `Saved ${res.updated_at}`;
      toast("Scratchpad saved.");
    });
    window.setTimeout(() => {
      if (typeof window.attachMardaWritingFlowBar === "function") {
        window.attachMardaWritingFlowBar(ta, "Command Notch Scratchpad");
      }
    }, 0);
    const toKlBtn = el("button", "mn-btn", "Send to Knowledge Library");
    toKlBtn.type = "button";
    toKlBtn.addEventListener("click", async () => {
      if (!ta.value.trim()) return;
      try {
        await api("/api/v1/personal/knowledge", {
          method: "POST",
          body: JSON.stringify({
            title: ta.value.trim().split("\n")[0].slice(0, 80) || "Quick Scratchpad",
            kind: "note",
            content: ta.value.trim(),
            origin: "scratchpad",
          }),
        });
        toast("Saved to Knowledge Library.");
      } catch (err) {
        toast(err.message);
      }
    });
    row.append(saveBtn, toKlBtn);
    card.append(head, ta, row);
    container.append(card);
  }

  function hexToRgb(hex) {
    const clean = hex.replace("#", "");
    const n = parseInt(clean.length === 3 ? clean.split("").map((c) => c + c).join("") : clean, 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }

  function renderColorsAndTextInto(container) {
    container.replaceChildren();
    const grid = el("div", "mn-grid-2");

    // Color picker
    const cCard = el("div", "mn-card mn-stack");
    cCard.append(el("div", "mn-card-title", "Color Picker & Converter"));
    const cRow = el("div", "mn-row");
    const swatch = el("div", "mn-color-swatch");
    swatch.style.backgroundColor = state.selectedHex;
    const picker = el("input");
    picker.type = "color";
    picker.value = state.selectedHex;
    const info = el("div", "mn-stack");
    const updateInfo = () => {
      const [r, g, b] = hexToRgb(state.selectedHex);
      swatch.style.backgroundColor = state.selectedHex;
      info.replaceChildren(
        el("strong", "", state.selectedHex.toUpperCase()),
        el("span", "mn-metric-sub", `rgb(${r}, ${g}, ${b})`)
      );
    };
    updateInfo();
    picker.addEventListener("input", () => {
      state.selectedHex = picker.value;
      updateInfo();
    });
    const eyeBtn = el("button", "mn-btn mn-btn-primary", "Pick Screen Color");
    eyeBtn.type = "button";
    eyeBtn.addEventListener("click", async () => {
      if ("EyeDropper" in window) {
        try {
          const ed = new window.EyeDropper();
          const res = await ed.open();
          state.selectedHex = res.sRGBHex;
          picker.value = res.sRGBHex;
          if (!state.colors.includes(res.sRGBHex)) state.colors.unshift(res.sRGBHex);
          state.colors = state.colors.slice(0, 8);
          updateInfo();
        } catch (_err) {
          // cancelled
        }
      } else {
        picker.click();
      }
    });
    const cpHex = el("button", "mn-btn", "Copy HEX");
    cpHex.type = "button";
    cpHex.addEventListener("click", () => {
      navigator.clipboard?.writeText(state.selectedHex).catch(() => {});
      toast(`Copied ${state.selectedHex}`);
    });
    cRow.append(swatch, picker, info);
    cCard.append(cRow, el("div", "mn-row", ""));
    const btnRow = el("div", "mn-row");
    btnRow.append(eyeBtn, cpHex);
    cCard.append(btnRow);

    // Quick Emoji & Text tools
    const eCard = el("div", "mn-card mn-stack");
    eCard.append(el("div", "mn-card-title", "Quick Emoji Picker"));
    const eGrid = el("div", "mn-emoji-grid");
    ["✅", "🔥", "🚀", "📌", "💡", "⚡", "🎯", "🧠", "📎", "📝", "⏳", "☕", "📊", "🛠️", "🎉", "⚠️", "❤️", "👍", "🙏", "📧", "📅", "🔔", "🌤️", "🌙"].forEach((em) => {
      const b = el("button", "mn-emoji-btn", em);
      b.type = "button";
      b.addEventListener("click", () => {
        navigator.clipboard?.writeText(em).catch(() => {});
        toast(`Copied ${em}`);
      });
      eGrid.append(b);
    });
    eCard.append(eGrid);

    grid.append(cCard, eCard);
    container.append(grid);
  }

  // -------------------------------------------------------------------
  // New Numa-Inspired Renderers: Music + Synced Lyrics, Files, Screen Time, Founder Mode
  // -------------------------------------------------------------------
  function currentPlaybackPosSec() {
    const np = state.nowPlaying;
    if (!np || !np.active) return 0;
    const base = Number(np.position_sec || 0);
    if (String(np.status || "").toLowerCase() !== "playing" || !state.nowPlayingFetchedAtMs) {
      return base;
    }
    const elapsed = Math.max(0, (Date.now() - state.nowPlayingFetchedAtMs) / 1000);
    const dur = Number(np.duration_sec || 0);
    return dur > 0 ? Math.min(dur, base + elapsed) : base + elapsed;
  }

  function renderMusicInto(container) {
    container.replaceChildren();
    const np = state.nowPlaying;
    const grid = el("div", "mn-grid-2");

    // Left: Now Playing Card + Controls
    const left = el("div", "mn-card mn-stack");
    const head = el("div", "mn-card-title");
    head.append(el("span", "", "Now Playing (Real-time Windows SMTC)"));
    const refBtn = el("button", "mn-btn", "↻");
    refBtn.type = "button";
    refBtn.addEventListener("click", () => loadNowPlaying(true));
    head.append(refBtn);
    left.append(head);

    if (!np || !np.active) {
      left.append(
        el("div", "mn-metric-big", "Nothing playing"),
        el("p", "muted small", "Play music or video in Spotify, Chrome, Edge, YouTube, or VLC to see live track info and synced lyrics here.")
      );
    } else {
      const playing = String(np.status || "").toLowerCase() === "playing";
      const tRow = el("div", "mn-row");
      if (playing) {
        const eq = el("span", "mn-eq");
        eq.append(el("span"), el("span"), el("span"));
        tRow.append(eq);
      }
      tRow.append(el("span", playing ? "mn-badge-inline" : "mn-badge-inline mn-badge-muted", np.status || "Active"));
      if (np.app) tRow.append(el("span", "mn-metric-sub", np.app));
      left.append(
        tRow,
        el("div", "mn-metric-big", np.title || "Untitled Track"),
        el("div", "mn-metric-sub", [np.artist, np.album].filter(Boolean).join(" · ") || "Unknown artist")
      );

      const pos = currentPlaybackPosSec();
      const dur = Number(np.duration_sec || 0);
      const track = el("div", "mn-music-progress-track");
      const fill = el("div", "mn-music-progress-fill");
      fill.style.width = `${dur > 0 ? Math.min(100, (pos / dur) * 100) : 0}%`;
      track.append(fill);
      const timeRow = el("div", "mn-row");
      timeRow.append(el("span", "mn-metric-sub", fmtMMSS(pos)), el("span", "mn-metric-sub", dur > 0 ? fmtMMSS(dur) : "--:--"));
      left.append(track, timeRow);
    }

    const ctlRow = el("div", "mn-media-btns");
    [
      ["prev", "⏮"],
      ["play_pause", "⏯"],
      ["next", "⏭"],
      ["volume_down", "🔉"],
      ["volume_mute", "🔇"],
      ["volume_up", "🔊"],
    ].forEach(([act, icon]) => {
      const b = el("button", "mn-btn", icon);
      b.type = "button";
      b.title = act.replace("_", " ");
      b.addEventListener("click", async () => {
        await sendMediaAction(act);
        setTimeout(() => loadNowPlaying(true), 350);
      });
      ctlRow.append(b);
    });
    left.append(ctlRow);

    // Right: Synced Lyrics
    const right = el("div", "mn-card mn-stack");
    const lHead = el("div", "mn-card-title");
    const lyr = np?.lyrics;
    lHead.append(
      el("span", "", lyr?.synced ? "Synced Lyrics (LRCLIB)" : "Lyrics"),
      el("span", "mn-badge-inline" + (lyr?.synced ? "" : " mn-badge-muted"), lyr?.synced ? "SYNCED" : (lyr?.found ? "PLAIN" : "NONE"))
    );
    right.append(lHead);

    if (!np || !np.active) {
      right.append(el("p", "muted small", "Synced lyrics load automatically whenever a track is playing."));
    } else if (lyr?.synced && Array.isArray(lyr.lines) && lyr.lines.length) {
      const box = el("div", "mn-lyrics-box");
      const pos = currentPlaybackPosSec();
      let activeIdx = 0;
      for (let i = 0; i < lyr.lines.length; i += 1) {
        if (Number(lyr.lines[i].time_sec || 0) <= pos + 0.35) activeIdx = i;
        else break;
      }
      lyr.lines.forEach((ln, idx) => {
        const cls = idx === activeIdx ? "mn-lyric-line active" : Math.abs(idx - activeIdx) === 1 ? "mn-lyric-line near" : "mn-lyric-line";
        const p = el("div", cls, ln.text);
        box.append(p);
      });
      right.append(box);
    } else if (lyr?.plain_lyrics) {
      const box = el("div", "mn-lyrics-box");
      box.append(el("pre", "mn-lyrics-plain", lyr.plain_lyrics.slice(0, 4000)));
      right.append(box);
    } else {
      right.append(el("p", "muted small", "No synced lyrics found for this track on LRCLIB."));
    }

    grid.append(left, right);
    container.append(grid);
  }

  function renderFilesInto(container) {
    container.replaceChildren();
    const f = state.filesData;
    const grid = el("div", "mn-grid-2");

    // Left: Currently Open Windows
    const left = el("div", "mn-card mn-stack");
    const lHead = el("div", "mn-card-title");
    lHead.append(el("span", "", "Currently Open Windows"));
    const refBtn = el("button", "mn-btn", "↻");
    refBtn.type = "button";
    refBtn.addEventListener("click", () => loadFilesData());
    lHead.append(refBtn);
    left.append(lHead);

    const wins = f?.open_windows || [];
    if (!wins.length) {
      left.append(el("p", "muted small", "No active desktop windows reported."));
    } else {
      wins.slice(0, 10).forEach((w) => {
        const row = el("div", `mn-file-row${w.is_foreground ? " fg" : ""}`);
        const meta = el("div", "mn-file-meta");
        meta.append(
          el("span", "mn-file-name", w.title),
          el("span", "mn-metric-sub", `${w.display_app}${w.is_foreground ? " · Active" : ""}`)
        );
        row.append(meta);
        left.append(row);
      });
    }

    // Right: Recently Opened Files
    const right = el("div", "mn-card mn-stack");
    right.append(el("div", "mn-card-title", "Recently Opened Files"));
    const files = f?.recent_files || [];
    if (!files.length) {
      right.append(el("p", "muted small", "No recent files detected yet."));
    } else {
      files.slice(0, 12).forEach((it) => {
        const row = el("div", "mn-file-row");
        const meta = el("div", "mn-file-meta");
        meta.append(
          el("span", "mn-file-name", `📄 ${it.name}`),
          el("span", "mn-metric-sub", `${it.source} · ${fmtBytes(it.size_bytes)} · ${it.modified_at}`)
        );
        const acts = el("div", "mn-row");
        const openBtn = el("button", "mn-btn", "Open");
        openBtn.type = "button";
        openBtn.addEventListener("click", () => openTrackedFile(it.path, false));
        const revBtn = el("button", "mn-btn", "Folder");
        revBtn.type = "button";
        revBtn.addEventListener("click", () => openTrackedFile(it.path, true));
        acts.append(openBtn, revBtn);
        row.append(meta, acts);
        right.append(row);
      });
    }

    grid.append(left, right);
    container.append(grid);
  }

  function renderScreenTimeInto(container) {
    container.replaceChildren();
    const st = state.screenTime;
    const grid = el("div", "mn-grid-2");

    const left = el("div", "mn-card mn-stack");
    const head = el("div", "mn-card-title");
    const seg = el("div", "mn-seg");
    [
      ["today", "Today"],
      ["7d", "7 days"],
    ].forEach(([pk, lbl]) => {
      const b = el("button", `mn-seg-btn${state.screenTimePeriod === pk ? " active" : ""}`, lbl);
      b.type = "button";
      b.addEventListener("click", () => loadScreenTime(pk));
      seg.append(b);
    });
    head.append(el("span", "", "Screen Time"), seg);
    left.append(head);

    if (!st) {
      left.append(el("p", "muted small", "Loading real-time foreground app usage…"));
    } else {
      left.append(
        el("div", "mn-metric-big", st.total_formatted || "0s"),
        el("div", "mn-metric-sub", st.current_app ? `Active: ${st.current_app.display_name}` : (st.tracking_enabled ? "Tracking active foreground window every 5s" : "Tracking paused in Settings"))
      );
      const list = el("div", "mn-bar-list");
      if (!st.apps?.length) {
        list.append(el("p", "muted small", "App usage populates automatically as you work across Windows apps."));
      } else {
        st.apps.slice(0, 7).forEach((app) => {
          const row = el("div", "mn-bar-row");
          const fill = el("div", "mn-bar-fill");
          fill.style.width = `${Math.max(4, Math.min(100, app.share_pct || 0))}%`;
          row.append(fill, el("span", "", app.display_name), el("span", "mn-metric-sub", `${app.formatted} · ${Math.round(app.share_pct || 0)}%`));
          list.append(row);
        });
      }
      left.append(list);
    }

    const right = el("div", "mn-card mn-stack");
    right.append(el("div", "mn-card-title", "Last 7 Days"));
    const days = st?.daily_totals || [];
    const maxSec = Math.max(60, ...days.map((d) => Number(d.seconds || 0)));
    const cols = el("div", "mn-st-days");
    days.forEach((d, idx) => {
      const col = el("div", `mn-st-day-col${idx === days.length - 1 ? " today" : ""}`);
      const bar = el("div", "mn-st-day-bar");
      bar.style.height = `${Math.max(5, Math.round((Number(d.seconds || 0) / maxSec) * 76))}px`;
      bar.title = `${d.day}: ${d.minutes}m`;
      col.append(bar, el("span", "mn-st-day-lbl", d.label));
      cols.append(col);
    });
    right.append(cols);

    grid.append(left, right);
    container.append(grid);
  }

  function renderFounderInto(container) {
    container.replaceChildren();
    const wrap = el("div", "mn-stack");
    const topBar = el("div", "mn-row");
    const seg = el("div", "mn-seg");
    [
      ["today", "Today"],
      ["7d", "7 days"],
      ["30d", "30 days"],
    ].forEach(([pk, lbl]) => {
      const b = el("button", `mn-seg-btn${state.founderRevenuePeriod === pk ? " active" : ""}`, lbl);
      b.type = "button";
      b.addEventListener("click", () => {
        state.founderRevenuePeriod = pk;
        state.founderWebPeriod = pk;
        loadFounderData(true);
      });
      seg.append(b);
    });
    const refBtn = el("button", "mn-btn", "↻ Refresh Live");
    refBtn.type = "button";
    refBtn.addEventListener("click", () => loadFounderData(true));
    topBar.append(el("strong", "", "Founder Mode"), seg, refBtn);
    wrap.append(topBar);

    const grid = el("div", "mn-founder-grid");

    // 1. Revenue Card (Stripe / Polar)
    const rev = state.founderRevenue;
    const revCard = el("div", "mn-card mn-stack");
    const rHead = el("div", "mn-card-title");
    rHead.append(
      el("span", "", `Revenue${rev?.provider ? ` (${rev.provider})` : ""}`),
      el("span", rev?.configured && rev?.status === "connected" ? "mn-badge-inline" : "mn-badge-inline mn-badge-muted", rev?.configured ? rev.status.toUpperCase() : "SETUP")
    );
    revCard.append(rHead);
    if (!rev?.configured || state.founderEditingRev) {
      const form = el("form", "mn-stack");
      const pSel = el("select", "mn-select");
      [["stripe", "Stripe (read-only key)"], ["polar", "Polar (access token)"]].forEach(([v, l]) => {
        const o = el("option", "", l);
        o.value = v;
        pSel.append(o);
      });
      const kInp = el("input", "mn-input");
      kInp.type = "password";
      kInp.placeholder = "Paste encrypted API key…";
      kInp.required = true;
      const saveRow = el("div", "mn-row");
      const sBtn = el("button", "mn-btn mn-btn-primary", "Connect");
      sBtn.type = "submit";
      saveRow.append(sBtn);
      if (state.founderEditingRev) {
        const cBtn = el("button", "mn-btn", "Cancel");
        cBtn.type = "button";
        cBtn.addEventListener("click", () => {
          state.founderEditingRev = false;
          renderActiveSurfaces();
        });
        saveRow.append(cBtn);
      }
      form.append(pSel, kInp, saveRow);
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        try {
          await api("/api/v1/notch/founder/revenue/config", {
            method: "PUT",
            body: JSON.stringify({ provider: pSel.value, api_key: kInp.value.trim() }),
          });
          state.founderEditingRev = false;
          toast("Revenue key encrypted & saved.");
          await loadFounderData(true);
        } catch (err) {
          toast(err.message);
        }
      });
      revCard.append(el("p", "muted small", "Keys are stored encrypted locally via Windows DPAPI and never leave your PC."), form);
    } else {
      revCard.append(
        el("div", "mn-metric-big", `${rev.currency} ${Number(rev.period_amount || 0).toFixed(2)}`),
        el("div", "mn-metric-sub", `Today: ${rev.currency} ${Number(rev.today_amount || 0).toFixed(2)} · ${rev.sales_count || 0} sale(s)`)
      );
      if (rev.error) revCard.append(el("p", "mn-health-warn", rev.error));
      const rActs = el("div", "mn-row");
      const chBtn = el("button", "mn-btn", "Change");
      chBtn.type = "button";
      chBtn.addEventListener("click", () => {
        state.founderEditingRev = true;
        renderActiveSurfaces();
      });
      const dcBtn = el("button", "mn-btn mn-btn-danger", "Disconnect");
      dcBtn.type = "button";
      dcBtn.addEventListener("click", async () => {
        await api("/api/v1/notch/founder/revenue/config", { method: "DELETE" });
        await loadFounderData(true);
      });
      rActs.append(chBtn, dcBtn);
      revCard.append(rActs);
    }

    // 2. Website Analytics (Plausible / Umami)
    const web = state.founderWeb;
    const webCard = el("div", "mn-card mn-stack");
    const wHead = el("div", "mn-card-title");
    wHead.append(
      el("span", "", `Web Analytics${web?.provider ? ` (${web.provider})` : ""}`),
      el("span", web?.configured && web?.status === "connected" ? "mn-badge-inline" : "mn-badge-inline mn-badge-muted", web?.configured ? web.status.toUpperCase() : "SETUP")
    );
    webCard.append(wHead);
    if (!web?.configured || state.founderEditingWeb) {
      const form = el("form", "mn-stack");
      const pSel = el("select", "mn-select");
      [["plausible", "Plausible Analytics"], ["umami", "Umami Analytics"]].forEach(([v, l]) => {
        const o = el("option", "", l);
        o.value = v;
        pSel.append(o);
      });
      const sInp = el("input", "mn-input");
      sInp.placeholder = "Site domain / ID (e.g. mysite.com)";
      sInp.required = true;
      const kInp = el("input", "mn-input");
      kInp.type = "password";
      kInp.placeholder = "API Key / Token";
      kInp.required = true;
      const uInp = el("input", "mn-input");
      uInp.placeholder = "Base URL (optional self-hosted)";
      const saveRow = el("div", "mn-row");
      const sBtn = el("button", "mn-btn mn-btn-primary", "Connect");
      sBtn.type = "submit";
      saveRow.append(sBtn);
      form.append(pSel, sInp, kInp, uInp, saveRow);
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        try {
          await api("/api/v1/notch/founder/web-analytics/config", {
            method: "PUT",
            body: JSON.stringify({ provider: pSel.value, site_id: sInp.value.trim(), api_key: kInp.value.trim(), base_url: uInp.value.trim() }),
          });
          state.founderEditingWeb = false;
          toast("Web analytics connected.");
          await loadFounderData(true);
        } catch (err) {
          toast(err.message);
        }
      });
      webCard.append(form);
    } else {
      webCard.append(
        el("div", "mn-metric-big", `${web.visitors || 0} visitors`),
        el("div", "mn-metric-sub", `${web.pageviews || 0} pageviews · ${web.bounce_rate || 0}% bounce · ${web.visit_duration_sec || 0}s avg`)
      );
      if (web.error) webCard.append(el("p", "mn-health-warn", web.error));
      const wActs = el("div", "mn-row");
      const dcBtn = el("button", "mn-btn mn-btn-danger", "Disconnect");
      dcBtn.type = "button";
      dcBtn.addEventListener("click", async () => {
        await api("/api/v1/notch/founder/web-analytics/config", { method: "DELETE" });
        await loadFounderData(true);
      });
      wActs.append(dcBtn);
      webCard.append(wActs);
    }

    // 3. Claude Code & AI Usage Snapshot
    const aiCard = el("div", "mn-card mn-stack");
    aiCard.append(el("div", "mn-card-title", "Claude Code & AI Usage"));
    const p = state.pulse;
    if (p) {
      const t = p.today || {};
      aiCard.append(
        el("div", "mn-metric-big", `${fmtTokens(t.tokens)} tokens`),
        el("div", "mn-metric-sub", `${t.messages || 0} msgs · ${t.tool_calls || 0} tools · ${t.streak_days || 0}d streak`),
        el("div", "mn-metric-sub", p.claude_code_available ? `Claude Code logs: ${p.claude_files_scanned} session file(s)` : "No ~/.claude/projects logs detected")
      );
    }
    const openPulse = el("button", "mn-btn mn-btn-primary", "Open 16-Week Heatmap");
    openPulse.type = "button";
    openPulse.addEventListener("click", () => {
      state.activeTab = "pulse";
      loadAiPulse(state.pulseWindow, "claude_code");
      renderNotch();
    });
    aiCard.append(openPulse);

    grid.append(revCard, webCard, aiCard);
    wrap.append(grid);
    container.append(wrap);
  }

  function renderOverviewMediaAndScreenTimeInto(container) {
    container.replaceChildren();
    const grid = el("div", "mn-grid-2");
    const mBox = el("div");
    const stBox = el("div");
    renderMusicInto(mBox);
    renderScreenTimeInto(stBox);
    grid.append(mBox, stBox);
    container.append(grid);
  }

  function renderDesktopClipboardToolsInto(container) {
    container.replaceChildren();
    const wrap = el("div", "mn-stack");
    const tabs = el("div", "mn-seg");
    if (!state.dtToolTab) state.dtToolTab = "files";
    [
      ["files", "Windows & Files"],
      ["music", "Music & Lyrics"],
      ["clipboard", "Clipboard History"],
      ["shelf", "Drop Shelf"],
      ["converter", "Image Converter"],
      ["colors", "Color & Emoji"],
    ].forEach(([k, lbl]) => {
      const b = el("button", `mn-seg-btn${state.dtToolTab === k ? " active" : ""}`, lbl);
      b.type = "button";
      b.addEventListener("click", () => {
        state.dtToolTab = k;
        if (k === "files") loadFilesData();
        if (k === "music") loadNowPlaying(true);
        if (k === "clipboard") loadClipboard(true);
        if (k === "shelf") loadShelf();
        renderDesktopClipboardToolsInto(container);
      });
      tabs.append(b);
    });
    const body = el("div");
    wrap.append(tabs, body);
    container.append(wrap);
    if (state.dtToolTab === "files") renderFilesInto(body);
    else if (state.dtToolTab === "music") renderMusicInto(body);
    else if (state.dtToolTab === "clipboard") renderClipboardInto(body);
    else if (state.dtToolTab === "shelf") renderShelfInto(body);
    else if (state.dtToolTab === "converter") renderConverterInto(body);
    else renderColorsAndTextInto(body);
  }

  // -------------------------------------------------------------------
  // Floating Top-Center Command Notch
  // -------------------------------------------------------------------
  const NOTCH_TABS = [
    ["system", "System Monitor", "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z"],
    ["music", "Music & Synced Lyrics", "M9 18V5l12-2v13M9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0M21 16a3 3 0 1 1-6 0 3 3 0 0 1 6 0"],
    ["files", "Open Windows & Recent Files", "M3 7v10a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-6l-2-2H5a2 2 0 0 0-2 2z"],
    ["screentime", "Screen Time", "M12 2a10 10 0 1 0 10 10A10 10 0 0 0 12 2zm0 4v6l4 2"],
    ["weather", "Weather", "M12 2v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M2 12h2m16 0h2M6 12a6 6 0 1 1 12 0"],
    ["pulse", "AI & Claude Code Pulse", "M13 2 3 14h7l-1 8 10-12h-7z"],
    ["founder", "Founder Mode (Revenue & Web)", "M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"],
    ["analytics", "Workspace Analytics", "M3 12h4l3-7 4 14 3-7h4"],
    ["focus", "Focus Timer & Keep-Awake", "M18 8h1a4 4 0 0 1 0 8h-1M2 8h16v9a4 4 0 0 1-4 4H6a4 4 0 0 1-4-4z"],
    ["clipboard", "Clipboard History", "M9 2h6v4H9zM5 4h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z"],
    ["shelf", "Drop Shelf", "M12 3v12m0 0-4-4m4 4 4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"],
    ["converter", "Image Converter", "M4 4h16v16H4zM4 15l4-4 4 4 5-5 3 3"],
    ["scratchpad", "Scratchpad", "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6"],
    ["colors", "Color & Emoji", "M12 3a9 9 0 1 0 0 18c1.5 0 2-1 2-2s-1-2 0-3 2-1 3-1a4 4 0 0 0 4-4c0-4.4-4-8-9-8z"],
  ];

  function renderNotch() {
    const root = document.getElementById("marda-notch-root");
    const appShell = document.getElementById("app-view");
    if (!root) return;
    root.dataset.notchTheme = state.prefs.notch_theme || "minimal";
    root.dataset.notchScale = state.prefs.notch_scale || "default";
    const enabled = Boolean(state.prefs.notch_enabled);
    root.hidden = !enabled;
    if (appShell) appShell.classList.toggle("has-notch", enabled);
    if (!enabled) return;

    if (!state.expanded) {
      root.replaceChildren();
      const pill = el("button", "marda-notch-pill");
      pill.type = "button";
      pill.title = "Open MARDA Command Notch (Alt+N)";
      const nowStr = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      pill.append(el("span", "marda-notch-pill-dot"));
      if (state.prefs.notch_tagline) {
        pill.append(el("span", "marda-notch-pill-tag", state.prefs.notch_tagline), el("span", "marda-notch-pill-sep", "·"));
      }
      pill.append(el("span", "", nowStr));
      if (state.nowPlaying?.active && state.nowPlaying.title) {
        const playing = String(state.nowPlaying.status || "").toLowerCase() === "playing";
        pill.append(el("span", "marda-notch-pill-sep", "·"));
        if (playing) {
          const eq = el("span", "mn-eq");
          eq.append(el("span"), el("span"), el("span"));
          pill.append(eq);
        }
        pill.append(el("span", "marda-notch-pill-track", state.nowPlaying.title));
      }
      if (state.weather?.ok && state.weather.current) {
        pill.append(
          el("span", "marda-notch-pill-sep", "·"),
          el("span", "", `${weatherEmoji(state.weather.current.icon)} ${state.weather.current.temp}°`)
        );
      }
      if (state.system) {
        pill.append(
          el("span", "marda-notch-pill-sep", "·"),
          el("span", "", `CPU ${Math.round(state.system.cpu_pct)}%`)
        );
        if (state.system.battery_pct !== null && state.system.battery_pct !== undefined) {
          pill.append(
            el("span", "marda-notch-pill-sep", "·"),
            el("span", "", `${state.system.battery_pct}%${state.system.ac_power ? "⚡" : ""}`)
          );
        }
        if (state.system.keep_awake_active) {
          pill.append(el("span", "marda-notch-pill-awake", "☕"));
        }
      }
      if (state.timer.running) {
        const tText = state.timer.mode === "stopwatch" ? fmtMMSS(state.timer.elapsedSec) : fmtMMSS(state.timer.remainingSec);
        pill.append(el("span", "marda-notch-pill-focus", `⏱ ${tText}`));
      }
      pill.addEventListener("click", () => toggleNotch(true));
      root.append(pill);
      return;
    }

    const existingPanel = root.querySelector(".marda-notch-panel");
    const batLabel = state.system?.battery_pct !== null && state.system?.battery_pct !== undefined
      ? `${state.system.battery_pct}%${state.system.ac_power ? " ⚡" : ""}`
      : "AC";

    const renderBodyInto = (bodyEl) => {
      bodyEl.replaceChildren();
      if (state.activeTab === "system") renderSystemInto(bodyEl, { includeMedia: true });
      else if (state.activeTab === "music") renderMusicInto(bodyEl);
      else if (state.activeTab === "files") renderFilesInto(bodyEl);
      else if (state.activeTab === "screentime") renderScreenTimeInto(bodyEl);
      else if (state.activeTab === "weather") renderWeatherInto(bodyEl);
      else if (state.activeTab === "pulse") renderAiPulseInto(bodyEl);
      else if (state.activeTab === "founder") renderFounderInto(bodyEl);
      else if (state.activeTab === "analytics") renderAnalyticsInto(bodyEl);
      else if (state.activeTab === "focus") renderFocusInto(bodyEl);
      else if (state.activeTab === "clipboard") renderClipboardInto(bodyEl);
      else if (state.activeTab === "shelf") renderShelfInto(bodyEl);
      else if (state.activeTab === "converter") renderConverterInto(bodyEl);
      else if (state.activeTab === "scratchpad") renderScratchpadInto(bodyEl);
      else if (state.activeTab === "colors") renderColorsAndTextInto(bodyEl);
    };

    if (existingPanel) {
      const batText = existingPanel.querySelector(".marda-notch-bat-pill span:last-child");
      if (batText) batText.textContent = batLabel;
      existingPanel.querySelectorAll(".marda-notch-tab").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.notchTab === state.activeTab);
      });
      const existingBody = existingPanel.querySelector(".marda-notch-body");
      if (existingBody) renderBodyInto(existingBody);
      return;
    }

    root.replaceChildren();
    const panel = el("div", "marda-notch-panel");
    const bar = el("div", "marda-notch-bar");
    const tabs = el("div", "marda-notch-tabs");
    NOTCH_TABS.forEach(([key, label, path]) => {
      const btn = el("button", `marda-notch-tab${state.activeTab === key ? " active" : ""}`);
      btn.type = "button";
      btn.dataset.notchTab = key;
      btn.title = label;
      btn.setAttribute("aria-label", label);
      btn.append(iconSvg(path));
      btn.addEventListener("click", () => {
        state.activeTab = key;
        if (key === "system") loadSystem();
        if (key === "music") loadNowPlaying(true);
        if (key === "files") loadFilesData();
        if (key === "screentime") loadScreenTime(state.screenTimePeriod);
        if (key === "weather") loadWeather(false);
        if (key === "pulse") loadAiPulse(state.pulseWindow, state.pulseSource);
        if (key === "founder") loadFounderData(false);
        if (key === "analytics") loadAnalytics(state.analyticsPeriod);
        if (key === "clipboard") loadClipboard(true);
        if (key === "shelf") loadShelf();
        if (key === "scratchpad") loadScratchpad();
        if (key === "focus") loadFocusSessions();
        renderNotch();
      });
      tabs.append(btn);
    });

    const right = el("div", "marda-notch-bar-right");
    const batPill = el("span", "marda-notch-bat-pill");
    batPill.append(el("span", "marda-notch-bat-dot"), el("span", "", batLabel));

    const themeBtn = el("button", "marda-notch-icon-btn", "◐");
    themeBtn.type = "button";
    themeBtn.title = "Switch Notch theme (Minimal / Playful / Neon / Warm / Frosted)";
    themeBtn.addEventListener("click", async () => {
      const order = ["minimal", "playful", "neon", "warm", "frosted"];
      const next = order[(order.indexOf(state.prefs.notch_theme) + 1) % order.length];
      await savePreferences({ notch_theme: next });
    });

    const closeBtn = el("button", "marda-notch-icon-btn", "✕");
    closeBtn.type = "button";
    closeBtn.title = "Collapse (Esc / Alt+N)";
    closeBtn.addEventListener("click", () => toggleNotch(false));

    right.append(batPill, themeBtn, closeBtn);
    bar.append(tabs, right);

    const body = el("div", "marda-notch-body");
    renderBodyInto(body);

    panel.append(bar, body);
    root.append(panel);
  }

  function renderSettingsMount() {
    const mount = document.getElementById("marda-notch-settings-mount");
    if (!mount) return;
    mount.replaceChildren();

    const row1 = el("div", "pi-row");
    const enLbl = el("label", "sh-check-inline");
    const enChk = el("input");
    enChk.type = "checkbox";
    enChk.checked = Boolean(state.prefs.notch_enabled);
    enChk.addEventListener("change", () => savePreferences({ notch_enabled: enChk.checked }));
    enLbl.append(enChk, document.createTextNode(" Show floating Command Notch (Alt+N)"));

    const clipLbl = el("label", "sh-check-inline");
    const clipChk = el("input");
    clipChk.type = "checkbox";
    clipChk.checked = Boolean(state.prefs.clipboard_capture_enabled);
    clipChk.addEventListener("change", () => savePreferences({ clipboard_capture_enabled: clipChk.checked }));
    clipLbl.append(clipChk, document.createTextNode(" Clipboard History"));

    const stLbl = el("label", "sh-check-inline");
    const stChk = el("input");
    stChk.type = "checkbox";
    stChk.checked = Boolean(state.prefs.screen_time_enabled);
    stChk.addEventListener("change", () => savePreferences({ screen_time_enabled: stChk.checked }));
    stLbl.append(stChk, document.createTextNode(" Screen Time Tracker"));
    row1.append(enLbl, clipLbl, stLbl);

    const row2 = el("div", "pi-row");
    const cityInp = el("input");
    cityInp.value = state.prefs.weather_city;
    cityInp.placeholder = "Weather city";
    const unitSel = el("select");
    ["C", "F"].forEach((u) => {
      const o = el("option", "", `°${u}`);
      o.value = u;
      if (state.prefs.weather_unit === u) o.selected = true;
      unitSel.append(o);
    });
    const themeSel = el("select");
    [
      ["minimal", "Theme: Minimal Obsidian"],
      ["playful", "Theme: Playful Aurora"],
      ["neon", "Theme: Cyber Neon"],
      ["warm", "Theme: Warm Espresso"],
      ["frosted", "Theme: Frosted Glass"],
    ].forEach(([val, lbl]) => {
      const o = el("option", "", lbl);
      o.value = val;
      if (state.prefs.notch_theme === val) o.selected = true;
      themeSel.append(o);
    });
    const scaleSel = el("select");
    [
      ["compact", "Scale: Compact"],
      ["default", "Scale: Default"],
      ["large", "Scale: Large"],
    ].forEach(([val, lbl]) => {
      const o = el("option", "", lbl);
      o.value = val;
      if (state.prefs.notch_scale === val) o.selected = true;
      scaleSel.append(o);
    });
    row2.append(cityInp, unitSel, themeSel, scaleSel);

    const row3 = el("div", "pi-row");
    const tagInp = el("input");
    tagInp.value = state.prefs.notch_tagline || "";
    tagInp.maxLength = 48;
    tagInp.placeholder = "Optional closed-notch tagline (e.g. Deep Focus)";
    const saveBtn = el("button", "button button-secondary", "Apply Notch Settings");
    saveBtn.type = "button";
    saveBtn.addEventListener("click", async () => {
      await savePreferences({
        weather_city: cityInp.value.trim() || "Addis Ababa",
        weather_unit: unitSel.value,
        notch_theme: themeSel.value,
        notch_scale: scaleSel.value,
        notch_tagline: tagInp.value.trim(),
      });
      await loadWeather(true);
      toast("Command Notch settings saved.");
    });
    row3.append(tagInp, saveBtn);
    mount.append(row1, row2, row3);
  }

  function renderActiveSurfaces() {
    renderNotch();
    const sec = window.mardaActiveSection || "overview";
    if (sec === "overview") {
      const stmEl = document.getElementById("marda-ov-screentime-music");
      const sysEl = document.getElementById("marda-ov-system");
      const wEl = document.getElementById("marda-ov-weather");
      const pEl = document.getElementById("marda-ov-ai-pulse");
      const aEl = document.getElementById("marda-ov-analytics");
      if (stmEl) renderOverviewMediaAndScreenTimeInto(stmEl);
      if (sysEl) renderSystemInto(sysEl, { includeMedia: false });
      if (wEl) renderWeatherInto(wEl);
      if (pEl) renderAiPulseInto(pEl);
      if (aEl) renderAnalyticsInto(aEl);
    } else if (sec === "desktop") {
      const sm = document.getElementById("marda-dt-system-media");
      const ct = document.getElementById("marda-dt-clipboard-tools");
      if (sm) renderSystemInto(sm, { includeMedia: true });
      if (ct) renderDesktopClipboardToolsInto(ct);
    } else if (sec === "settings") {
      renderSettingsMount();
    }
  }

  // -------------------------------------------------------------------
  // Data Loaders & Actions
  // -------------------------------------------------------------------
  async function loadPreferences() {
    try {
      state.prefs = await api("/api/v1/notch/preferences");
      scheduleWaterReminder();
    } catch (_err) {
      // keep defaults
    }
  }

  async function savePreferences(patch) {
    try {
      state.prefs = await api("/api/v1/notch/preferences", {
        method: "PUT",
        body: JSON.stringify(patch),
      });
      scheduleWaterReminder();
      renderActiveSurfaces();
    } catch (err) {
      toast(`Preference error: ${err.message}`);
    }
  }

  async function loadSystem() {
    try {
      state.system = await api("/api/v1/notch/system");
      renderActiveSurfaces();
    } catch (_err) {
      // ignore transient poll errors
    }
  }

  async function loadWeather(force = false) {
    try {
      const q = force ? "?refresh=true" : "";
      state.weather = await api(`/api/v1/notch/weather${q}`);
      renderActiveSurfaces();
    } catch (_err) {
      // keep previous
    }
  }

  async function saveWeatherLocation(city, unit) {
    try {
      state.weather = await api("/api/v1/notch/weather/config", {
        method: "PUT",
        body: JSON.stringify({ city, unit }),
      });
      state.prefs.weather_city = city;
      state.prefs.weather_unit = unit;
      renderActiveSurfaces();
    } catch (err) {
      toast(`Weather error: ${err.message}`);
    }
  }

  async function loadAiPulse(win = state.pulseWindow, source = state.pulseSource) {
    state.pulseWindow = win;
    state.pulseSource = source;
    try {
      state.pulse = await api(
        `/api/v1/notch/ai-pulse?project_window=${encodeURIComponent(win)}&source=${encodeURIComponent(source)}`
      );
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function loadNowPlaying(includeLyrics = true) {
    try {
      state.nowPlaying = await api(`/api/v1/notch/now-playing?include_lyrics=${includeLyrics ? "true" : "false"}`);
      state.nowPlayingFetchedAtMs = Date.now();
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function loadFilesData() {
    try {
      state.filesData = await api("/api/v1/notch/files?limit=25");
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function openTrackedFile(filePath, reveal = false) {
    try {
      const res = await api("/api/v1/notch/files/open", {
        method: "POST",
        body: JSON.stringify({ file_path: filePath, reveal_in_explorer: reveal }),
      });
      if (!res.ok) toast(res.error || "Could not open file.");
      else toast(reveal ? `Revealed ${res.name}` : `Opened ${res.name}`);
      await loadFilesData();
    } catch (err) {
      toast(err.message);
    }
  }

  async function loadScreenTime(period = state.screenTimePeriod) {
    state.screenTimePeriod = period;
    try {
      state.screenTime = await api(`/api/v1/notch/screen-time?period=${encodeURIComponent(period)}`);
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function loadFounderData(refresh = false) {
    try {
      const [rev, web] = await Promise.all([
        api(`/api/v1/notch/founder/revenue?period=${encodeURIComponent(state.founderRevenuePeriod)}&refresh=${refresh ? "true" : "false"}`),
        api(`/api/v1/notch/founder/web-analytics?period=${encodeURIComponent(state.founderWebPeriod)}&refresh=${refresh ? "true" : "false"}`),
      ]);
      if (rev?.latest_sale_id && state.founderLastSaleId && rev.latest_sale_id !== state.founderLastSaleId) {
        playGentleChime();
        toast(`💰 New sale: ${rev.currency} ${rev.recent_sales?.[0]?.amount ?? ""}`);
      }
      if (rev?.latest_sale_id) state.founderLastSaleId = rev.latest_sale_id;
      state.founderRevenue = rev;
      state.founderWeb = web;
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function loadAnalytics(period = state.analyticsPeriod) {
    state.analyticsPeriod = period;
    try {
      state.analytics = await api(`/api/v1/notch/analytics?period=${encodeURIComponent(period)}`);
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function loadClipboard(poll = true) {
    try {
      const params = new URLSearchParams({ poll: poll ? "true" : "false" });
      if (state.clipboardSearch.trim()) params.set("search", state.clipboardSearch.trim());
      state.clipboard = await api(`/api/v1/notch/clipboard?${params.toString()}`);
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function loadShelf() {
    try {
      state.shelf = await api("/api/v1/notch/shelf");
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function loadScratchpad() {
    try {
      state.scratchpad = await api("/api/v1/notch/scratchpad");
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function loadFocusSessions() {
    try {
      state.focusSessions = await api("/api/v1/notch/focus-sessions");
      renderActiveSurfaces();
    } catch (_err) {
      // ignore
    }
  }

  async function sendMediaAction(action) {
    try {
      const res = await api("/api/v1/notch/media", {
        method: "POST",
        body: JSON.stringify({ action }),
      });
      if (!res.ok) toast(res.error || "Media action failed.");
    } catch (err) {
      toast(err.message);
    }
  }

  async function toggleKeepAwake(enabled) {
    try {
      const res = await api("/api/v1/notch/keep-awake", {
        method: "POST",
        body: JSON.stringify({ enabled }),
      });
      if (state.system) state.system.keep_awake_active = res.keep_awake_active;
      toast(res.keep_awake_active ? "Keep-Awake enabled." : "Keep-Awake disabled.");
      renderActiveSurfaces();
    } catch (err) {
      toast(err.message);
    }
  }

  // -------------------------------------------------------------------
  // Focus Timer & Hydration Reminder
  // -------------------------------------------------------------------
  function stopTimerTick() {
    if (state.timer.tickId) {
      window.clearInterval(state.timer.tickId);
      state.timer.tickId = null;
    }
  }

  function startTimerTick() {
    stopTimerTick();
    state.timer.running = true;
    state.timer.tickId = window.setInterval(() => {
      if (state.timer.mode === "stopwatch") {
        state.timer.elapsedSec += 1;
      } else {
        state.timer.remainingSec -= 1;
        state.timer.elapsedSec += 1;
        if (state.timer.remainingSec <= 0) {
          state.timer.remainingSec = 0;
          finishFocusSession("completed");
          return;
        }
      }
      const liveEl = document.getElementById("mn-live-timer-val");
      if (liveEl) {
        liveEl.textContent = state.timer.mode === "stopwatch" ? fmtMMSS(state.timer.elapsedSec) : fmtMMSS(state.timer.remainingSec);
      }
      if (!state.expanded) renderNotch();
    }, 1000);
  }

  async function finishFocusSession(status = "completed") {
    stopTimerTick();
    state.timer.running = false;
    const elapsed = Math.max(1, state.timer.elapsedSec || state.timer.plannedMinutes * 60);
    playGentleChime();
    try {
      await api("/api/v1/notch/focus-sessions", {
        method: "POST",
        body: JSON.stringify({
          mode: state.timer.mode,
          label: state.timer.label,
          planned_minutes: state.timer.plannedMinutes,
          actual_seconds: elapsed,
          status,
        }),
      });
      toast(`Focus session saved (${Math.round(elapsed / 60)}m).`);
      state.timer.remainingSec = state.timer.plannedMinutes * 60;
      state.timer.elapsedSec = 0;
      await Promise.all([loadFocusSessions(), loadAiPulse(state.pulseWindow), loadAnalytics(state.analyticsPeriod)]);
    } catch (err) {
      toast(err.message);
    }
  }

  function scheduleWaterReminder() {
    const mins = Number(state.prefs.water_reminder_minutes || 0);
    state.waterNextAtMs = mins > 0 ? Date.now() + mins * 60 * 1000 : 0;
  }

  function toggleNotch(forceState) {
    state.expanded = typeof forceState === "boolean" ? forceState : !state.expanded;
    if (state.expanded) {
      loadSystem();
      if (state.activeTab === "music") loadNowPlaying(true);
      else if (state.activeTab === "files") loadFilesData();
      else if (state.activeTab === "screentime") loadScreenTime(state.screenTimePeriod);
      else if (state.activeTab === "weather") loadWeather(false);
      else if (state.activeTab === "pulse") loadAiPulse(state.pulseWindow, state.pulseSource);
      else if (state.activeTab === "founder") loadFounderData(false);
      else if (state.activeTab === "analytics") loadAnalytics(state.analyticsPeriod);
      else if (state.activeTab === "clipboard") loadClipboard(true);
      else if (state.activeTab === "shelf") loadShelf();
      else if (state.activeTab === "scratchpad") loadScratchpad();
      else if (state.activeTab === "focus") loadFocusSessions();
    }
    renderNotch();
  }

  function bindGlobalEvents() {
    document.getElementById("topbar-notch-btn")?.addEventListener("click", () => toggleNotch());
    window.addEventListener("keydown", (e) => {
      if (e.altKey && (e.key === "n" || e.key === "N")) {
        e.preventDefault();
        toggleNotch();
      } else if (e.key === "Escape" && state.expanded) {
        toggleNotch(false);
      }
    });
  }

  async function initCommandNotch() {
    if (state.initialized) return;
    state.initialized = true;
    bindGlobalEvents();
    await loadPreferences();
    await Promise.all([
      loadSystem(),
      loadNowPlaying(true),
      loadScreenTime(state.screenTimePeriod),
      loadWeather(false),
      loadAiPulse(state.pulseWindow, state.pulseSource),
      loadAnalytics(state.analyticsPeriod),
      loadFounderData(false),
    ]);
    state.sysPollId = window.setInterval(() => {
      if (document.hidden) return;
      if (state.expanded || window.mardaActiveSection === "overview" || window.mardaActiveSection === "desktop") {
        loadSystem();
      }
      if ((state.expanded && state.activeTab === "music") || (!state.expanded && state.nowPlaying?.active)) {
        loadNowPlaying(true);
      }
      if (state.expanded && state.activeTab === "screentime") {
        loadScreenTime(state.screenTimePeriod);
      }
    }, 5000);
    window.setInterval(() => {
      if (document.hidden) return;
      if (state.expanded && state.activeTab === "music" && String(state.nowPlaying?.status || "").toLowerCase() === "playing") {
        renderNotch();
      }
    }, 1000);
    state.clockTickId = window.setInterval(() => {
      if (state.waterNextAtMs > 0 && Date.now() >= state.waterNextAtMs) {
        playGentleChime();
        toast("💧 Hydration check — grab a glass of water!");
        scheduleWaterReminder();
      }
      if (!state.expanded && !state.timer.running) renderNotch();
    }, 30000);
    state.weatherPollId = window.setInterval(() => {
      if (!document.hidden) {
        loadWeather(false);
        loadFounderData(false);
      }
    }, 600000);
  }

  window.mardaInitCommandNotch = initCommandNotch;
  window.mardaRefreshNotchWidgets = (section) => {
    if (!state.initialized) return;
    if (section === "overview") {
      loadSystem();
      loadNowPlaying(true);
      loadScreenTime(state.screenTimePeriod);
      loadWeather(false);
      loadAiPulse(state.pulseWindow, state.pulseSource);
      loadAnalytics(state.analyticsPeriod);
      loadFounderData(false);
    } else if (section === "desktop") {
      loadSystem();
      loadFilesData();
      loadNowPlaying(true);
      loadClipboard(true);
      loadShelf();
    } else if (section === "settings") {
      renderSettingsMount();
    }
  };
})();
