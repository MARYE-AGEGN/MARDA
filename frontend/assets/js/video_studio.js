(() => {
  "use strict";

  const ANIM_OPTIONS = [
    ["ecg_waveform", "ECG Cardiac Waveform"],
    ["mri_magnetic_coil", "MRI Magnetic Coil & RF"],
    ["ventilator_lung_flow", "Ventilator Lung Airflow"],
    ["ultrasound_beam", "Ultrasound Beam & Doppler"],
    ["ct_xray_gantry", "CT X-Ray Rotating Gantry"],
    ["ppg_optical_sensor", "Pulse Oximeter SpO2 / PPG"],
    ["circuit_signal_flow", "Sensor & Circuit Signal Flow"],
    ["medical_process_steps", "Clinical Process Flow"],
  ];

  const ASPECT_DIMS = {
    "16:9": [1280, 720],
    "9:16": [720, 1280],
    "1:1": [1080, 1080],
  };

  const STYLE_PALETTES = {
    realistic_3d_medical: { bg0: "#061121", bg1: "#0d223f", accent: "#0ea5e9", accent2: "#10b981", text: "#f8fafc", muted: "#cbd5e1" },
    dark_clinical_tech: { bg0: "#070b14", bg1: "#111c33", accent: "#22d3ee", accent2: "#818cf8", text: "#f8fafc", muted: "#94a3b8" },
    blueprint_engineering: { bg0: "#071a38", bg1: "#0c2d61", accent: "#38bdf8", accent2: "#facc15", text: "#f0f9ff", muted: "#bae6fd" },
    clean_white_studio: { bg0: "#0f2035", bg1: "#1b3656", accent: "#38bdf8", accent2: "#34d399", text: "#f8fafc", muted: "#dbeafe" },
  };

  const state = {
    wired: false,
    companies: [],
    projects: [],
    summary: null,
    activeProject: null,
    activeSceneIdx: 0,
    sceneElapsed: 0,
    playing: false,
    rendering: false,
    rafId: null,
    lastFrameTs: 0,
    loadedImages: new Map(),
    audioCtx: null,
    audioDest: null,
    activeAudioEl: null,
    activeAudioSrc: null,
    sceneAudioCache: new Map(),
  };

  const qs = (sel) => document.querySelector(sel);

  function el(tag, className, text) {
    const n = document.createElement(tag);
    if (className) n.className = className;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function toast(msg) {
    if (typeof window.showToast === "function") window.showToast(msg);
  }

  async function api(url, opts = {}) {
    const headers = Object.assign({ Accept: "application/json" }, opts.headers || {});
    let body = opts.body;
    if (body && typeof body === "object" && !(body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    const resp = await fetch(url, Object.assign({ credentials: "same-origin", headers, body }, opts, { headers, body }));
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const j = await resp.json();
        if (j && j.detail) detail = String(j.detail);
      } catch (_e) {
        // ignore
      }
      throw new Error(detail);
    }
    return resp.json();
  }

  // ------------------------------------------------------------------
  // 8 Specialized 30 FPS Biomedical & Engineering Animations
  // ------------------------------------------------------------------
  function drawRoundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function drawBiomedAnimation(ctx, type, x, y, w, h, t, accent, accent2) {
    ctx.save();
    ctx.translate(x, y);
    // Subtle tech frame
    drawRoundRect(ctx, 0, 0, w, h, 16);
    ctx.fillStyle = "rgba(4, 12, 24, 0.56)";
    ctx.fill();
    ctx.strokeStyle = "rgba(148, 163, 184, 0.25)";
    ctx.lineWidth = 1.5;
    ctx.stroke();

    // Grid lines
    ctx.strokeStyle = "rgba(56, 189, 248, 0.08)";
    ctx.lineWidth = 1;
    for (let gx = 40; gx < w; gx += 40) {
      ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, h); ctx.stroke();
    }
    for (let gy = 40; gy < h; gy += 40) {
      ctx.beginPath(); ctx.moveTo(0, gy); ctx.lineTo(w, gy); ctx.stroke();
    }

    const cx = w / 2;
    const cy = h / 2;
    const minSide = Math.min(w, h);

    if (type === "ecg_waveform") {
      const ecgSample = (phase) => {
        const p = ((phase % 1) + 1) % 1;
        if (p > 0.12 && p < 0.22) return -0.14 * Math.sin(((p - 0.12) / 0.1) * Math.PI);
        if (p > 0.28 && p < 0.31) return 0.18 * ((p - 0.28) / 0.03);
        if (p >= 0.31 && p < 0.35) return 0.18 - 1.05 * ((p - 0.31) / 0.04);
        if (p >= 0.35 && p < 0.39) return -0.87 + 1.2 * ((p - 0.35) / 0.04);
        if (p >= 0.39 && p < 0.43) return 0.33 * (1 - (p - 0.39) / 0.04);
        if (p > 0.56 && p < 0.72) return -0.26 * Math.sin(((p - 0.56) / 0.16) * Math.PI);
        return 0;
      };
      ctx.lineWidth = 3.2;
      ctx.strokeStyle = accent2;
      ctx.shadowColor = accent2;
      ctx.shadowBlur = 12;
      ctx.beginPath();
      const base = cy + 8;
      for (let i = 0; i <= w - 40; i += 3) {
        const val = ecgSample(i / 180 - t * 0.75);
        const py = base + val * (minSide * 0.42);
        if (i === 0) ctx.moveTo(20 + i, py);
        else ctx.lineTo(20 + i, py);
      }
      ctx.stroke();
      ctx.shadowBlur = 0;
      // Moving sweep dot
      const sx = 20 + ((t * 140) % (w - 40));
      const sy = base + ecgSample((sx - 20) / 180 - t * 0.75) * (minSide * 0.42);
      ctx.fillStyle = "#ffffff";
      ctx.beginPath(); ctx.arc(sx, sy, 5.5, 0, Math.PI * 2); ctx.fill();
    } else if (type === "mri_magnetic_coil") {
      const r = minSide * 0.32;
      // Rotating field lines
      for (let k = 0; k < 6; k += 1) {
        const a = t * 1.4 + (k * Math.PI) / 3;
        ctx.strokeStyle = k % 2 === 0 ? accent : accent2;
        ctx.globalAlpha = 0.55;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.ellipse(cx, cy, r * (0.45 + (k % 3) * 0.25), r * 0.85, a * 0.25, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
      // Superconducting bore
      ctx.strokeStyle = accent;
      ctx.lineWidth = 10;
      ctx.beginPath(); ctx.arc(cx, cy, r * 0.78, 0, Math.PI * 2); ctx.stroke();
      // Spinning proton vectors
      for (let i = 0; i < 8; i += 1) {
        const ang = (i * Math.PI) / 4;
        const px = cx + Math.cos(ang) * r * 0.36;
        const py = cy + Math.sin(ang) * r * 0.36;
        const precession = t * 3.8 + i * 0.6;
        const tipX = px + Math.cos(precession) * 16;
        const tipY = py + Math.sin(precession) * 16 - 8;
        ctx.strokeStyle = "#fde047";
        ctx.lineWidth = 2.4;
        ctx.beginPath(); ctx.moveTo(px, py); ctx.lineTo(tipX, tipY); ctx.stroke();
        ctx.fillStyle = "#fde047";
        ctx.beginPath(); ctx.arc(tipX, tipY, 3, 0, Math.PI * 2); ctx.fill();
      }
    } else if (type === "ventilator_lung_flow") {
      const breath = 0.5 + 0.5 * Math.sin(t * 2.0);
      const scale = 0.78 + breath * 0.28;
      // Trachea
      ctx.strokeStyle = accent;
      ctx.lineWidth = 8;
      ctx.beginPath(); ctx.moveTo(cx, cy - minSide * 0.35); ctx.lineTo(cx, cy - minSide * 0.12); ctx.stroke();
      // Left & right lobes
      [-1, 1].forEach((side) => {
        ctx.fillStyle = breath > 0.55 ? "rgba(56, 189, 248, 0.38)" : "rgba(16, 185, 129, 0.26)";
        ctx.strokeStyle = accent2;
        ctx.lineWidth = 3;
        ctx.beginPath();
        ctx.ellipse(cx + side * minSide * 0.19 * scale, cy + minSide * 0.08, minSide * 0.14 * scale, minSide * 0.22 * scale, side * -0.18, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      });
      // Airflow particles
      for (let i = 0; i < 6; i += 1) {
        const flow = ((t * 1.4 + i / 6) % 1);
        const py = cy - minSide * 0.35 + flow * minSide * 0.25;
        ctx.fillStyle = "#7dd3fc";
        ctx.beginPath(); ctx.arc(cx + Math.sin(flow * 6) * 4, py, 3.5, 0, Math.PI * 2); ctx.fill();
      }
      // Pressure bar
      ctx.fillStyle = "rgba(255,255,255,0.14)";
      ctx.fillRect(24, h - 26, w - 48, 8);
      ctx.fillStyle = accent;
      ctx.fillRect(24, h - 26, (w - 48) * breath, 8);
    } else if (type === "ultrasound_beam") {
      const originY = 34;
      const spread = 0.62;
      const sweep = Math.sin(t * 2.2) * 0.38;
      // Sector fan
      const grad = ctx.createRadialGradient(cx, originY, 10, cx, originY, h - 50);
      grad.addColorStop(0, "rgba(56, 189, 248, 0.45)");
      grad.addColorStop(1, "rgba(14, 165, 233, 0.04)");
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.moveTo(cx, originY);
      ctx.arc(cx, originY, h - 55, Math.PI / 2 - spread, Math.PI / 2 + spread);
      ctx.closePath();
      ctx.fill();
      // Traveling echo arcs
      for (let r = 0; r < 5; r += 1) {
        const rad = (((t * 95 + r * 55) % (h - 60)) + 18);
        ctx.strokeStyle = "rgba(52, 211, 153, 0.5)";
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(cx, originY, rad, Math.PI / 2 - spread, Math.PI / 2 + spread);
        ctx.stroke();
      }
      // Active sweep ray
      ctx.strokeStyle = "#fde047";
      ctx.lineWidth = 2.6;
      ctx.beginPath();
      ctx.moveTo(cx, originY);
      ctx.lineTo(cx + Math.sin(sweep) * (h - 58), originY + Math.cos(sweep) * (h - 58));
      ctx.stroke();
      // Transducer probe head
      ctx.fillStyle = "#e2e8f0";
      drawRoundRect(ctx, cx - 42, 18, 84, 20, 8);
      ctx.fill();
    } else if (type === "ct_xray_gantry") {
      const r = minSide * 0.34;
      ctx.strokeStyle = "rgba(148, 163, 184, 0.4)";
      ctx.lineWidth = 12;
      ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.stroke();
      const ang = t * 1.9;
      const sx = cx + Math.cos(ang) * r;
      const sy = cy + Math.sin(ang) * r;
      const dx = cx - Math.cos(ang) * r;
      const dy = cy - Math.sin(ang) * r;
      // X-ray fan beam
      ctx.fillStyle = "rgba(56, 189, 248, 0.25)";
      ctx.beginPath();
      ctx.moveTo(sx, sy);
      ctx.lineTo(dx + Math.sin(ang) * 28, dy - Math.cos(ang) * 28);
      ctx.lineTo(dx - Math.sin(ang) * 28, dy + Math.cos(ang) * 28);
      ctx.closePath();
      ctx.fill();
      // Source & detector
      ctx.fillStyle = "#f59e0b";
      ctx.beginPath(); ctx.arc(sx, sy, 9, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = "#10b981";
      ctx.beginPath(); ctx.arc(dx, dy, 9, 0, Math.PI * 2); ctx.fill();
      // Patient cross-section
      ctx.strokeStyle = "#e2e8f0";
      ctx.lineWidth = 2.5;
      ctx.beginPath(); ctx.ellipse(cx, cy, r * 0.36, r * 0.24, 0, 0, Math.PI * 2); ctx.stroke();
    } else if (type === "ppg_optical_sensor") {
      // Red & IR LED pulses + smooth PPG pleth waveform
      const pulse = 0.5 + 0.5 * Math.sin(t * 4.2);
      ctx.fillStyle = `rgba(244, 63, 94, ${0.4 + pulse * 0.55})`;
      ctx.beginPath(); ctx.arc(60, 56, 14 + pulse * 6, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = `rgba(56, 189, 248, ${0.35 + (1 - pulse) * 0.55})`;
      ctx.beginPath(); ctx.arc(110, 56, 14 + (1 - pulse) * 6, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = "#f8fafc";
      ctx.font = "700 12px system-ui, sans-serif";
      ctx.fillText("660nm", 40, 86);
      ctx.fillText("940nm", 90, 86);
      ctx.strokeStyle = "#fb7185";
      ctx.lineWidth = 3.2;
      ctx.beginPath();
      for (let i = 0; i <= w - 48; i += 4) {
        const ph = (i / 110 - t * 1.1) * Math.PI * 2;
        const yVal = Math.sin(ph) * 0.65 + Math.sin(ph * 2 - 0.8) * 0.25;
        const py = cy + 28 - yVal * (minSide * 0.24);
        if (i === 0) ctx.moveTo(24 + i, py);
        else ctx.lineTo(24 + i, py);
      }
      ctx.stroke();
    } else if (type === "circuit_signal_flow") {
      const nodes = ["SENSOR", "AMP", "FILTER", "ADC", "DISPLAY"];
      const pad = 34;
      const step = (w - pad * 2) / (nodes.length - 1);
      ctx.strokeStyle = accent;
      ctx.lineWidth = 2.5;
      ctx.beginPath(); ctx.moveTo(pad, cy); ctx.lineTo(w - pad, cy); ctx.stroke();
      // Traveling packet
      const pktX = pad + ((t * 160) % (w - pad * 2));
      ctx.fillStyle = "#fde047";
      ctx.shadowColor = "#fde047";
      ctx.shadowBlur = 12;
      ctx.beginPath(); ctx.arc(pktX, cy, 6.5, 0, Math.PI * 2); ctx.fill();
      ctx.shadowBlur = 0;
      nodes.forEach((lbl, idx) => {
        const nx = pad + idx * step;
        drawRoundRect(ctx, nx - 38, cy - 24, 76, 48, 10);
        ctx.fillStyle = "#0f2035";
        ctx.fill();
        ctx.strokeStyle = idx % 2 === 0 ? accent : accent2;
        ctx.lineWidth = 2;
        ctx.stroke();
        ctx.fillStyle = "#f8fafc";
        ctx.font = "800 11px system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(lbl, nx, cy + 4);
      });
      ctx.textAlign = "left";
    } else {
      // medical_process_steps
      const steps = ["1. Acquire", "2. Process", "3. Verify", "4. Deliver"];
      const pad = 30;
      const bw = (w - pad * 2 - 24) / 4;
      const activeIdx = Math.floor(t * 0.9) % steps.length;
      steps.forEach((st, idx) => {
        const bx = pad + idx * (bw + 8);
        drawRoundRect(ctx, bx, cy - 30, bw, 60, 12);
        ctx.fillStyle = idx === activeIdx ? accent : "rgba(15, 32, 53, 0.85)";
        ctx.fill();
        ctx.strokeStyle = idx === activeIdx ? "#ffffff" : accent2;
        ctx.lineWidth = 2;
        ctx.stroke();
        ctx.fillStyle = "#ffffff";
        ctx.font = "700 14px system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(st, bx + bw / 2, cy + 5);
      });
      ctx.textAlign = "left";
    }

    ctx.restore();
  }

  function wrapLines(ctx, text, maxWidth) {
    const words = String(text || "").split(/\s+/).filter(Boolean);
    const lines = [];
    let cur = "";
    words.forEach((wd) => {
      const test = cur ? `${cur} ${wd}` : wd;
      if (ctx.measureText(test).width > maxWidth && cur) {
        lines.push(cur);
        cur = wd;
      } else {
        cur = test;
      }
    });
    if (cur) lines.push(cur);
    return lines;
  }

  function renderFrame() {
    const canvas = qs("#vs-canvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    const proj = state.activeProject;
    if (!proj || !proj.scenes || !proj.scenes.length) {
      ctx.fillStyle = "#07111f";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = "#94a3b8";
      ctx.font = "700 28px system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("MARDA AI Medical-Tech & Concept Video Studio", canvas.width / 2, canvas.height / 2 - 12);
      ctx.font = "400 18px system-ui, sans-serif";
      ctx.fillText("Pick a concept preset above to generate realistic visuals, live animations & voiceover", canvas.width / 2, canvas.height / 2 + 24);
      ctx.textAlign = "left";
      return;
    }

    const W = canvas.width;
    const H = canvas.height;
    const isPortrait = H > W;
    const pal = STYLE_PALETTES[proj.visual_style] || STYLE_PALETTES.realistic_3d_medical;
    const brandAccent = proj.brand_color || pal.accent;
    const scene = proj.scenes[state.activeSceneIdx] || proj.scenes[0];
    const dur = Math.max(3.5, Number(scene.duration_sec || 6.0));
    const localT = Math.min(dur, Math.max(0, state.sceneElapsed));
    const progress = localT / dur;

    // 1. Background gradient
    const bg = ctx.createLinearGradient(0, 0, W, H);
    bg.addColorStop(0, pal.bg0);
    bg.addColorStop(1, pal.bg1);
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, W, H);

    // 2. Realistic Gemini image with smooth Ken Burns zoom/pan
    const imgObj = scene.image_url ? state.loadedImages.get(scene.image_url) : null;
    if (imgObj && imgObj.complete && imgObj.naturalWidth > 0) {
      const zoom = 1.0 + progress * 0.08;
      const panX = (state.activeSceneIdx % 2 === 0 ? 1 : -1) * (progress - 0.5) * 28;
      const dw = W * zoom;
      const dh = H * zoom;
      ctx.save();
      ctx.globalAlpha = 0.72;
      ctx.drawImage(imgObj, (W - dw) / 2 + panX, (H - dh) / 2, dw, dh);
      ctx.restore();
      // Readability gradient overlay
      const ov = ctx.createLinearGradient(0, 0, 0, H);
      ov.addColorStop(0, "rgba(4, 11, 22, 0.72)");
      ov.addColorStop(0.5, "rgba(4, 11, 22, 0.42)");
      ov.addColorStop(1, "rgba(4, 11, 22, 0.88)");
      ctx.fillStyle = ov;
      ctx.fillRect(0, 0, W, H);
    }

    // 3. Top Header Bar (Badge + Brand Watermark)
    const pad = Math.round(W * 0.045);
    drawRoundRect(ctx, pad, pad - 6, Math.min(260, ctx.measureText(scene.badge || "CONCEPT").width + 64), 34, 999);
    ctx.fillStyle = brandAccent;
    ctx.fill();
    ctx.fillStyle = "#ffffff";
    ctx.font = "800 13px system-ui, sans-serif";
    ctx.fillText(String(scene.badge || "CONCEPT").toUpperCase(), pad + 18, pad + 16);

    if (proj.show_marda_badge && (proj.brand_name || proj.brand_website)) {
      const badgeTxt = proj.brand_name || proj.brand_website.replace(/^https?:\/\//, "");
      ctx.font = "700 14px system-ui, sans-serif";
      const bw = Math.min(340, ctx.measureText(badgeTxt).width + 32);
      drawRoundRect(ctx, W - pad - bw, pad - 6, bw, 34, 999);
      ctx.fillStyle = "rgba(15, 23, 42, 0.78)";
      ctx.fill();
      ctx.strokeStyle = brandAccent;
      ctx.lineWidth = 1.4;
      ctx.stroke();
      ctx.fillStyle = "#f8fafc";
      ctx.textAlign = "center";
      ctx.fillText(badgeTxt, W - pad - bw / 2, pad + 16);
      ctx.textAlign = "left";
    }

    // 4. Scene Title & Key Metric HUD
    const titleY = pad + 72;
    ctx.fillStyle = pal.text;
    ctx.font = `800 ${isPortrait ? 34 : 38}px system-ui, sans-serif`;
    const titleLines = wrapLines(ctx, scene.title, isPortrait ? W - pad * 2 : W * 0.52);
    titleLines.slice(0, 2).forEach((ln, i) => ctx.fillText(ln, pad, titleY + i * 44));

    const km = scene.key_metric || {};
    if (km.value) {
      const mw = 190;
      const mh = 76;
      const mx = W - pad - mw;
      const my = pad + 42;
      drawRoundRect(ctx, mx, my, mw, mh, 14);
      ctx.fillStyle = "rgba(15, 23, 42, 0.8)";
      ctx.fill();
      ctx.strokeStyle = pal.accent2;
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.fillStyle = pal.muted;
      ctx.font = "700 11px system-ui, sans-serif";
      ctx.fillText(String(km.label || "SPEC"), mx + 14, my + 24);
      ctx.fillStyle = pal.accent2;
      ctx.font = "800 28px system-ui, sans-serif";
      ctx.fillText(`${km.value} ${km.unit || ""}`.trim(), mx + 14, my + 58);
    }

    // 5. Specialized 30 FPS Biomedical Animation Panel
    const animX = isPortrait ? pad : pad;
    const animY = isPortrait ? titleY + 95 : titleY + 86;
    const animW = isPortrait ? W - pad * 2 : Math.round(W * 0.58);
    const animH = isPortrait ? Math.round(H * 0.31) : Math.round(H * 0.44);
    drawBiomedAnimation(ctx, scene.animation_type || "ecg_waveform", animX, animY, animW, animH, localT, brandAccent, pal.accent2);

    // 6. Spec Bullets + Sequential Animated Callouts
    const bullX = isPortrait ? pad : animX + animW + 26;
    const bullY = isPortrait ? animY + animH + 34 : animY + 12;
    const bullW = isPortrait ? W - pad * 2 : W - bullX - pad;
    (scene.bullets || []).forEach((b, i) => {
      const reveal = Math.max(0, Math.min(1, (localT - i * 0.45) / 0.4));
      if (reveal <= 0) return;
      ctx.save();
      ctx.globalAlpha = reveal;
      const by = bullY + i * (isPortrait ? 56 : 74);
      drawRoundRect(ctx, bullX, by, bullW, isPortrait ? 46 : 62, 12);
      ctx.fillStyle = "rgba(15, 23, 42, 0.72)";
      ctx.fill();
      ctx.fillStyle = brandAccent;
      ctx.fillRect(bullX, by + 10, 4, (isPortrait ? 46 : 62) - 20);
      ctx.fillStyle = "#f8fafc";
      ctx.font = `600 ${isPortrait ? 15 : 16}px system-ui, sans-serif`;
      const blines = wrapLines(ctx, b, bullW - 28);
      blines.slice(0, 2).forEach((ln, li) => ctx.fillText(ln, bullX + 16, by + (isPortrait ? 28 : 27) + li * 20));
      ctx.restore();
    });

    // Sequential callout pins on animation canvas
    (scene.callouts || []).forEach((c, i) => {
      const show = Math.max(0, Math.min(1, (localT - (0.35 + i * 0.75)) / 0.35));
      if (show <= 0) return;
      const px = animX + (Number(c.x_pct || 35) / 100) * animW;
      const py = animY + (Number(c.y_pct || 45) / 100) * animH;
      ctx.save();
      ctx.globalAlpha = show;
      ctx.fillStyle = "#fde047";
      ctx.beginPath(); ctx.arc(px, py, 6, 0, Math.PI * 2); ctx.fill();
      ctx.font = "700 12px system-ui, sans-serif";
      const tw = ctx.measureText(c.label).width + 18;
      const lx = Math.min(animX + animW - tw - 8, Math.max(animX + 8, px + 10));
      const ly = Math.max(animY + 10, py - 24);
      drawRoundRect(ctx, lx, ly, tw, 24, 6);
      ctx.fillStyle = "rgba(2, 6, 23, 0.88)";
      ctx.fill();
      ctx.strokeStyle = "#fde047";
      ctx.lineWidth = 1.2;
      ctx.stroke();
      ctx.fillStyle = "#fef9c3";
      ctx.fillText(c.label, lx + 9, ly + 16);
      ctx.restore();
    });

    // 7. End-card CTA on final scene
    const isLast = state.activeSceneIdx === proj.scenes.length - 1;
    if (isLast && proj.show_marda_badge && (proj.cta_text || proj.brand_website) && localT > dur * 0.55) {
      const alpha = Math.min(1, (localT - dur * 0.55) / 0.6);
      ctx.save();
      ctx.globalAlpha = alpha;
      const cw = Math.min(W - pad * 2, 560);
      const cx2 = (W - cw) / 2;
      const cy2 = H - 185;
      drawRoundRect(ctx, cx2, cy2, cw, 58, 14);
      ctx.fillStyle = "rgba(14, 165, 233, 0.92)";
      ctx.fill();
      ctx.fillStyle = "#ffffff";
      ctx.font = "800 19px system-ui, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText(proj.cta_text || proj.brand_website, W / 2, cy2 + 36);
      ctx.textAlign = "left";
      ctx.restore();
    }

    // 8. Burned-in synchronized kinetic subtitles
    if (qs("#vs-burn-subs")?.checked !== false) {
      const cue = (scene.captions || []).find((c) => localT >= c.start && localT <= c.end)
        || (scene.captions || [])[scene.captions.length - 1];
      if (cue && cue.text) {
        ctx.font = `700 ${isPortrait ? 24 : 26}px system-ui, sans-serif`;
        const maxSubW = W - pad * 2 - 40;
        const lines = wrapLines(ctx, cue.text, maxSubW).slice(0, 2);
        const boxH = lines.length * 34 + 22;
        const boxY = H - boxH - 36;
        drawRoundRect(ctx, pad + 10, boxY, W - pad * 2 - 20, boxH, 12);
        ctx.fillStyle = "rgba(2, 6, 23, 0.82)";
        ctx.fill();
        ctx.fillStyle = "#f8fafc";
        ctx.textAlign = "center";
        lines.forEach((ln, li) => ctx.fillText(ln, W / 2, boxY + 32 + li * 34));
        ctx.textAlign = "left";
      }
    }

    // 9. Progress bar
    const totalDur = Math.max(1, Number(proj.total_duration_sec || dur));
    const overall = ((Number(scene.start_sec || 0) + localT) / totalDur);
    ctx.fillStyle = "rgba(255,255,255,0.18)";
    ctx.fillRect(0, H - 8, W, 8);
    ctx.fillStyle = brandAccent;
    ctx.fillRect(0, H - 8, W * Math.min(1, overall), 8);

    // 10. Gentle scene fade-in/out
    const fade = localT < 0.25 ? 1 - localT / 0.25 : (localT > dur - 0.2 ? (localT - (dur - 0.2)) / 0.2 : 0);
    if (fade > 0) {
      ctx.fillStyle = `rgba(4, 11, 22, ${Math.min(0.65, fade * 0.65)})`;
      ctx.fillRect(0, 0, W, H);
    }
  }

  function preloadProjectAssets(proj) {
    (proj?.scenes || []).forEach((sc) => {
      if (sc.image_url && !state.loadedImages.has(sc.image_url)) {
        const img = new Image();
        img.crossOrigin = "anonymous";
        img.src = sc.image_url;
        img.onload = () => renderFrame();
        state.loadedImages.set(sc.image_url, img);
      }
    });
  }

  function ensureAudioGraph() {
    if (!state.audioCtx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (AudioCtx) {
        state.audioCtx = new AudioCtx();
        state.audioDest = state.audioCtx.createMediaStreamDestination();
      }
    }
    if (state.audioCtx && state.audioCtx.state === "suspended") {
      state.audioCtx.resume().catch(() => {});
    }
  }

  function stopSceneAudio() {
    if (state.activeAudioEl) {
      try { state.activeAudioEl.pause(); } catch (_e) { /* noop */ }
      state.activeAudioEl = null;
    }
  }

  function playSceneAudio(scene) {
    stopSceneAudio();
    if (!scene || !scene.audio_url) return;
    ensureAudioGraph();
    let rec = state.sceneAudioCache.get(scene.audio_url);
    if (!rec) {
      const audio = new Audio(scene.audio_url);
      audio.crossOrigin = "anonymous";
      let srcNode = null;
      if (state.audioCtx) {
        try {
          srcNode = state.audioCtx.createMediaElementSource(audio);
          srcNode.connect(state.audioCtx.destination);
          if (state.audioDest) srcNode.connect(state.audioDest);
        } catch (_e) {
          srcNode = null;
        }
      }
      rec = { audio, srcNode };
      state.sceneAudioCache.set(scene.audio_url, rec);
    }
    rec.audio.currentTime = 0;
    rec.audio.play().catch(() => {});
    state.activeAudioEl = rec.audio;
  }

  function stopPlayback() {
    state.playing = false;
    if (state.rafId) cancelAnimationFrame(state.rafId);
    state.rafId = null;
    stopSceneAudio();
  }

  function startPlayback(fromSceneIdx = null, onComplete = null) {
    const proj = state.activeProject;
    if (!proj || !proj.scenes.length) return;
    stopPlayback();
    if (fromSceneIdx !== null) state.activeSceneIdx = Math.max(0, Math.min(proj.scenes.length - 1, fromSceneIdx));
    state.sceneElapsed = 0;
    state.playing = true;
    state.lastFrameTs = performance.now();
    playSceneAudio(proj.scenes[state.activeSceneIdx]);
    highlightScrub();

    const tick = (now) => {
      if (!state.playing) return;
      const dt = Math.min(0.1, (now - state.lastFrameTs) / 1000);
      state.lastFrameTs = now;
      state.sceneElapsed += dt;
      const curScene = proj.scenes[state.activeSceneIdx];
      const dur = Math.max(3.5, Number(curScene?.duration_sec || 6.0));
      if (state.sceneElapsed >= dur) {
        if (state.activeSceneIdx + 1 < proj.scenes.length) {
          state.activeSceneIdx += 1;
          state.sceneElapsed = 0;
          playSceneAudio(proj.scenes[state.activeSceneIdx]);
          highlightScrub();
        } else {
          state.sceneElapsed = dur;
          renderFrame();
          stopPlayback();
          if (typeof onComplete === "function") onComplete();
          return;
        }
      }
      renderFrame();
      state.rafId = requestAnimationFrame(tick);
    };
    state.rafId = requestAnimationFrame(tick);
  }

  async function renderAndDownloadVideo() {
    const proj = state.activeProject;
    const canvas = qs("#vs-canvas");
    if (!proj || !canvas || state.rendering) return;
    if (typeof MediaRecorder === "undefined") {
      toast("Your browser does not support MediaRecorder video export.");
      return;
    }
    state.rendering = true;
    const statusEl = qs("#vs-render-status");
    const btn = qs("#vs-render-btn");
    if (btn) btn.disabled = true;
    if (statusEl) statusEl.textContent = "🎬 Recording 30 FPS video with voiceover & subtitles… Please keep this tab open.";

    ensureAudioGraph();
    const videoStream = canvas.captureStream(30);
    const tracks = [...videoStream.getVideoTracks()];
    if (state.audioDest && state.audioDest.stream.getAudioTracks().length) {
      tracks.push(...state.audioDest.stream.getAudioTracks());
    }
    const combined = new MediaStream(tracks);
    const mimeCandidates = [
      "video/mp4;codecs=avc1,mp4a.40.2",
      "video/webm;codecs=vp9,opus",
      "video/webm;codecs=vp8,opus",
      "video/webm",
    ];
    const mime = mimeCandidates.find((m) => MediaRecorder.isTypeSupported(m)) || "";
    const ext = mime.startsWith("video/mp4") ? "mp4" : "webm";
    const chunks = [];
    const rec = mime ? new MediaRecorder(combined, { mimeType: mime, videoBitsPerSecond: 4_000_000 }) : new MediaRecorder(combined);
    rec.ondataavailable = (ev) => { if (ev.data && ev.data.size > 0) chunks.push(ev.data); };

    const done = new Promise((resolve) => {
      rec.onstop = () => resolve();
    });

    rec.start(250);
    startPlayback(0, () => {
      try { rec.stop(); } catch (_e) { /* noop */ }
    });
    await done;

    const blob = new Blob(chunks, { type: mime || "video/webm" });
    const fileName = `marda_${proj.title.toLowerCase().replace(/[^a-z0-9]+/g, "_").slice(0, 36)}.${ext}`;
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = fileName;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 10_000);

    try {
      const fd = new FormData();
      fd.append("file", blob, fileName);
      const updated = await api(`/api/v1/personal/video-studio/projects/${encodeURIComponent(proj.id)}/video`, { method: "POST", body: fd });
      state.activeProject = updated;
      renderAttribution(updated);
      if (statusEl) statusEl.textContent = `✅ Rendered & saved ${fileName} (${(blob.size / 1_048_576).toFixed(2)} MB). Ready for social posting & website embed!`;
    } catch (err) {
      if (statusEl) statusEl.textContent = `Downloaded ${fileName}, upload warning: ${err.message}`;
    } finally {
      state.rendering = false;
      if (btn) btn.disabled = false;
    }
  }

  function highlightScrub() {
    document.querySelectorAll("[data-vs-scrub]").forEach((b) => {
      b.classList.toggle("active", Number(b.dataset.vsScrub) === state.activeSceneIdx);
    });
  }

  function renderProject(proj) {
    stopPlayback();
    state.activeProject = proj;
    state.activeSceneIdx = 0;
    state.sceneElapsed = 0;
    const canvas = qs("#vs-canvas");
    if (canvas && proj) {
      const [w, h] = ASPECT_DIMS[proj.aspect_ratio] || [1280, 720];
      canvas.width = w;
      canvas.height = h;
    }
    preloadProjectAssets(proj);
    qs("#vs-active-title").textContent = proj ? proj.title : "Generate or select a video project";
    qs("#vs-active-meta").textContent = proj
      ? `${proj.aspect_ratio} · ${proj.scene_count} scenes · ${Math.round(proj.total_duration_sec)}s · ${proj.ai_images_count} AI visuals`
      : "No project";
    ["#vs-play-btn", "#vs-pause-btn", "#vs-render-btn", "#vs-download-srt-btn", "#vs-send-autopost-btn", "#vs-delete-project-btn"].forEach((s) => {
      const b = qs(s);
      if (b) b.disabled = !proj;
    });

    const scrub = qs("#vs-scene-scrub");
    if (scrub) {
      scrub.replaceChildren();
      (proj?.scenes || []).forEach((sc, idx) => {
        const btn = el("button", `vs-scrub-btn${idx === 0 ? " active" : ""}`, `${idx + 1}. ${sc.title}`);
        btn.type = "button";
        btn.dataset.vsScrub = String(idx);
        btn.addEventListener("click", () => {
          stopPlayback();
          state.activeSceneIdx = idx;
          state.sceneElapsed = 1.0;
          highlightScrub();
          renderFrame();
        });
        scrub.appendChild(btn);
      });
    }

    const rs = qs("#vs-render-status");
    if (rs) {
      rs.replaceChildren();
      if (proj?.rendered_video_url) {
        const lnk = document.createElement("a");
        lnk.href = proj.rendered_video_url;
        lnk.target = "_blank";
        lnk.rel = "noopener";
        lnk.textContent = `✅ Ready MP4/WebM: ${proj.rendered_video_filename} (click to open)`;
        rs.appendChild(lnk);
      }
    }
    renderSceneEditor(proj);
    renderAttribution(proj);
    renderFrame();
  }

  function renderSceneEditor(proj) {
    const card = qs("#vs-scene-editor-card");
    const wrap = qs("#vs-scenes-editor");
    if (!card || !wrap) return;
    if (!proj || !proj.scenes?.length) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    wrap.replaceChildren();
    proj.scenes.forEach((sc, idx) => {
      const scCard = el("div", "vs-scene-card");
      scCard.appendChild(el("strong", "", `Scene ${idx + 1}: ${sc.title}`));
      if (sc.image_url) {
        const img = document.createElement("img");
        img.className = "vs-scene-thumb";
        img.src = sc.image_url;
        img.alt = sc.title;
        scCard.appendChild(img);
      }
      const animSel = document.createElement("select");
      ANIM_OPTIONS.forEach(([val, lbl]) => {
        const opt = document.createElement("option");
        opt.value = val;
        opt.textContent = lbl;
        if (sc.animation_type === val) opt.selected = true;
        animSel.appendChild(opt);
      });
      scCard.appendChild(animSel);
      const narInp = document.createElement("textarea");
      narInp.rows = 3;
      narInp.value = sc.narration || "";
      scCard.appendChild(narInp);
      const row = el("div", "vs-controls-row");
      const saveBtn = el("button", "button button-primary button-sm", "Save & Re-voice");
      saveBtn.type = "button";
      saveBtn.addEventListener("click", async () => {
        saveBtn.disabled = true;
        try {
          const updated = await api(`/api/v1/personal/video-studio/projects/${encodeURIComponent(proj.id)}/scenes/${idx}`, {
            method: "PATCH",
            body: { narration: narInp.value, animation_type: animSel.value, resynthesize_audio: true },
          });
          state.sceneAudioCache.clear();
          renderProject(updated);
          toast(`Scene ${idx + 1} updated.`);
        } finally {
          saveBtn.disabled = false;
        }
      });
      const imgBtn = el("button", "button button-secondary button-sm", "🔄 Regen AI Image");
      imgBtn.type = "button";
      imgBtn.addEventListener("click", async () => {
        imgBtn.disabled = true;
        imgBtn.textContent = "Generating…";
        try {
          const updated = await api(`/api/v1/personal/video-studio/projects/${encodeURIComponent(proj.id)}/scenes/${idx}/regenerate-image`, {
            method: "POST",
            body: { custom_prompt: sc.image_prompt || "" },
          });
          state.loadedImages.clear();
          renderProject(updated);
          toast(`Scene ${idx + 1} image refreshed.`);
        } finally {
          imgBtn.disabled = false;
          imgBtn.textContent = "🔄 Regen AI Image";
        }
      });
      row.append(saveBtn, imgBtn);
      scCard.appendChild(row);
      wrap.appendChild(scCard);
    });
  }

  function renderAttribution(proj) {
    // Summary KPIs
    const kpis = qs("#vs-attr-kpis");
    if (kpis && state.summary) {
      kpis.replaceChildren();
      [
        ["VIDEOS CREATED", state.summary.total_projects || 0, `${state.summary.rendered_videos || 0} rendered`, "sec-kpi-indigo"],
        ["TRACKED POSTS", state.summary.total_publications || 0, "Social & website URLs", "sec-kpi-emerald"],
        ["TOTAL VIEWS", state.summary.total_views || 0, "Across tracked links", "sec-kpi-amber"],
        ["CLICKS / ENGAGEMENT", `${state.summary.total_clicks || 0} / ${state.summary.total_engagement || 0}`, "UTM attributed", "sec-kpi-rose"],
      ].forEach(([lbl, val, sub, cls]) => {
        const card = el("article", `sec-kpi-card ${cls}`);
        card.append(el("span", "sec-kpi-label", lbl), el("strong", "sec-kpi-value", val), el("small", "muted", sub));
        kpis.appendChild(card);
      });
    }

    const utmWrap = qs("#vs-utm-links");
    if (utmWrap) {
      utmWrap.replaceChildren();
      const links = proj?.attribution_links || {};
      const keys = Object.keys(links);
      if (!keys.length) {
        utmWrap.appendChild(el("p", "muted small", "Add a Personal or Company Website URL when generating to get UTM-tracked links."));
      } else {
        keys.forEach((ch) => {
          const row = el("div", "vs-utm-row");
          row.appendChild(el("strong", "", ch.toUpperCase()));
          const inp = document.createElement("input");
          inp.readOnly = true;
          inp.value = links[ch];
          const cp = el("button", "button button-secondary button-sm", "Copy");
          cp.type = "button";
          cp.addEventListener("click", () => {
            navigator.clipboard?.writeText(links[ch]).catch(() => {});
            toast(`Copied ${ch} UTM link.`);
          });
          row.append(inp, cp);
          utmWrap.appendChild(row);
        });
      }
    }

    const embedEl = qs("#vs-embed-code");
    if (embedEl) embedEl.value = proj?.embed_html || "";

    const pubList = qs("#vs-pub-list");
    if (pubList) {
      pubList.replaceChildren();
      const pubs = proj?.published_links || [];
      if (!pubs.length) {
        pubList.appendChild(el("p", "muted small", "No tracked publications logged for this video yet."));
      } else {
        pubs.forEach((p) => {
          const item = el("div", "vs-pub-item");
          const info = el("div", "");
          info.append(el("strong", "", `${String(p.platform).toUpperCase()} · `), el("span", "muted small", `${p.views} views · ${p.clicks} clicks · ${p.engagement} eng`));
          const del = el("button", "button button-secondary button-sm", "Remove");
          del.type = "button";
          del.addEventListener("click", async () => {
            const updated = await api(`/api/v1/personal/video-studio/projects/${encodeURIComponent(proj.id)}/publications/${encodeURIComponent(p.id)}`, { method: "DELETE" });
            state.activeProject = updated;
            await loadProjects(false);
            renderAttribution(updated);
          });
          item.append(info, del);
          pubList.appendChild(item);
        });
      }
    }

    const bWrap = qs("#vs-brand-breakdown");
    if (bWrap && state.summary) {
      bWrap.replaceChildren();
      (state.summary.brands || []).forEach((b) => {
        bWrap.appendChild(
          el("div", "vs-brand-chip", `${b.brand_name}: ${b.videos} video(s) · ${b.publications} post(s) · ${b.views} views · ${b.clicks} clicks`),
        );
      });
    }
  }

  function renderProjectsList() {
    const wrap = qs("#vs-projects-list");
    if (!wrap) return;
    wrap.replaceChildren();
    if (!state.projects.length) {
      wrap.appendChild(el("p", "muted small", "No video projects saved yet."));
      return;
    }
    state.projects.forEach((p) => {
      const card = el("div", `vs-proj-item${state.activeProject?.id === p.id ? " active" : ""}`);
      card.append(
        el("strong", "", p.title),
        el("span", "muted small", `${p.brand_name || "Personal"} · ${p.aspect_ratio} · ${p.scene_count} scenes · ${Math.round(p.total_duration_sec)}s`),
      );
      card.addEventListener("click", () => {
        renderProject(p);
        renderProjectsList();
      });
      wrap.appendChild(card);
    });
  }

  async function loadCompaniesDropdown() {
    try {
      const data = await api("/api/v1/company-desk/companies");
      state.companies = data.items || data.companies || [];
    } catch (_e) {
      state.companies = [];
    }
    const sel = qs("#vs-company-select");
    const filt = qs("#vs-library-company-filter");
    if (sel) {
      const prev = sel.value;
      sel.replaceChildren();
      const pers = document.createElement("option");
      pers.value = "";
      pers.textContent = "Personal Website / Brand";
      sel.appendChild(pers);
      state.companies.forEach((c) => {
        const opt = document.createElement("option");
        opt.value = c.id;
        opt.textContent = `🏢 ${c.name}`;
        sel.appendChild(opt);
      });
      sel.value = prev;
    }
    if (filt) {
      const prev = filt.value;
      filt.replaceChildren();
      const all = document.createElement("option");
      all.value = "";
      all.textContent = "All Brands";
      filt.appendChild(all);
      state.companies.forEach((c) => {
        const opt = document.createElement("option");
        opt.value = c.id;
        opt.textContent = c.name;
        filt.appendChild(opt);
      });
      filt.value = prev;
    }
  }

  async function loadProjects(selectFirst = true) {
    const cid = qs("#vs-library-company-filter")?.value || "";
    const data = await api(`/api/v1/personal/video-studio/projects${cid ? `?company_id=${encodeURIComponent(cid)}` : ""}`);
    state.projects = data.items || [];
    state.summary = data.summary || null;
    renderProjectsList();
    if (selectFirst && !state.activeProject && state.projects.length) {
      renderProject(state.projects[0]);
    } else {
      renderAttribution(state.activeProject);
      renderFrame();
    }
  }

  function wire() {
    if (state.wired) return;
    state.wired = true;

    qs("#pi-open-ai-video-studio-btn")?.addEventListener("click", () => {
      if (typeof window.mardaOpenVideoStudio === "function") window.mardaOpenVideoStudio();
    });

    document.querySelectorAll("[data-vs-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const t = qs("#vs-topic");
        if (t) t.value = btn.dataset.vsPreset || "";
      });
    });

    qs("#vs-company-select")?.addEventListener("change", (e) => {
      const comp = state.companies.find((c) => c.id === e.target.value);
      if (comp) {
        if (qs("#vs-brand-name")) qs("#vs-brand-name").value = comp.name || "";
        if (qs("#vs-brand-website")) qs("#vs-brand-website").value = comp.website_url || "";
        if (qs("#vs-cta-text")) qs("#vs-cta-text").value = `Explore more at ${comp.name}`;
      }
    });

    qs("#vs-library-company-filter")?.addEventListener("change", () => loadProjects(false));

    qs("#vs-generate-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = qs("#vs-generate-btn");
      const msg = qs("#vs-progress-msg");
      const pill = qs("#vs-status-pill");
      const comp = state.companies.find((c) => c.id === qs("#vs-company-select")?.value);
      if (btn) btn.disabled = true;
      if (pill) pill.textContent = "GENERATING…";
      if (msg) msg.textContent = "Generating storyboard, realistic Gemini visuals & neural voiceover (~15–40s)…";
      try {
        const proj = await api("/api/v1/personal/video-studio/projects/generate", {
          method: "POST",
          body: {
            topic: qs("#vs-topic")?.value || "",
            domain: qs("#vs-domain")?.value || "medical_tech",
            aspect_ratio: qs("#vs-aspect")?.value || "16:9",
            visual_style: qs("#vs-style")?.value || "realistic_3d_medical",
            voice_name: qs("#vs-voice")?.value || "en-GB-SoniaNeural",
            scene_count: Number(qs("#vs-scene-count")?.value || 5),
            generate_ai_images: Boolean(qs("#vs-gen-images")?.checked),
            company_id: qs("#vs-company-select")?.value || "",
            brand_name: qs("#vs-brand-name")?.value || "",
            brand_website: qs("#vs-brand-website")?.value || "",
            brand_color: comp?.brand_color || "",
            cta_text: qs("#vs-cta-text")?.value || "",
            show_marda_badge: Boolean(qs("#vs-show-badge")?.checked),
          },
        });
        await loadProjects(false);
        renderProject(proj);
        renderProjectsList();
        if (pill) pill.textContent = "READY";
        if (msg) msg.textContent = `✅ Created "${proj.title}" (${proj.ai_images_count} AI images, ${Math.round(proj.total_duration_sec)}s). Click Play Preview or Render & Download Video!`;
        toast(`Video ready: ${proj.title}`);
      } catch (err) {
        if (pill) pill.textContent = "ERROR";
        if (msg) msg.textContent = `Error: ${err.message}`;
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    qs("#vs-play-btn")?.addEventListener("click", () => startPlayback(state.activeSceneIdx));
    qs("#vs-pause-btn")?.addEventListener("click", stopPlayback);
    qs("#vs-render-btn")?.addEventListener("click", renderAndDownloadVideo);
    qs("#vs-download-srt-btn")?.addEventListener("click", () => {
      if (state.activeProject?.srt_url) window.open(state.activeProject.srt_url, "_blank");
    });
    qs("#vs-send-autopost-btn")?.addEventListener("click", async () => {
      if (state.activeProject && typeof window.mardaPopulateAutoPostFromVideo === "function") {
        const btn = qs("#vs-send-autopost-btn");
        if (btn) btn.disabled = true;
        try {
          await window.mardaPopulateAutoPostFromVideo(state.activeProject);
        } finally {
          if (btn) btn.disabled = false;
        }
      }
    });
    qs("#vs-delete-project-btn")?.addEventListener("click", async () => {
      if (!state.activeProject) return;
      await api(`/api/v1/personal/video-studio/projects/${encodeURIComponent(state.activeProject.id)}`, { method: "DELETE" });
      state.activeProject = null;
      await loadProjects(true);
      if (!state.activeProject) renderProject(null);
      toast("Video project deleted.");
    });

    qs("#vs-copy-embed-btn")?.addEventListener("click", () => {
      const val = qs("#vs-embed-code")?.value || "";
      if (val) {
        navigator.clipboard?.writeText(val).catch(() => {});
        toast("Website embed HTML copied!");
      }
    });

    qs("#vs-pub-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.activeProject) return;
      const updated = await api(`/api/v1/personal/video-studio/projects/${encodeURIComponent(state.activeProject.id)}/publications`, {
        method: "POST",
        body: {
          platform: qs("#vs-pub-platform")?.value || "website",
          url: qs("#vs-pub-url")?.value || "",
          views: Number(qs("#vs-pub-views")?.value || 0),
          clicks: Number(qs("#vs-pub-clicks")?.value || 0),
          engagement: Number(qs("#vs-pub-eng")?.value || 0),
        },
      });
      state.activeProject = updated;
      qs("#vs-pub-url").value = "";
      await loadProjects(false);
      renderAttribution(updated);
      toast("Tracked published URL & attribution metrics.");
    });
  }

  document.addEventListener("DOMContentLoaded", wire);
  window.refreshMardaVideoStudio = async () => {
    wire();
    await loadCompaniesDropdown();
    await loadProjects(true);
  };
})();
