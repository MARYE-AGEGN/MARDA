(() => {
  "use strict";

  const state = {
    filter: "all",
    search: "",
    overview: null,
    pollTimer: null,
    wired: false,
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function qs(sel) {
    return document.querySelector(sel);
  }

  async function secFetch(url, options = {}) {
    const headers = Object.assign({ Accept: "application/json" }, options.headers || {});
    if (options.body && typeof options.body === "object" && !(options.body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      options = Object.assign({}, options, { body: JSON.stringify(options.body), headers });
    } else {
      options = Object.assign({}, options, { headers });
    }
    const resp = await fetch(url, Object.assign({ credentials: "same-origin" }, options));
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try {
        const err = await resp.json();
        if (err && err.detail) msg = String(err.detail);
      } catch (_e) {
        // ignore parse error
      }
      throw new Error(msg);
    }
    return resp.json();
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 19);
    return d.toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function openLightbox(url, title) {
    const box = qs("#sec-lightbox");
    const img = qs("#sec-lightbox-img");
    const lbl = qs("#sec-lightbox-title");
    if (!box || !img) return;
    img.src = url;
    if (lbl) lbl.textContent = title || "Evidence Screenshot";
    box.hidden = false;
  }

  function closeLightbox() {
    const box = qs("#sec-lightbox");
    const img = qs("#sec-lightbox-img");
    if (box) box.hidden = true;
    if (img) img.removeAttribute("src");
  }

  function renderOverview(data) {
    state.overview = data;
    const pill = qs("#sec-posture-pill");
    if (pill) {
      pill.textContent = `${data.posture_label} · ${data.posture_score}/100`;
      pill.className = "sec-posture-pill";
      if (data.open_alerts > 0) pill.classList.add("sec-posture-danger");
      else if (data.settings?.away_mode) pill.classList.add("sec-posture-warn");
      else if (data.posture_score < 80) pill.classList.add("sec-posture-warn");
      else pill.classList.add("sec-posture-good");
    }

    const awayBtn = qs("#sec-away-toggle");
    if (awayBtn) {
      const armed = Boolean(data.settings?.away_mode);
      awayBtn.textContent = armed ? "🟢 Disarm Away Mode (ARMED)" : "🛡️ Arm Away / Watch Mode";
      awayBtn.classList.toggle("sec-btn-armed", armed);
    }

    const kAlerts = qs("#sec-kpi-alerts");
    const kAlertsSub = qs("#sec-kpi-alerts-sub");
    if (kAlerts) kAlerts.textContent = String(data.open_alerts || 0);
    if (kAlertsSub) {
      kAlertsSub.textContent = data.suspicious_24h
        ? `${data.suspicious_24h} suspicious event(s) in 24h`
        : "No suspicious events in 24h";
    }

    const def = data.windows_defense || {};
    const kDef = qs("#sec-kpi-defender");
    const kDefSub = qs("#sec-kpi-defender-sub");
    if (kDef) {
      if (!def.available) kDef.textContent = "Not Scanned";
      else if (def.realtime_enabled) kDef.textContent = "AV ON";
      else kDef.textContent = "AV OFF!";
    }
    if (kDefSub) {
      const fwAllOn = Array.isArray(def.firewall) && def.firewall.length > 0
        ? def.firewall.every((f) => f.enabled)
        : null;
      const fwText = fwAllOn === null ? "Run Scan Now" : (fwAllOn ? "Firewall ON (All)" : "Firewall profile OFF!");
      const scanTxt = data.quick_scan?.running ? " · Scan running…" : "";
      kDefSub.textContent = `${fwText}${scanTxt}`;
    }

    const kLogins = qs("#sec-kpi-logins");
    if (kLogins) kLogins.textContent = String(data.logins_24h || 0);

    const kApps = qs("#sec-kpi-apps");
    if (kApps) kApps.textContent = `${data.apps_24h || 0} / ${data.social_24h || 0}`;

    const evCount = qs("#sec-evidence-count");
    if (evCount) {
      const n = Number(data.evidence_screenshots || 0);
      evCount.textContent = `${n} screenshot${n === 1 ? "" : "s"}`;
    }

    // Integrity box
    const intBox = qs("#sec-integrity-box");
    if (intBox) {
      intBox.replaceChildren();
      const integ = data.integrity || {};
      const changed = integ.changed_files || [];
      intBox.appendChild(
        el(
          "strong",
          changed.length ? "sec-status-bad" : "sec-status-ok",
          changed.length
            ? `⚠️ ${changed.length} core file(s) changed since baseline`
            : `✅ ${integ.checked || 0} core security files match SHA-256 baseline`,
        ),
      );
      if (changed.length) {
        intBox.appendChild(el("p", "muted small", changed.join(", ")));
      }
    }

    // Startup persistence box
    const startBox = qs("#sec-startup-box");
    if (startBox) {
      startBox.replaceChildren();
      const st = data.startup || {};
      const added = st.added_or_changed || [];
      startBox.appendChild(
        el(
          "strong",
          added.length ? "sec-status-bad" : "sec-status-ok",
          added.length
            ? `⚠️ ${added.length} new/changed HKCU\\Run startup item(s)`
            : `✅ ${(st.entries || []).length} Windows startup item(s) match baseline`,
        ),
      );
      const list = el("ul", "sec-mini-list");
      (st.entries || []).slice(0, 8).forEach((item) => {
        list.appendChild(el("li", "small", `${item.name}: ${item.command}`));
      });
      startBox.appendChild(list);
    }

    // Guardrail pills
    const grBox = qs("#sec-guardrails-box");
    if (grBox) {
      grBox.replaceChildren();
      const gr = data.guardrails || {};
      const items = [
        ["Strict CSP", gr.csp_strict],
        ["DNS Rebinding Guard", gr.host_rebinding_guard],
        ["Rate Limiting", gr.rate_limiting],
        ["Secret DLP Redaction", gr.secret_log_redaction],
        ["Prompt-Injection Shield", gr.prompt_injection_shield],
        ["PermissionBroker", gr.permission_broker],
      ];
      items.forEach(([label, on]) => {
        grBox.appendChild(el("span", `sec-gr-pill${on ? " on" : ""}`, `${on ? "✓" : "○"} ${label}`));
      });
    }

    // Populate settings form
    const s = data.settings || {};
    const setChk = (id, v) => { const c = qs(id); if (c) c.checked = Boolean(v); };
    setChk("#sec-set-enabled", s.enabled);
    setChk("#sec-set-screenshot", s.screenshot_on_suspicious);
    setChk("#sec-set-sound", s.alert_sound);
    setChk("#sec-set-social", s.watch_social_media);
    setChk("#sec-set-remote", s.watch_remote_tools);
    setChk("#sec-set-malware", s.watch_malware_indicators);
    setChk("#sec-set-startup", s.watch_startup_persistence);
    setChk("#sec-set-integrity", s.watch_file_integrity);
    setChk("#sec-set-prompt", s.prompt_injection_guard);
    setChk("#sec-set-dlp", s.dlp_secret_redaction);
    setChk("#sec-set-offhours", s.off_hours_enabled);
    if (qs("#sec-set-offstart")) qs("#sec-set-offstart").value = s.off_hours_start || "00:00";
    if (qs("#sec-set-offend")) qs("#sec-set-offend").value = s.off_hours_end || "06:00";
    if (qs("#sec-set-retention")) qs("#sec-set-retention").value = String(s.retention_days || 14);
  }

  function renderAlerts(items) {
    const wrap = qs("#sec-alerts-list");
    if (!wrap) return;
    wrap.replaceChildren();
    if (!items.length) {
      wrap.appendChild(el("p", "muted small", "No suspicious alerts recorded. MARDA will capture a screenshot and notify you if suspicious activity occurs."));
      return;
    }
    items.forEach((a) => {
      const card = el("div", `sec-alert-card sec-sev-${a.severity} sec-st-${a.status}`);
      const main = el("div", "sec-alert-main");
      const top = el("div", "sec-alert-top");
      top.appendChild(el("span", `sec-badge sec-badge-${a.severity}`, a.severity.toUpperCase()));
      top.appendChild(el("span", "sec-badge", a.status.replace("_", " ")));
      if (a.social_platform) top.appendChild(el("span", "sec-badge sec-badge-social", a.social_platform));
      top.appendChild(el("span", "muted small", formatTime(a.created_at)));
      main.appendChild(top);
      main.appendChild(el("strong", "", a.title));
      if (a.description) main.appendChild(el("p", "muted small", a.description));

      const actions = el("div", "sec-alert-actions");
      if (a.status === "open") {
        const ackBtn = el("button", "button button-secondary button-sm", "Acknowledge");
        ackBtn.type = "button";
        ackBtn.addEventListener("click", () => resolveAlert(a.id, "acknowledged", false));
        actions.appendChild(ackBtn);

        if (a.app_name && a.app_name !== "marda" && a.app_name !== "winlogon.exe") {
          const trustBtn = el("button", "button button-secondary button-sm", `Trust ${a.app_name}`);
          trustBtn.type = "button";
          trustBtn.addEventListener("click", () => resolveAlert(a.id, "safe_marked", true));
          actions.appendChild(trustBtn);
        }

        const disBtn = el("button", "button button-secondary button-sm", "Dismiss");
        disBtn.type = "button";
        disBtn.addEventListener("click", () => resolveAlert(a.id, "dismissed", false));
        actions.appendChild(disBtn);
      }
      if (a.screenshot_url) {
        const viewBtn = el("button", "button button-primary button-sm", "View Screenshot");
        viewBtn.type = "button";
        viewBtn.addEventListener("click", () => openLightbox(a.screenshot_url, a.title));
        actions.appendChild(viewBtn);

        const delShot = el("button", "button button-secondary button-sm", "Delete Screenshot");
        delShot.type = "button";
        delShot.addEventListener("click", async () => {
          await secFetch(`/api/v1/personal/security/alerts/${encodeURIComponent(a.id)}/screenshot`, { method: "DELETE" });
          await refreshAll();
        });
        actions.appendChild(delShot);
      }
      main.appendChild(actions);
      card.appendChild(main);

      if (a.screenshot_url) {
        const thumb = document.createElement("img");
        thumb.className = "sec-alert-thumb";
        thumb.src = a.screenshot_url;
        thumb.alt = "Evidence capture";
        thumb.addEventListener("click", () => openLightbox(a.screenshot_url, a.title));
        card.appendChild(thumb);
      }
      wrap.appendChild(card);
    });
  }

  function renderActivity(items) {
    const wrap = qs("#sec-activity-list");
    if (!wrap) return;
    wrap.replaceChildren();
    if (!items.length) {
      wrap.appendChild(el("p", "muted small", "No matching laptop activity events in the last 24 hours."));
      return;
    }
    const catIcon = { login: "🔑", app: "🪟", social: "💬", security: "🛡️" };
    items.forEach((ev) => {
      const row = el("div", `sec-act-row${ev.suspicious ? " is-suspicious" : ""}`);
      row.appendChild(el("span", `sec-act-cat sec-cat-${ev.category}`, `${catIcon[ev.category] || "•"} ${ev.category}`));
      const body = el("div", "sec-act-body");
      const titleLine = el("div", "sec-act-title-line");
      titleLine.appendChild(el("strong", "", ev.display_name || ev.app_name || ev.event_type));
      if (ev.social_platform) {
        titleLine.appendChild(el("span", "sec-badge sec-badge-social", ev.social_platform));
      }
      if (ev.suspicious) {
        titleLine.appendChild(el("span", "sec-badge sec-badge-critical", "SUSPICIOUS"));
      }
      body.appendChild(titleLine);
      const sub = ev.risk_reason || ev.window_title || ev.event_type.replace(/_/g, " ");
      body.appendChild(el("span", "muted small", sub));
      row.appendChild(body);
      row.appendChild(el("span", "sec-act-time muted small", formatTime(ev.created_at)));
      wrap.appendChild(row);
    });
  }

  async function resolveAlert(id, status, trustApp) {
    await secFetch(`/api/v1/personal/security/alerts/${encodeURIComponent(id)}/resolve`, {
      method: "POST",
      body: { status, trust_app: trustApp },
    });
    await refreshAll();
  }

  async function refreshActivity() {
    const params = new URLSearchParams({ hours: "24", limit: "150" });
    if (state.filter === "suspicious") params.set("suspicious_only", "true");
    else params.set("category", state.filter);
    if (state.search.trim()) params.set("search", state.search.trim());
    const data = await secFetch(`/api/v1/personal/security/activity?${params.toString()}`);
    renderActivity(data.items || []);
  }

  async function refreshAll() {
    try {
      const [overview, alerts] = await Promise.all([
        secFetch("/api/v1/personal/security/overview"),
        secFetch("/api/v1/personal/security/alerts?limit=40"),
      ]);
      renderOverview(overview);
      renderAlerts(alerts.items || []);
      await refreshActivity();
    } catch (err) {
      const wrap = qs("#sec-activity-list");
      if (wrap) wrap.textContent = `Failed to load Security Guard: ${err.message}`;
    }
  }

  function wireControls() {
    if (state.wired) return;
    state.wired = true;

    qs("#sec-away-toggle")?.addEventListener("click", async () => {
      const cur = Boolean(state.overview?.settings?.away_mode);
      await secFetch("/api/v1/personal/security/away-mode", { method: "POST", body: { enabled: !cur } });
      await refreshAll();
    });

    qs("#sec-scan-btn")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      btn.textContent = "Scanning…";
      try {
        await secFetch("/api/v1/personal/security/scan", { method: "POST", body: { include_defender: true } });
        await refreshAll();
      } finally {
        btn.disabled = false;
        btn.textContent = "🔍 Scan Now";
      }
    });

    qs("#sec-defender-scan-btn")?.addEventListener("click", async () => {
      await secFetch("/api/v1/personal/security/defender/quick-scan", { method: "POST" });
      await refreshAll();
    });

    qs("#sec-lock-marda-btn")?.addEventListener("click", () => {
      qs("#sign-out")?.click();
    });

    qs("#sec-clear-resolved-btn")?.addEventListener("click", async () => {
      await secFetch("/api/v1/personal/security/alerts/resolved", { method: "DELETE" });
      await refreshAll();
    });

    qs("#sec-purge-evidence-btn")?.addEventListener("click", async () => {
      await secFetch("/api/v1/personal/security/evidence", { method: "DELETE" });
      await refreshAll();
    });

    qs("#sec-activity-refresh-btn")?.addEventListener("click", refreshAll);

    qs("#sec-activity-clear-btn")?.addEventListener("click", async () => {
      const cat = state.filter === "suspicious" ? "all" : state.filter;
      await secFetch(`/api/v1/personal/security/activity?category=${encodeURIComponent(cat)}`, { method: "DELETE" });
      await refreshAll();
    });

    qs("#sec-activity-search")?.addEventListener("input", (e) => {
      state.search = e.target.value || "";
      refreshActivity().catch(() => {});
    });

    document.querySelectorAll("[data-sec-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.filter = btn.dataset.secFilter || "all";
        document.querySelectorAll("[data-sec-filter]").forEach((b) => b.classList.toggle("active", b === btn));
        refreshActivity().catch(() => {});
      });
    });

    qs("#sec-accept-baselines-btn")?.addEventListener("click", async () => {
      await secFetch("/api/v1/personal/security/baselines/accept", { method: "POST", body: { kind: "all" } });
      await refreshAll();
    });

    qs("#sec-settings-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const body = {
        enabled: Boolean(qs("#sec-set-enabled")?.checked),
        screenshot_on_suspicious: Boolean(qs("#sec-set-screenshot")?.checked),
        alert_sound: Boolean(qs("#sec-set-sound")?.checked),
        watch_social_media: Boolean(qs("#sec-set-social")?.checked),
        watch_remote_tools: Boolean(qs("#sec-set-remote")?.checked),
        watch_malware_indicators: Boolean(qs("#sec-set-malware")?.checked),
        watch_startup_persistence: Boolean(qs("#sec-set-startup")?.checked),
        watch_file_integrity: Boolean(qs("#sec-set-integrity")?.checked),
        prompt_injection_guard: Boolean(qs("#sec-set-prompt")?.checked),
        dlp_secret_redaction: Boolean(qs("#sec-set-dlp")?.checked),
        off_hours_enabled: Boolean(qs("#sec-set-offhours")?.checked),
        off_hours_start: qs("#sec-set-offstart")?.value || "00:00",
        off_hours_end: qs("#sec-set-offend")?.value || "06:00",
        retention_days: Math.max(1, Math.min(90, Number(qs("#sec-set-retention")?.value || 14))),
      };
      await secFetch("/api/v1/personal/security/settings", { method: "PATCH", body });
      await refreshAll();
    });

    qs("#sec-lightbox-close")?.addEventListener("click", closeLightbox);
    qs("#sec-lightbox")?.addEventListener("click", (e) => {
      if (e.target === e.currentTarget) closeLightbox();
    });
  }

  window.refreshMardaSecurityGuard = () => {
    wireControls();
    refreshAll();
    if (!state.pollTimer) {
      state.pollTimer = window.setInterval(() => {
        const panel = qs("#security-content");
        if (panel && !panel.hidden) {
          refreshAll();
        }
      }, 20000);
    }
  };
})();
