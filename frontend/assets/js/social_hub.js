(() => {
  const shState = {
    tab: "overview",
    platforms: [],
    accounts: [],
    inbox: [],
    selectedInboxId: null,
    inboxFilter: "",
    inboxSearch: "",
    platformFilter: "",
    accountFilter: "",
    calendarView: "weekly",
    drafts: [],
    editingDraftId: null,
    notes: [],
    lastAiSummary: "",
    lastAiPrompt: "",
    apTab: "compose",
    apPreviewPlatform: "",
  };

  const PLATFORM_ABBR = {
    linkedin: "in",
    facebook: "fb",
    instagram: "ig",
    youtube: "yt",
    tiktok: "tt",
    x: "X",
    telegram: "tg",
    gmail: "gm",
    whatsapp: "wa",
    threads: "th",
    reddit: "rd",
  };

  const qs = (sel) => document.querySelector(sel);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function makeBadge(text, tone = "") {
    return el("span", `sh-badge${tone ? " " + tone : ""}`, text);
  }

  function platformTag(platform) {
    const wrap = el("span", "sh-platform-badge");
    wrap.append(el("span", "sh-platform-icon", PLATFORM_ABBR[platform] || platform.slice(0, 2).toUpperCase()));
    wrap.append(el("span", "", platform.toUpperCase()));
    return wrap;
  }

  function capTone(status) {
    if (status === "supported_operational") return "ok";
    if (status === "unavailable_via_api") return "danger";
    return "warn";
  }

  function connTone(status) {
    if (status === "connected") return "ok";
    if (status === "expired" || status === "error") return "danger";
    return "warn";
  }

  function safeExternalHref(rawUrl) {
    const val = String(rawUrl || "").trim();
    if (!val) return "";
    if (/^(https?:\/\/|mailto:)/i.test(val)) return val;
    return "";
  }

  function appendRichInlineText(targetEl, rawText) {
    const str = String(rawText || "");
    const re = /(\[[^\]]+\]\(https?:\/\/[^\s)]+\)|[^\n()]{2,80}\s*\n?\(https?:\/\/[^\s()<>]+\)|https?:\/\/[^\s<>()]+|\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)/g;
    let last = 0;
    let m;
    while ((m = re.exec(str)) !== null) {
      if (m.index > last) {
        targetEl.append(document.createTextNode(str.slice(last, m.index)));
      }
      const tok = m[0];
      if (tok.startsWith("[") && tok.includes("](") && tok.endsWith(")")) {
        const idx = tok.indexOf("](");
        const label = tok.slice(1, idx).trim();
        const url = safeExternalHref(tok.slice(idx + 2, -1));
        if (url) {
          const a = document.createElement("a");
          a.className = "sh-msg-link";
          a.href = url;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.title = url;
          a.textContent = label || url;
          targetEl.append(a);
        } else {
          targetEl.append(document.createTextNode(tok));
        }
      } else {
        const ctaMatch = tok.match(/^([\s\S]+?)\s*\n?\((https?:\/\/[^\s()<>]+)\)$/);
        if (ctaMatch) {
          const label = ctaMatch[1].replace(/\s+/g, " ").trim();
          const url = safeExternalHref(ctaMatch[2]);
          if (url) {
            const a = document.createElement("a");
            a.className = "sh-msg-cta-link";
            a.href = url;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            a.title = url;
            a.textContent = `${label || url} ↗`;
            targetEl.append(a);
          } else {
            targetEl.append(document.createTextNode(tok));
          }
        } else if (/^https?:\/\//i.test(tok)) {
          const cleanUrl = tok.replace(/[.,;!?)]+$/, "");
          const tail = tok.slice(cleanUrl.length);
          const safe = safeExternalHref(cleanUrl);
          if (safe) {
            const a = document.createElement("a");
            a.className = "sh-msg-link";
            a.href = safe;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            a.title = safe;
            let shortLabel = safe;
            try {
              const u = new URL(safe);
              shortLabel = safe.length > 68 ? `${u.hostname}${u.pathname.slice(0, 26)}…` : safe;
            } catch {
              shortLabel = safe.slice(0, 60);
            }
            a.textContent = shortLabel;
            targetEl.append(a);
            if (tail) targetEl.append(document.createTextNode(tail));
          } else {
            targetEl.append(document.createTextNode(tok));
          }
        } else if (/^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$/.test(tok)) {
          const a = document.createElement("a");
          a.className = "sh-msg-link";
          a.href = `mailto:${tok}`;
          a.textContent = tok;
          targetEl.append(a);
        } else {
          targetEl.append(document.createTextNode(tok));
        }
      }
      last = m.index + tok.length;
    }
    if (last < str.length) {
      targetEl.append(document.createTextNode(str.slice(last)));
    }
  }

  function renderLinkifiedText(container, text) {
    const raw = String(text || "").trim();
    if (!raw) {
      container.append(el("p", "muted small", "No message text."));
      return;
    }
    const normalized = raw.replace(/\r\n/g, "\n").replace(/\n{3,}/g, "\n\n");
    const ctaMerged = normalized.replace(/([^\n()]{2,80})\n+\((https?:\/\/[^\s()<>]+)\)/g, "$1 ($2)");
    const paras = ctaMerged.split(/\n{2,}/);
    for (const para of paras) {
      const pEl = document.createElement("p");
      const lines = para.split("\n");
      lines.forEach((ln, idx) => {
        if (idx > 0) pEl.append(document.createElement("br"));
        appendRichInlineText(pEl, ln);
      });
      container.append(pEl);
    }
  }

  const SAFE_EMAIL_HTML_TAGS = new Set([
    "p", "div", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "u", "ul", "ol", "li", "blockquote",
    "pre", "code", "table", "thead", "tbody", "tr", "th", "td", "span", "a",
  ]);

  function renderSanitizedEmailHtml(container, htmlStr) {
    const raw = String(htmlStr || "").trim();
    if (!raw) return false;
    const parser = new DOMParser();
    const doc = parser.parseFromString(raw, "text/html");
    const rootWrap = el("div", "sh-email-html");

    const cloneSafe = (node) => {
      if (node.nodeType === Node.TEXT_NODE) {
        const val = node.nodeValue || "";
        if (!val) return null;
        if (/https?:\/\/|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/i.test(val)) {
          const span = document.createElement("span");
          appendRichInlineText(span, val);
          return span;
        }
        return document.createTextNode(val);
      }
      if (node.nodeType !== Node.ELEMENT_NODE) return null;
      const tag = node.tagName.toLowerCase();
      if (["script", "style", "head", "noscript", "iframe", "object", "embed", "svg"].includes(tag)) {
        return null;
      }
      if (!SAFE_EMAIL_HTML_TAGS.has(tag)) {
        const frag = document.createDocumentFragment();
        for (const child of node.childNodes) {
          const safeChild = cloneSafe(child);
          if (safeChild) frag.append(safeChild);
        }
        return frag;
      }
      if (tag === "a") {
        const href = safeExternalHref(node.getAttribute("href"));
        if (!href) {
          const span = document.createElement("span");
          for (const child of node.childNodes) {
            const safeChild = cloneSafe(child);
            if (safeChild) span.append(safeChild);
          }
          return span;
        }
        const a = document.createElement("a");
        a.className = "sh-msg-link";
        a.href = href;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.title = href;
        for (const child of node.childNodes) {
          const safeChild = cloneSafe(child);
          if (safeChild) a.append(safeChild);
        }
        if (!a.textContent.trim()) a.textContent = href;
        return a;
      }
      const outEl = document.createElement(tag);
      for (const child of node.childNodes) {
        const safeChild = cloneSafe(child);
        if (safeChild) outEl.append(safeChild);
      }
      return outEl;
    };

    for (const child of doc.body.childNodes) {
      const safeNode = cloneSafe(child);
      if (safeNode) rootWrap.append(safeNode);
    }
    if (!rootWrap.textContent.trim() && !rootWrap.querySelector("a")) {
      return false;
    }
    container.append(rootWrap);
    return true;
  }

  // ------------------------------------------------------------------
  // Notifications Bell (Global Topbar)
  // ------------------------------------------------------------------
  async function loadSocialNotifications() {
    try {
      const items = await request("/api/v1/social-hub/notifications?limit=25");
      const unread = items.filter((n) => !n.is_read).length;
      const badge = qs("#notification-bell-count");
      if (badge) {
        badge.textContent = String(unread);
        badge.hidden = unread === 0;
      }
      const list = qs("#notif-popover-list");
      if (!list) return;
      list.replaceChildren();
      if (items.length === 0) {
        list.append(el("p", "muted small", "No notifications yet."));
        return;
      }
      for (const n of items) {
        const card = el("div", `notif-item${n.is_read ? "" : " unread"}`);
        const head = el("div", "notif-item-head");
        head.append(el("span", "", n.title), makeBadge(n.priority, n.priority === "urgent" ? "danger" : ""));
        card.append(head, el("p", "muted small", n.body));
        if (!n.is_read) {
          const btn = el("button", "note-action", "Mark read");
          btn.type = "button";
          btn.addEventListener("click", async () => {
            await request(`/api/v1/social-hub/notifications/${n.id}/read`, { method: "POST" });
            await loadSocialNotifications();
          });
          card.append(btn);
        }
        list.append(card);
      }
    } catch {
      // ignore before login
    }
  }

  const bellBtn = qs("#notification-bell-btn");
  const bellPanel = qs("#notification-bell-panel");
  if (bellBtn && bellPanel) {
    bellBtn.addEventListener("click", async () => {
      const nextHidden = !bellPanel.hidden;
      bellPanel.hidden = nextHidden;
      bellBtn.setAttribute("aria-expanded", String(!nextHidden));
      if (!nextHidden) await loadSocialNotifications();
    });
    qs("#notif-mark-all-read")?.addEventListener("click", async () => {
      await request("/api/v1/social-hub/notifications/read-all", { method: "POST" });
      await loadSocialNotifications();
    });
  }

  window.mardaSocialHandleEvent = (evt) => {
    if (!evt || !evt.type) return;
    if (evt.type === "social.notification") {
      showToast(`${evt.data.title}: ${evt.data.body || ""}`);
      loadSocialNotifications();
      if (!qs("#social-content").hidden) loadSocialHub();
    } else if (evt.type === "social.publish.succeeded" || evt.type === "social.publish.failed") {
      showToast(`${evt.data.platform}: ${evt.data.status} — ${evt.data.title || ""}`);
      if (!qs("#social-content").hidden) loadSocialCalendar();
    }
  };

  // ------------------------------------------------------------------
  // Top-level loader & Tab switching
  // ------------------------------------------------------------------
  async function loadSocialHub(initialTab = null) {
    try {
      if (initialTab) {
        applyShTabUi(initialTab);
      }
      const [platforms, accounts, dashboard, notes] = await Promise.all([
        request("/api/v1/social-hub/platforms"),
        request("/api/v1/social-hub/accounts"),
        request("/api/v1/social-hub/dashboard"),
        request("/api/v1/notes").catch(() => []),
      ]);
      shState.platforms = platforms;
      shState.accounts = accounts;
      shState.notes = notes;
      populateSelectors();
      renderTopCounters(dashboard);
      await loadSocialNotifications();
      await refreshActiveTab();
    } catch (error) {
      showToast(`Could not load Social Hub: ${error.message}`);
    }
  }

  window.loadSocialHub = loadSocialHub;
  window.mardaOpenVideoStudio = () => {
    if (typeof window.showMardaSection === "function") {
      window.showMardaSection("social_studio");
    }
    window.setTimeout(() => switchShTab("video_studio"), 40);
  };
  window.mardaAttachMediaToAutoPost = (item) => {
    if (item && item.url) addAttachedMedia(item);
  };
  window.mardaPopulateAutoPostFromVideo = async (project) => {
    switchShTab("calendar");
    let activeProj = project;
    if (activeProj && !activeProj.rendered_video_url && activeProj.id) {
      try {
        showToast("Rendering real MP4 video with animations & voiceover…");
        activeProj = await request(`/api/v1/personal/video-studio/projects/${encodeURIComponent(activeProj.id)}/render-mp4`, {
          method: "POST",
        });
      } catch (err) {
        showToast(`MP4 render warning: ${err.message}`);
      }
    }
    const topicEl = qs("#sh-autopost-topic");
    if (topicEl && activeProj) {
      const tags = Array.isArray(activeProj.hashtags) ? activeProj.hashtags.join(" ") : "";
      topicEl.value = `${activeProj.title}\n\n${activeProj.social_caption || ""}\n\n${tags}`.trim();
      topicEl.dispatchEvent(new Event("input", { bubbles: true }));
    }
    if (activeProj) {
      const linkInp = qs("#sh-media-link-url");
      if (linkInp) linkInp.value = activeProj.attribution_links?.website || activeProj.brand_website || "";
      if (activeProj.rendered_video_url) {
        addAttachedMedia({
          id: activeProj.rendered_video_filename || activeProj.id,
          filename: activeProj.rendered_video_filename || "video.mp4",
          original_name: `${activeProj.title} (MP4 Video)`,
          kind: "video",
          url: activeProj.rendered_video_url,
          mime_type: activeProj.rendered_video_filename?.endsWith(".webm") ? "video/webm" : "video/mp4",
        });
        showToast("🎬 Real MP4 video attached & ready to publish!");
      }
      if (Array.isArray(activeProj.linked_account_ids) && activeProj.linked_account_ids.length) {
        const want = new Set(activeProj.linked_account_ids);
        document.querySelectorAll('input[name="autopost_account"], input[name="pub_account"]').forEach((chk) => {
          chk.checked = want.has(chk.value);
        });
      }
    }
  };

  shState.attachedMedia = [];
  shState.libraryItems = [];
  shState.companiesList = [];

  function mediaKindIcon(kind) {
    if (kind === "video") return "🎬";
    if (kind === "audio") return "🎵";
    if (kind === "image") return "🖼️";
    return "📄";
  }

  function renderAttachedMediaChips() {
    const wrap = qs("#sh-attached-media-chips");
    if (!wrap) return;
    wrap.replaceChildren();
    if (!shState.attachedMedia.length) {
      wrap.append(el("span", "muted small", "No audio, video, document, or image attached (text-only post)."));
      return;
    }
    shState.attachedMedia.forEach((m, idx) => {
      const chip = el("span", `sh-media-chip sh-kind-${m.kind || "document"}`);
      const kb = m.size_bytes ? ` · ${Math.max(1, Math.round(m.size_bytes / 1024))} KB` : "";
      chip.append(el("span", "", `${mediaKindIcon(m.kind)} ${m.original_name || m.filename}${kb}`));
      const rm = el("button", "sh-media-rm", "×");
      rm.type = "button";
      rm.title = "Remove attachment";
      rm.addEventListener("click", () => {
        shState.attachedMedia.splice(idx, 1);
        renderAttachedMediaChips();
      });
      chip.append(rm);
      wrap.append(chip);
    });
  }

  function addAttachedMedia(item) {
    if (!item || !item.url) return;
    if (!shState.attachedMedia.some((x) => x.url === item.url)) {
      shState.attachedMedia.push(item);
      renderAttachedMediaChips();
    }
  }

  async function loadMediaAndWebsitesForCalendar() {
    try {
      const [libRes, compRes] = await Promise.allSettled([
        request("/api/v1/social-hub/media/library"),
        request("/api/v1/company-desk/companies"),
      ]);
      const libSel = qs("#sh-media-library-select");
      if (libRes.status === "fulfilled" && libSel) {
        shState.libraryItems = libRes.value?.items || [];
        libSel.replaceChildren(el("option", "", "Pick from MARDA Library (videos & audio)…"));
        libSel.firstChild.value = "";
        shState.libraryItems.forEach((it) => {
          const opt = document.createElement("option");
          opt.value = it.id;
          opt.textContent = `${mediaKindIcon(it.kind)} ${it.original_name}`;
          libSel.append(opt);
        });
      }
      if (compRes.status === "fulfilled") {
        const list = compRes.value?.items || compRes.value?.companies || [];
        shState.companiesList = list;
        ["#sh-media-website-select", "#sh-fwd-company-select"].forEach((selId) => {
          const sel = qs(selId);
          if (!sel) return;
          const prev = sel.value;
          sel.replaceChildren();
          const blank = document.createElement("option");
          blank.value = "";
          blank.textContent = selId === "#sh-media-website-select" ? "Include Website Link (optional)…" : "Custom Website URL below…";
          sel.append(blank);
          list.forEach((c) => {
            const opt = document.createElement("option");
            opt.value = c.id;
            opt.textContent = `🌐 ${c.name}`;
            sel.append(opt);
          });
          sel.value = prev;
        });
      }
    } catch (_e) {
      // non-fatal
    }
    renderAttachedMediaChips();
  }

  function populateSelectors() {
    const platSelectors = [
      "#sh-global-platform-filter",
      "#social-account-platform",
      "#social-draft-platform",
      "#sh-oauth-connect-platform",
      "#sh-oauth-app-platform",
      "#sh-tok-platform",
      "#sh-auto-platform",
    ];
    for (const sel of platSelectors) {
      const node = qs(sel);
      if (!node) continue;
      const prev = node.value;
      node.replaceChildren();
      if (sel === "#sh-global-platform-filter") {
        const all = el("option", "", "All platforms");
        all.value = "";
        node.append(all);
      }
      for (const p of shState.platforms) {
        if (
          (sel === "#sh-oauth-connect-platform" || sel === "#sh-oauth-app-platform") &&
          p.auth_method === "bot_token"
        ) {
          continue;
        }
        if (sel === "#sh-tok-platform" && (p.auth_method === "bot_token" || p.auth_method === "gmail_bridge")) {
          continue;
        }
        const opt = el("option", "", p.display_name);
        opt.value = p.platform;
        node.append(opt);
      }
      if ([...node.options].some((o) => o.value === prev)) node.value = prev;
    }
    syncOAuthSetupHints();

    const accSel = qs("#sh-global-account-filter");
    if (accSel) {
      const prev = accSel.value;
      accSel.replaceChildren();
      const all = el("option", "", "All accounts");
      all.value = "";
      accSel.append(all);
      for (const a of shState.accounts) {
        const opt = el("option", "", `${a.display_name} (${a.platform})`);
        opt.value = a.id;
        accSel.append(opt);
      }
      if ([...accSel.options].some((o) => o.value === prev)) accSel.value = prev;
    }

    const noteSel = qs("#sh-studio-note-select");
    if (noteSel) {
      noteSel.replaceChildren();
      const none = el("option", "", "Optional: From Knowledge Note…");
      none.value = "";
      noteSel.append(none);
      for (const n of shState.notes) {
        const opt = el("option", "", n.title);
        opt.value = n.id;
        noteSel.append(opt);
      }
    }

    const apNoteSel = qs("#sh-autopost-note");
    if (apNoteSel) {
      apNoteSel.replaceChildren();
      const none = el("option", "", "No source note");
      none.value = "";
      apNoteSel.append(none);
      for (const n of shState.notes) {
        const opt = el("option", "", n.title);
        opt.value = n.id;
        apNoteSel.append(opt);
      }
    }

    const renderAcctChecks = (container, inputName, autoCheckConnected = false) => {
      if (!container) return;
      container.replaceChildren();
      const publishable = shState.accounts.filter((a) => a.platform !== "gmail");
      const hasGmail = shState.accounts.some((a) => a.platform === "gmail");
      if (publishable.length === 0) {
        container.append(el("p", "muted small", "Add or connect a social account first (LinkedIn, Facebook, Telegram, X, Instagram, Threads, YouTube, Reddit)."));
      } else {
        for (const a of publishable) {
          const isConn = a.connection_status === "connected";
          const lbl = el("label", `sh-acct-pill-check ${isConn ? "is-connected" : "is-pending"}`);
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.value = a.id;
          cb.name = inputName;
          cb.dataset.platform = a.platform || "";
          if (autoCheckConnected && isConn) {
            cb.checked = true;
          }
          lbl.append(
            cb,
            el("span", "", `${a.display_name} (${a.platform})`),
            el("span", `sh-badge ${isConn ? "ok" : "warn"}`, isConn ? "CONNECTED" : "PENDING"),
          );
          container.append(lbl);
        }
      }
      if (hasGmail) {
        container.append(el("div", "muted small", "Gmail accounts are managed via Inbox & Email Compose (excluded from social feed auto-posting)."));
      }
    };
    renderAcctChecks(qs("#sh-pub-accounts-checks"), "pub_account", false);
    renderAcctChecks(qs("#sh-autopost-accounts-checks"), "autopost_account", true);
  }

  function renderTopCounters(dashboard) {
    const unread = Number(dashboard.total_unread_inbox || 0);
    qs("#sh-unread-counter").textContent = String(unread);
    qs("#sh-pending-counter").textContent = String(dashboard.pending_responses || 0);
    qs("#sh-kpi-accounts").textContent = `${dashboard.connected_accounts} / ${dashboard.total_accounts}`;
    qs("#sh-kpi-audience").textContent =
      dashboard.total_audience_aggregate === null ? "Unavailable" : dashboard.total_audience_aggregate.toLocaleString();
    qs("#sh-kpi-pending").textContent = `${dashboard.pending_comments} / ${dashboard.unread_messages}`;
    qs("#sh-kpi-publishing").textContent = `${dashboard.scheduled_posts} / ${dashboard.failed_publishing}`;
    const navBadge = qs("#nav-unread-badge");
    if (navBadge) {
      navBadge.textContent = unread > 99 ? "99+" : String(unread);
      navBadge.hidden = unread <= 0;
    }
    const homeUnread = qs("#home-flow-unread");
    if (homeUnread) homeUnread.textContent = unread > 0 ? `${unread} unread` : "All caught up";
    const homeAcc = qs("#home-flow-accounts");
    if (homeAcc) homeAcc.textContent = `${dashboard.connected_accounts || 0} connected`;
  }

  const GROWTH_TABS = new Set(["studio", "video_studio", "calendar", "analytics", "insights", "reports", "automation"]);

  function applyShTabUi(tab) {
    shState.tab = tab;
    const activeGroup = GROWTH_TABS.has(tab) ? "growth" : "desk";
    document.querySelectorAll("[data-sh-tab]").forEach((btn) => {
      const btnGroup = btn.dataset.shGroup || "desk";
      btn.hidden = btnGroup !== activeGroup;
      btn.classList.toggle("active", btn.dataset.shTab === tab);
    });
    if (window.mardaActiveSection === "social") {
      const navTarget = activeGroup === "growth" ? "social_studio" : "social";
      const av = document.querySelector("#app-view");
      if (av) av.dataset.activeSection = navTarget;
      document.body.dataset.activeSection = navTarget;
      document.querySelectorAll(".nav-item").forEach((item) => {
        if (item.dataset.section === "social" || item.dataset.section === "social_studio") {
          const isMatch = item.dataset.section === navTarget;
          item.classList.toggle("active", isMatch);
          item.setAttribute("aria-current", isMatch ? "page" : "false");
        }
      });
    }
    const inboxTabs = new Set(["inbox", "comments", "messages", "mentions"]);
    const sectionMap = {
      overview: "#sh-tab-overview",
      companies: "#sh-tab-companies",
      accounts: "#sh-tab-accounts",
      inbox: "#sh-tab-inbox",
      studio: "#sh-tab-studio",
      video_studio: "#sh-tab-video-studio",
      calendar: "#sh-tab-calendar",
      analytics: "#sh-tab-analytics",
      insights: "#sh-tab-insights",
      reports: "#sh-tab-reports",
      automation: "#sh-tab-automation",
      settings: "#sh-tab-settings",
    };
    const activePanelKey = inboxTabs.has(tab) ? "inbox" : tab;
    for (const [k, sel] of Object.entries(sectionMap)) {
      const panel = qs(sel);
      if (panel) panel.hidden = k !== activePanelKey;
    }
    if (tab === "comments") {
      shState.inboxFilter = "comments";
      qs("#sh-inbox-heading").textContent = "Comments & Replies";
    } else if (tab === "messages") {
      shState.inboxFilter = "direct_messages";
      qs("#sh-inbox-heading").textContent = "Direct Messages & Email";
    } else if (tab === "mentions") {
      shState.inboxFilter = "mentions";
      qs("#sh-inbox-heading").textContent = "Mentions";
    } else if (tab === "inbox") {
      shState.inboxFilter = "";
      qs("#sh-inbox-heading").textContent = "Unified Inbox";
    }
    document.querySelectorAll("[data-inbox-filter]").forEach((b) => {
      b.classList.toggle("active", b.dataset.inboxFilter === shState.inboxFilter);
    });
    const pageTitleEl = document.querySelector("#page-title");
    if (pageTitleEl && window.mardaActiveSection === "social") {
      const titleMap = {
        overview: "Inbox & Desk",
        companies: "Companies & Customer Desk",
        accounts: "Connected Accounts",
        settings: "Social Setup",
        studio: "Content Studio",
        video_studio: "AI Video Studio",
        calendar: "AI Auto-Post & Schedule",
        analytics: "Social Analytics",
        insights: "Audience Insights",
        reports: "Reports",
        automation: "Automation Rules",
      };
      pageTitleEl.textContent = inboxTabs.has(tab) ? "Unified Inbox" : (titleMap[tab] || "Inbox & Desk");
    }
  }

  function switchShTab(tab) {
    applyShTabUi(tab);
    refreshActiveTab();
  }

  async function refreshActiveTab() {
    if (shState.tab === "overview") return loadOverview();
    if (shState.tab === "companies") return window.loadCompanyDesk?.();
    if (shState.tab === "accounts") return loadAccountsTab();
    if (["inbox", "comments", "messages", "mentions"].includes(shState.tab)) return loadInbox();
    if (shState.tab === "studio") return loadStudio();
    if (shState.tab === "video_studio") return window.refreshMardaVideoStudio?.();
    if (shState.tab === "calendar") {
      loadMediaAndWebsitesForCalendar();
      return loadSocialCalendar();
    }
    if (shState.tab === "analytics") return loadAnalytics();
    if (shState.tab === "insights") return loadInsights();
    if (shState.tab === "reports") return loadReports();
    if (shState.tab === "automation") return loadAutomationTab();
    if (shState.tab === "settings") return loadSettingsTab();
  }

  document.querySelectorAll("[data-sh-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchShTab(btn.dataset.shTab));
  });

  qs("#sh-global-platform-filter")?.addEventListener("change", (e) => {
    shState.platformFilter = e.target.value;
    refreshActiveTab();
  });
  qs("#sh-global-account-filter")?.addEventListener("change", (e) => {
    shState.accountFilter = e.target.value;
    refreshActiveTab();
  });
  qs("#sh-quick-create-btn")?.addEventListener("click", () => switchShTab("studio"));
  qs("#sh-toggle-ai-bar")?.addEventListener("click", () => {
    const drawer = qs("#sh-ai-drawer");
    const btn = qs("#sh-toggle-ai-bar");
    if (!drawer) return;
    drawer.hidden = !drawer.hidden;
    if (btn) btn.setAttribute("aria-expanded", String(!drawer.hidden));
    if (!drawer.hidden) qs("#sh-ai-command-input")?.focus();
  });
  qs("#sh-sync-all-btn")?.addEventListener("click", async () => {
    try {
      const res = await request("/api/v1/social-hub/sync-all", { method: "POST" });
      showToast(`Sync completed across ${res.length} account(s).`);
      await loadSocialHub();
    } catch (e) {
      showToast(`Sync failed: ${e.message}`);
    }
  });

  // ------------------------------------------------------------------
  // AI Social Media Manager Command Bar
  // ------------------------------------------------------------------
  function stripMarkdownForPost(text) {
    return String(text || "")
      .replace(/```[\s\S]*?```/g, (m) => m.replace(/```/g, ""))
      .replace(/^#{1,6}\s+/gm, "")
      .replace(/\*\*([^*]+)\*\*/g, "$1")
      .replace(/\*([^*\n]+)\*/g, "$1")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/^\s*[*•]\s+/gm, "• ")
      .trim();
  }

  function buildShortTitleFromText(text, fallback = "MARDA Post") {
    const clean = stripMarkdownForPost(text);
    const first = clean.split(/\r?\n/).find((l) => l.trim().length > 3) || fallback;
    return first.trim().slice(0, 120);
  }

  function switchAutopostTab(tab) {
    shState.apTab = tab;
    document.querySelectorAll("[data-ap-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.apTab === tab);
    });
    const composePane = qs("#sh-ap-pane-compose");
    const previewPane = qs("#sh-ap-pane-preview");
    if (composePane) composePane.hidden = tab !== "compose";
    if (previewPane) previewPane.hidden = tab !== "preview";
    if (tab === "preview") renderAutopostPlatformPreviews();
  }

  async function runAiManagerCommand(command) {
    const out = qs("#sh-ai-command-output");
    out.hidden = false;
    out.replaceChildren(el("p", "muted small", "Running command against real Social Hub data…"));
    try {
      const res = await request("/api/v1/social-hub/assistant/command", {
        method: "POST",
        body: JSON.stringify({ command }),
      });
      const rawSummary = String(res.summary || "");
      const cleanSummary = stripMarkdownForPost(rawSummary);
      shState.lastAiSummary = cleanSummary;
      shState.lastAiPrompt = command;

      out.replaceChildren();

      // Forward & Coordinate Action Bar (right at top so always visible)
      const fwdBar = el("div", "marda-forward-bar");
      fwdBar.append(el("span", "muted small", "Forward:"));

      const toAutoPostBtn = el("button", "button button-primary sh-btn-sm marda-fwd-btn", "🚀 Forward to AI Auto-Post");
      toAutoPostBtn.type = "button";
      toAutoPostBtn.addEventListener("click", () => {
        switchShTab("calendar");
        switchAutopostTab("compose");
        const ta = qs("#sh-autopost-topic");
        if (ta) ta.value = cleanSummary.slice(0, 6000);
        qs("#sh-ai-autopost-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
        ta?.focus();
        showToast("Forwarded to AI Auto-Post — pick accounts & schedule.");
      });

      const toStudioBtn = el("button", "button button-secondary sh-btn-sm marda-fwd-btn", "✍️ Draft in Studio");
      toStudioBtn.type = "button";
      toStudioBtn.addEventListener("click", () => {
        switchShTab("studio");
        const tEl = qs("#social-draft-title");
        const cEl = qs("#social-draft-content");
        if (tEl) tEl.value = buildShortTitleFromText(cleanSummary, command.slice(0, 100));
        if (cEl) cEl.value = cleanSummary;
        tEl?.focus();
        showToast("Copied into Content Studio — refine & save draft.");
      });

      const toKnowledgeBtn = el("button", "button button-secondary sh-btn-sm marda-fwd-btn", "📚 Save to Knowledge");
      toKnowledgeBtn.type = "button";
      toKnowledgeBtn.addEventListener("click", async () => {
        toKnowledgeBtn.disabled = true;
        try {
          await request("/api/v1/personal/knowledge", {
            method: "POST",
            body: JSON.stringify({
              title: buildShortTitleFromText(cleanSummary, command.slice(0, 100)),
              kind: "note",
              content: rawSummary,
              summary: cleanSummary.slice(0, 400),
              origin: "social_ai",
              topic: "social",
              on_duplicate: "merge",
            }),
          });
          toKnowledgeBtn.textContent = "✓ Saved";
          showToast("Saved AI response to Knowledge Library.");
          if (typeof window.mardaRefreshRelatedSections === "function") {
            await window.mardaRefreshRelatedSections(["knowledge"]);
          }
        } catch (err) {
          toKnowledgeBtn.disabled = false;
          showToast(err.message);
        }
      });

      const toTaskBtn = el("button", "button button-secondary sh-btn-sm marda-fwd-btn", "✅ Create Task");
      toTaskBtn.type = "button";
      toTaskBtn.addEventListener("click", () => {
        if (typeof window.showMardaSection === "function") window.showMardaSection("tasks");
        const tEl = qs("#workspace-task-title");
        const dEl = qs("#workspace-task-description");
        if (tEl) tEl.value = buildShortTitleFromText(cleanSummary, command.slice(0, 100));
        if (dEl) dEl.value = cleanSummary.slice(0, 3000);
        tEl?.focus();
        showToast("Task form pre-filled from Social AI answer.");
      });

      const copyBtn = el("button", "button button-secondary sh-btn-sm marda-fwd-btn", "📋 Copy");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", async () => {
        await navigator.clipboard?.writeText(cleanSummary).catch(() => null);
        showToast("Copied response.");
      });

      const closeBtn = el("button", "note-action", "✕ Close");
      closeBtn.type = "button";
      closeBtn.addEventListener("click", () => {
        out.hidden = true;
      });

      fwdBar.append(toAutoPostBtn, toStudioBtn, toKnowledgeBtn, toTaskBtn, copyBtn, closeBtn);
      out.append(fwdBar);

      const summaryBox = el("div", "sh-email-viewer");
      if (typeof window.renderMardaMarkdown === "function") {
        summaryBox.append(window.renderMardaMarkdown(rawSummary));
      } else {
        renderLinkifiedText(summaryBox, rawSummary);
      }
      out.append(summaryBox);
      if (res.accounts_checked?.length) {
        out.append(el("div", "small muted", `Accounts checked: ${res.accounts_checked.join(" · ")}`));
      }
      if (res.actions_performed?.length) {
        out.append(el("div", "small", `Actions: ${res.actions_performed.join(" · ")}`));
      }
      if (res.pending_items?.length) {
        out.append(el("div", "small", `Pending: ${res.pending_items.join(" · ")}`));
      }
      if (res.limitations?.length) {
        out.append(el("div", "small muted", `Limitations: ${res.limitations.join(" · ")}`));
      }
      await refreshActiveTab();
    } catch (e) {
      out.replaceChildren(el("p", "form-error", e.message));
    }
  }

  qs("#sh-ai-command-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const cmd = qs("#sh-ai-command-input").value.trim();
    if (cmd) runAiManagerCommand(cmd);
  });
  document.querySelectorAll("[data-ai-cmd]").forEach((btn) => {
    btn.addEventListener("click", () => {
      qs("#sh-ai-command-input").value = btn.dataset.aiCmd;
      runAiManagerCommand(btn.dataset.aiCmd);
    });
  });

  async function openAccountInbox(accountId, platform, filterKey = "") {
    shState.platformFilter = platform || "";
    shState.accountFilter = accountId || "";
    const platSel = qs("#sh-global-platform-filter");
    const accSel = qs("#sh-global-account-filter");
    if (platSel) platSel.value = shState.platformFilter;
    if (accSel) accSel.value = shState.accountFilter;
    applyShTabUi("inbox");
    shState.inboxFilter = filterKey;
    document.querySelectorAll("[data-inbox-filter]").forEach((b) => {
      b.classList.toggle("active", b.dataset.inboxFilter === filterKey);
    });
    const heading = qs("#sh-inbox-heading");
    if (heading) {
      const labelMap = {
        "": "Unified Inbox",
        unread: "Unread Messages",
        urgent: "Must-Read & Urgent",
      };
      heading.textContent = labelMap[filterKey] || "Unified Inbox";
    }
    await loadInbox();
  }

  let shDigestPeriod = "morning";

  async function loadCommunicationDigest(period = shDigestPeriod, syncFirst = false) {
    shDigestPeriod = period;
    const grid = qs("#sh-digest-accounts");
    const meta = qs("#sh-digest-meta");
    if (!grid) return;

    const btnMap = {
      morning: qs("#sh-digest-morning-btn"),
      day_long: qs("#sh-digest-day-btn"),
      all_unread: qs("#sh-digest-unread-btn"),
    };
    for (const [k, btn] of Object.entries(btnMap)) {
      if (btn) btn.classList.toggle("active", k === period);
    }

    const params = new URLSearchParams({ period });
    if (shState.platformFilter) params.set("platform", shState.platformFilter);
    if (shState.accountFilter) params.set("account_id", shState.accountFilter);
    if (syncFirst) params.set("sync_first", "true");

    const digest = await request(`/api/v1/social-hub/digest?${params.toString()}`);
    if (meta) {
      meta.textContent =
        `${period.replace("_", " ").toUpperCase()} (${digest.date}) · ` +
        `${digest.accounts_connected}/${digest.accounts_total} account(s) connected · ` +
        `${digest.total_messages} message(s) · ${digest.total_unread} unread · ` +
        `${digest.total_urgent} must-read`;
    }

    grid.replaceChildren();
    const accounts = [...(digest.by_account || [])].sort((a, b) => {
      const aConn = a.connection_status === "connected" ? 1 : 0;
      const bConn = b.connection_status === "connected" ? 1 : 0;
      if (bConn !== aConn) return bConn - aConn;
      if ((b.urgent_count || 0) !== (a.urgent_count || 0)) return (b.urgent_count || 0) - (a.urgent_count || 0);
      return (b.unread_count || 0) - (a.unread_count || 0);
    });
    if (accounts.length === 0) {
      grid.append(el("p", "muted small", "No accounts configured yet. Connect Gmail, Telegram, WhatsApp, or social accounts to view per-account hubs."));
      return;
    }

    for (const acc of accounts) {
      const isConnected = acc.connection_status === "connected";
      const hasUrgent = (acc.urgent_count || 0) > 0;
      const platKey = String(acc.platform || "other").toLowerCase();
      const card = el("div", `sh-account-tile${hasUrgent ? " has-urgent" : ""}${isConnected ? " is-connected" : " is-pending"}`);
      card.dataset.platform = platKey;

      const head = el("div", "sh-tile-head");
      const titleGroup = el("div", "sh-tile-title-group");
      titleGroup.append(
        platformTag(acc.platform),
        el("strong", "sh-tile-name", acc.display_name || acc.account_identifier),
      );
      head.append(
        titleGroup,
        makeBadge(isConnected ? "Connected" : "Pending", connTone(acc.connection_status)),
      );
      card.append(head);

      const stats = el("div", "sh-tile-stats");
      const mkStat = (lbl, val, toneCls, filterKey) => {
        const b = el("button", `sh-tile-stat ${toneCls}`);
        b.type = "button";
        b.title = `Open ${lbl} for ${acc.display_name || acc.account_identifier}`;
        b.append(el("strong", "sh-tile-stat-val", String(val || 0)), el("span", "sh-tile-stat-lbl", lbl));
        b.addEventListener("click", () => openAccountInbox(acc.account_id, acc.platform, filterKey));
        return b;
      };
      stats.append(
        mkStat("Inbox", acc.total_messages, "stat-inbox", ""),
        mkStat("Unread", acc.unread_count, "stat-unread", "unread"),
        mkStat("Must Read", acc.urgent_count, hasUrgent ? "stat-urgent active-alert" : "stat-urgent", "urgent"),
      );
      card.append(stats);

      const previewItems = hasUrgent ? (acc.urgent_items || []) : (acc.recent_items || []);
      const previewBox = el("div", "sh-tile-preview");
      previewBox.hidden = true;
      for (const msg of previewItems.slice(0, 5)) {
        const row = el("button", "sh-tile-preview-row");
        row.type = "button";
        const dot = el("span", `sh-prio-dot prio-${String(msg.priority || "normal").toLowerCase()}`);
        const textWrap = el("span", "sh-tile-preview-text");
        const senderClean = String(msg.sender_name || "Sender").replace(/\s*<[^>]+>/g, "").trim();
        const subjClean = String(msg.subject || msg.body_preview || "").replace(/\s+/g, " ").trim().slice(0, 62);
        textWrap.append(
          el("strong", "", senderClean),
          el("span", "muted", subjClean ? ` — ${subjClean}` : ""),
        );
        row.append(dot, textWrap);
        row.addEventListener("click", async () => {
          await openAccountInbox(acc.account_id, acc.platform, hasUrgent ? "urgent" : "");
          await selectInboxItem(msg.id);
        });
        previewBox.append(row);
      }

      const actions = el("div", "sh-tile-actions");
      if (isConnected) {
        const openBtn = el("button", "button button-primary sh-btn-sm", "Open Inbox");
        openBtn.type = "button";
        openBtn.addEventListener("click", () => openAccountInbox(acc.account_id, acc.platform, ""));
        actions.append(openBtn);
        if (previewItems.length > 0) {
          const baseLbl = hasUrgent ? `Preview Must-Read (${previewItems.length})` : `Quick Preview (${previewItems.length})`;
          const prevBtn = el("button", "button button-secondary sh-btn-sm", baseLbl);
          prevBtn.type = "button";
          prevBtn.addEventListener("click", () => {
            previewBox.hidden = !previewBox.hidden;
            prevBtn.textContent = previewBox.hidden ? baseLbl : "Hide Preview";
          });
          actions.append(prevBtn);
        }
      } else {
        const connBtn = el("button", "button button-secondary sh-btn-sm", "Connect Account →");
        connBtn.type = "button";
        connBtn.addEventListener("click", () => switchShTab("accounts"));
        actions.append(connBtn);
      }

      card.append(actions);
      if (previewItems.length > 0) card.append(previewBox);
      grid.append(card);
    }
  }

  qs("#sh-digest-morning-btn")?.addEventListener("click", () => loadCommunicationDigest("morning", false));
  qs("#sh-digest-day-btn")?.addEventListener("click", () => loadCommunicationDigest("day_long", false));
  qs("#sh-digest-unread-btn")?.addEventListener("click", () => loadCommunicationDigest("all_unread", false));
  qs("#sh-digest-sync-btn")?.addEventListener("click", async () => {
    const btn = qs("#sh-digest-sync-btn");
    if (btn) btn.disabled = true;
    try {
      await loadCommunicationDigest(shDigestPeriod, true);
      await loadOverview();
      showToast("All connected accounts synced and briefing updated.");
    } catch (e) {
      showToast(`Sync failed: ${e.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  // ------------------------------------------------------------------
  // 1. Overview Tab
  // ------------------------------------------------------------------
  async function loadActivityFeedIfExpanded() {
    const drawer = qs("#sh-activity-drawer");
    if (drawer && !drawer.open) return;
    const feedEl = qs("#sh-activity-feed");
    if (!feedEl) return;

    const params = new URLSearchParams();
    if (shState.platformFilter) params.set("platform", shState.platformFilter);
    if (shState.accountFilter) params.set("account_id", shState.accountFilter);
    const typeF = qs("#sh-feed-type-filter")?.value;
    const prioF = qs("#sh-feed-priority-filter")?.value;
    const reqF = qs("#sh-feed-requires-response")?.checked;
    if (typeF) params.set("activity_type", typeF);
    if (prioF) params.set("priority", prioF);
    if (reqF) params.set("requires_response", "true");

    const acctNameById = new Map((shState.accounts || []).map((a) => [a.id, a.display_name || a.account_identifier]));
    const feed = await request(`/api/v1/social-hub/activity?${params.toString()}`);
    feedEl.replaceChildren();
    if (feed.length === 0) {
      feedEl.append(el("p", "muted small", "No recorded social activity yet. Connect an account and click Sync all to pull live activity."));
      return;
    }
    for (const item of feed) {
      const card = el("div", "sh-card");
      const head = el("div", "sh-card-head");
      const acctLabel = acctNameById.get(item.account_id);
      head.append(
        platformTag(item.platform),
        el("strong", "small", `${item.title}${acctLabel ? ` · ${acctLabel}` : ""}`),
        makeBadge(item.priority, item.priority === "urgent" || item.priority === "high" ? "danger" : ""),
      );
      const compactSummary = String(item.summary || "").replace(/\s+/g, " ").trim().slice(0, 140);
      card.append(head);
      if (compactSummary) card.append(el("p", "muted small", compactSummary));

      const foot = el("div", "sh-action-row");
      foot.append(el("span", "muted small", item.timestamp));
      if (item.source_id && item.activity_type !== "post") {
        const openInbox = el("button", "sh-pill", "Open in Inbox & Reply");
        openInbox.type = "button";
        openInbox.addEventListener("click", async () => {
          document.querySelector('[data-sh-tab="inbox"]')?.click();
          await selectInboxItem(item.source_id);
        });
        foot.append(openInbox);
      }
      const safeUrl = safeExternalHref(item.original_url);
      if (safeUrl) {
        const extLink = el("a", "sh-pill", item.platform === "gmail" ? "Open in Gmail ↗" : "Open original ↗");
        extLink.href = safeUrl;
        extLink.target = "_blank";
        extLink.rel = "noopener noreferrer";
        foot.append(extLink);
      }
      card.append(foot);
      feedEl.append(card);
    }
  }

  async function loadOverview() {
    await Promise.all([
      loadCommunicationDigest(shDigestPeriod, false).catch(() => null),
      loadActivityFeedIfExpanded().catch(() => null),
    ]);
    const accEl = qs("#sh-overview-accounts");
    if (accEl) {
      accEl.replaceChildren();
      for (const a of shState.accounts) {
        const card = el("div", "sh-card");
        const head = el("div", "sh-card-head");
        head.append(platformTag(a.platform), el("strong", "small", a.display_name), makeBadge(a.connection_status, connTone(a.connection_status)));
        card.append(head);
        accEl.append(card);
      }
    }
  }

  qs("#sh-activity-drawer")?.addEventListener("toggle", (e) => {
    if (e.currentTarget?.open) loadActivityFeedIfExpanded();
  });

  ["#sh-feed-type-filter", "#sh-feed-priority-filter", "#sh-feed-requires-response"].forEach((sel) => {
    qs(sel)?.addEventListener("change", loadActivityFeedIfExpanded);
  });

  // ------------------------------------------------------------------
  // 2. Connected Accounts Tab
  // ------------------------------------------------------------------
  function kindBadge(acc) {
    const kind = String(acc.connection_kind || "");
    if (kind === "telegram_bot") {
      return el("span", "sh-kind-badge sh-kind-bot", "TELEGRAM BOT");
    }
    if (kind === "telegram_personal") {
      return el("span", "sh-kind-badge sh-kind-personal", "TELEGRAM PERSONAL");
    }
    if (kind === "whatsapp_business_cloud") {
      return el("span", "sh-kind-badge sh-kind-business", "WHATSAPP BUSINESS API");
    }
    return null;
  }

  async function refreshConnectionConfigStatuses() {
    const tgStatusEl = qs("#sh-tg-personal-config-status");
    const tgBadgeEl = qs("#sh-tg-tdlib-state-badge");
    const tgIdBox = qs("#sh-tg-personal-identity");
    const tgUserLbl = qs("#sh-tg-personal-user-label");
    const twoFaForm = qs("#sh-tg-2fa-form");
    const twoFaHint = qs("#sh-tg-2fa-hint");
    const waStatusEl = qs("#sh-wa-webhook-status");
    if (tgStatusEl) {
      try {
        const st = await request("/api/v1/social-hub/telegram/personal/state");
        const verLabel = st.tdlib_available ? `TDLib ${st.tdlib_version}` : "TDLib missing";
        if (tgBadgeEl) {
          tgBadgeEl.textContent = String(st.auth_state || "unstarted").replace("authorizationState", "").toUpperCase();
        }
        tgStatusEl.textContent = st.configured
          ? `${verLabel} · api_id: ${st.api_id_masked} · State: ${st.auth_state}`
          : `${verLabel} · Enter your Telegram api_id and api_hash from https://my.telegram.org to authorize your personal account.`;
        const apiDetails = qs("#sh-tg-api-keys-details");
        if (apiDetails) {
          apiDetails.open = !st.configured;
        }
        if (tgIdBox && tgUserLbl) {
          if (st.authorized && st.user) {
            tgIdBox.hidden = false;
            tgUserLbl.textContent = `Connected: ${st.user.display_name} (${st.user.username || st.user.external_id})`;
          } else {
            tgIdBox.hidden = true;
          }
        }
        if (twoFaForm) {
          const need2fa = st.auth_state === "authorizationStateWaitPassword";
          twoFaForm.hidden = !need2fa;
          if (twoFaHint) {
            twoFaHint.textContent = st.password_hint ? `Password hint: ${st.password_hint}` : "";
          }
        }
      } catch (_err) {
        tgStatusEl.textContent = "Could not load TDLib personal account status.";
      }
    }
    if (waStatusEl) {
      try {
        const wcfg = await request("/api/v1/social-hub/webhooks/whatsapp/config");
        waStatusEl.textContent = wcfg.configured
          ? `Webhook configured (${wcfg.webhook_path}) · HMAC signature verification: ${wcfg.has_app_secret ? "enabled" : "verify_token only"}`
          : `Webhook path: ${wcfg.webhook_path} (save Verify Token to activate Meta verification)`;
      } catch (_err) {
        // leave default label
      }
    }
  }

  function loadAccountsTab() {
    refreshConnectionConfigStatuses();
    const regEl = qs("#sh-platform-registry");
    regEl.replaceChildren();
    for (const p of shState.platforms) {
      const card = el("div", "sh-card");
      const head = el("div", "sh-card-head");
      const platAccounts = shState.accounts.filter((a) => a.platform === p.platform);
      const connectedAccts = platAccounts.filter((a) => a.connection_status === "connected");
      head.append(
        platformTag(p.platform),
        connectedAccts.length > 0
          ? makeBadge(`CONNECTED (${connectedAccts.length})`, "ok")
          : makeBadge("NOT CONNECTED", ""),
        makeBadge(p.auth_method),
      );
      const caps = el("div", "sh-cap-grid");
      for (const c of p.capabilities) {
        const b = makeBadge(`${c.name}: ${c.status.replaceAll("_", " ")}`, capTone(c.status));
        b.title = c.notes || "";
        caps.append(b);
      }
      const connRow = el("div", "sh-plat-conn-row");
      const quickConnect = el("button", "button button-primary sh-btn-sm", connectedAccts.length > 0 ? `+ Connect Another` : `Connect ${p.display_name || p.platform}`);
      quickConnect.type = "button";
      quickConnect.addEventListener("click", async () => {
        if (p.platform === "telegram") {
          qs("#sh-tg-personal-card")?.scrollIntoView({ behavior: "smooth", block: "center" });
          qs("#sh-tg-qr-start-btn")?.focus();
          showToast("Click 'Show Telegram QR Code' or use Bot Token below.");
          return;
        }
        if (p.platform === "whatsapp") {
          qs("#sh-wa-companion-card")?.scrollIntoView({ behavior: "smooth", block: "center" });
          qs("#sh-wa-open-web-qr-btn")?.focus();
          showToast("Scan WhatsApp Web QR or connect Business Cloud API below.");
          return;
        }
        try {
          const res = await request("/api/v1/social-hub/oauth/connect", {
            method: "POST",
            body: JSON.stringify({ platform: p.platform }),
          });
          awaitingOAuthWindow = true;
          window.open(res.authorization_url, "_blank", "noopener");
          showToast(`Opened ${p.display_name || p.platform} authorization window.`);
        } catch (err) {
          const tokSel = qs("#sh-tok-platform");
          if (tokSel) tokSel.value = p.platform;
          qs("#sh-token-connect-form")?.scrollIntoView({ behavior: "smooth", block: "center" });
          showToast(`${p.display_name || p.platform}: configure OAuth in Setup or paste a token below (${err.message}).`);
        }
      });
      connRow.append(quickConnect);
      if (connectedAccts.length > 0) {
        const quickDisc = el("button", "button button-secondary sh-btn-sm sh-btn-danger-soft", connectedAccts.length > 1 ? `Disconnect (${connectedAccts.length})` : "Disconnect");
        quickDisc.type = "button";
        quickDisc.addEventListener("click", async () => {
          const target = connectedAccts[0];
          const msg = connectedAccts.length > 1
            ? `Disconnect ${target.display_name} (${target.platform})? You can disconnect remaining accounts in Your Accounts below.`
            : `Disconnect ${target.display_name} (${target.platform}) and remove its tokens?`;
          if (!window.confirm(msg)) return;
          const endpoint = target.connection_kind === "telegram_personal"
            ? `/api/v1/social-hub/accounts/${target.id}/logout?confirmed=true`
            : `/api/v1/social-hub/accounts/${target.id}/disconnect?confirmed=true`;
          await request(endpoint, { method: "POST" });
          showToast(`Disconnected ${target.display_name}.`);
          await loadSocialHub();
        });
        connRow.append(quickDisc);
      }
      card.append(head, connRow, caps);
      if (p.api_limitations?.length) {
        card.append(el("p", "muted small", p.api_limitations[0]));
      }
      regEl.append(card);
    }

    const list = qs("#social-account-list");
    list.replaceChildren();
    if (shState.accounts.length === 0) {
      list.append(el("p", "muted small", "No accounts added yet."));
      return;
    }
    for (const acc of shState.accounts) {
      const card = el("article", "sh-card");
      const head = el("div", "sh-card-head");
      const kBadge = kindBadge(acc);
      head.append(
        platformTag(acc.platform),
        ...(kBadge ? [kBadge] : []),
        makeBadge(acc.connection_status.replaceAll("_", " "), connTone(acc.connection_status)),
      );
      card.append(
        head,
        el("strong", "", `${acc.display_name} (${acc.username || acc.account_identifier})`),
        el("p", "muted small", `Auth: ${acc.auth_status} (${acc.auth_method}) · Scopes: ${(acc.granted_scopes || []).join(", ") || "None"}`),
        el("p", "muted small", `Last sync: ${acc.last_synced_at || "Never"} · Token expiry: ${acc.token_expires_at || "N/A"}`),
        el("p", "muted small", acc.connection_note),
      );
      const caps = el("div", "sh-cap-grid");
      for (const c of acc.capabilities || []) {
        const b = makeBadge(`${c.name}: ${c.status.replaceAll("_", " ")}`, capTone(c.status));
        b.title = c.notes || "";
        caps.append(b);
      }
      card.append(caps);

      const actions = el("div", "sh-action-row");
      if (acc.auth_method && acc.auth_method !== "none") {
        const verifyBtn = el("button", "note-action", "Verify live");
        verifyBtn.type = "button";
        verifyBtn.addEventListener("click", async () => {
          verifyBtn.disabled = true;
          try {
            const v = await request(`/api/v1/social-hub/accounts/${acc.id}/verify`, { method: "POST" });
            if (v.verified) {
              showToast(`Verified ${acc.platform}: active connection confirmed.`);
            } else {
              showToast(`${acc.platform} verification: ${v.connection_status} — ${v.error || "check credentials"}`);
            }
            await loadSocialHub();
          } catch (e) {
            showToast(`Verify failed: ${e.message}`);
          } finally {
            verifyBtn.disabled = false;
          }
        });
        actions.append(verifyBtn);
      }

      if (acc.connection_status === "connected") {
        const syncBtn = el("button", "note-action", "Sync now");
        syncBtn.type = "button";
        syncBtn.addEventListener("click", async () => {
          try {
            const res = await request(`/api/v1/social-hub/accounts/${acc.id}/sync`, { method: "POST" });
            const warnNote = Array.isArray(res.warnings) && res.warnings.length > 0
              ? ` (${res.warnings[0]})`
              : "";
            showToast(`Synced ${acc.platform}: ${res.items_new} new item(s).${warnNote}`);
            await loadSocialHub();
          } catch (e) {
            showToast(`Sync failed: ${e.message}`);
          }
        });
        actions.append(syncBtn);

        const discLabel = acc.connection_kind === "telegram_personal" ? "Log Out & Revoke Session" : "Disconnect";
        const discBtn = el("button", "note-action", discLabel);
        discBtn.type = "button";
        discBtn.addEventListener("click", async () => {
          if (!window.confirm(`${discLabel} for ${acc.display_name}?`)) return;
          const endpoint = acc.connection_kind === "telegram_personal"
            ? `/api/v1/social-hub/accounts/${acc.id}/logout?confirmed=true`
            : `/api/v1/social-hub/accounts/${acc.id}/disconnect?confirmed=true`;
          await request(endpoint, { method: "POST" });
          showToast(acc.connection_kind === "telegram_personal"
            ? "Logged out of Personal Telegram and cleared session."
            : "Account disconnected and tokens removed.");
          await loadSocialHub();
        });
        actions.append(discBtn);
      }

      if (acc.auth_method !== "bot_token" && acc.auth_method !== "access_token" && acc.auth_method !== "mtproto_user" && acc.auth_method !== "tdlib_user") {
        const reconBtn = el("button", "note-action", "Reconnect OAuth");
        reconBtn.type = "button";
        reconBtn.addEventListener("click", async () => {
          try {
            const res = await request(`/api/v1/social-hub/accounts/${acc.id}/reconnect`, { method: "POST" });
            window.open(res.authorization_url, "_blank", "noopener");
            showToast("OAuth authorization window opened.");
          } catch (e) {
            showToast(e.message);
          }
        });
        actions.append(reconBtn);
      }

      const refBtn = el("button", "note-action", "Refresh permissions");
      refBtn.type = "button";
      refBtn.addEventListener("click", async () => {
        await request(`/api/v1/social-hub/accounts/${acc.id}/refresh-permissions`, { method: "POST" });
        showToast("Capabilities refreshed.");
        await loadSocialHub();
      });
      actions.append(refBtn);

      const delBtn = el("button", "note-action", "Remove");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        if (!window.confirm(`Remove ${acc.display_name} from MARDA?`)) return;
        await request(`/api/v1/social-hub/accounts/${acc.id}?confirmed=true`, { method: "DELETE" });
        showToast("Account removed.");
        await loadSocialHub();
      });
      actions.append(delBtn);

      card.append(actions);
      list.append(card);
    }
  }

  qs("#sh-start-oauth-btn")?.addEventListener("click", async () => {
    const platform = qs("#sh-oauth-connect-platform").value;
    try {
      const res = await request("/api/v1/social-hub/oauth/connect", {
        method: "POST",
        body: JSON.stringify({ platform }),
      });
      window.open(res.authorization_url, "_blank", "noopener");
      showToast(`Opened ${platform} authorization window.`);
    } catch (e) {
      showToast(e.message);
    }
  });

  qs("#sh-token-connect-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const platform = qs("#sh-tok-platform").value;
    const rawScopes = qs("#sh-tok-scopes").value.trim();
    const scopes = rawScopes ? rawScopes.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean) : null;
    try {
      const acc = await request(`/api/v1/social-hub/accounts/${platform}/connect-token`, {
        method: "POST",
        body: JSON.stringify({
          access_token: qs("#sh-tok-access").value,
          refresh_token: qs("#sh-tok-refresh").value || null,
          scopes,
          external_account_id: qs("#sh-tok-ext-id").value || "",
        }),
      });
      e.target.reset();
      showToast(`Verified & connected ${acc.display_name} (${acc.platform}).`);
      await loadSocialHub();
    } catch (err) {
      showToast(`Token connection failed: ${err.message}`);
    }
  });

  qs("#sh-telegram-connect-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/social-hub/accounts/telegram/connect", {
        method: "POST",
        body: JSON.stringify({
          bot_token: qs("#sh-tg-token").value,
          default_chat_id: qs("#sh-tg-chat-id").value,
          display_name: qs("#sh-tg-name").value,
        }),
      });
      e.target.reset();
      showToast("Telegram bot connected and token encrypted at rest.");
      await loadSocialHub();
    } catch (err) {
      showToast(`Telegram connection failed: ${err.message}`);
    }
  });

  qs("#sh-whatsapp-connect-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/social-hub/accounts/whatsapp/connect", {
        method: "POST",
        body: JSON.stringify({
          phone_number_id: qs("#sh-wa-phone-id").value,
          access_token: qs("#sh-wa-token").value,
          default_recipient: qs("#sh-wa-recipient").value,
          display_name: qs("#sh-wa-name").value,
        }),
      });
      e.target.reset();
      showToast("WhatsApp Cloud API verified and connected.");
      await loadSocialHub();
    } catch (err) {
      showToast(`WhatsApp connection failed: ${err.message}`);
    }
  });

  qs("#sh-wa-webhook-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await request("/api/v1/social-hub/webhooks/whatsapp/config", {
        method: "PUT",
        body: JSON.stringify({
          verify_token: qs("#sh-wa-webhook-verify-token").value,
          app_secret: qs("#sh-wa-webhook-app-secret").value || null,
        }),
      });
      e.target.reset();
      showToast(`WhatsApp webhook saved (${res.webhook_path}).`);
      await refreshConnectionConfigStatuses();
    } catch (err) {
      showToast(`WhatsApp webhook error: ${err.message}`);
    }
  });

  let tgLoginId = "";
  let tgQrTimer = null;

  function stopTgQrPolling() {
    if (tgQrTimer) {
      window.clearInterval(tgQrTimer);
      tgQrTimer = null;
    }
  }

  qs("#sh-tg-personal-config-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/social-hub/telegram/personal/config", {
        method: "PUT",
        body: JSON.stringify({
          api_id: Number(qs("#sh-tg-api-id").value),
          api_hash: qs("#sh-tg-api-hash").value,
        }),
      });
      e.target.reset();
      showToast("Personal Telegram MTProto API keys saved encrypted.");
      await refreshConnectionConfigStatuses();
    } catch (err) {
      showToast(`Could not save Telegram API keys: ${err.message}`);
    }
  });

  qs("#sh-tg-qr-cancel-btn")?.addEventListener("click", () => {
    stopTgQrPolling();
    const box = qs("#sh-tg-qr-box");
    const cancelBtn = qs("#sh-tg-qr-cancel-btn");
    if (box) box.hidden = true;
    if (cancelBtn) cancelBtn.hidden = true;
    showToast("Telegram QR sign-in cancelled.");
  });

  qs("#sh-tg-qr-start-btn")?.addEventListener("click", async () => {
    stopTgQrPolling();
    const box = qs("#sh-tg-qr-box");
    const img = qs("#sh-tg-qr-img");
    const stEl = qs("#sh-tg-qr-status");
    const cancelBtn = qs("#sh-tg-qr-cancel-btn");
    const twoFaForm = qs("#sh-tg-2fa-form");
    if (twoFaForm) twoFaForm.hidden = true;
    try {
      const res = await request("/api/v1/social-hub/telegram/personal/qr/start", { method: "POST" });
      tgLoginId = res.login_id;
      if (res.status === "authorized") {
        if (box) box.hidden = true;
        if (cancelBtn) cancelBtn.hidden = true;
        showToast(`Personal Telegram connected: ${res.account?.display_name || "Authorized"}`);
        await loadSocialHub();
        return;
      }
      if (img && res.qr_image_data_url) img.src = res.qr_image_data_url;
      if (box) box.hidden = false;
      if (cancelBtn) cancelBtn.hidden = false;
      if (stEl) stEl.textContent = "Scan with Telegram Mobile (Settings → Devices → Link Desktop Device)…";
      tgQrTimer = window.setInterval(async () => {
        if (!tgLoginId) return stopTgQrPolling();
        try {
          const poll = await request(`/api/v1/social-hub/telegram/personal/qr/${tgLoginId}/status`);
          if (poll.status === "authorized") {
            stopTgQrPolling();
            if (box) box.hidden = true;
            if (cancelBtn) cancelBtn.hidden = true;
            showToast(`Personal Telegram connected: ${poll.account?.display_name || "Authorized"}`);
            await loadSocialHub();
          } else if (poll.status === "password_required") {
            stopTgQrPolling();
            if (cancelBtn) cancelBtn.hidden = true;
            if (stEl) stEl.textContent = "QR scanned! Enter your Telegram 2FA Cloud Password below.";
            const twoFaHint = qs("#sh-tg-2fa-hint");
            if (twoFaHint && poll.password_hint) twoFaHint.textContent = `Password hint: ${poll.password_hint}`;
            if (twoFaForm) twoFaForm.hidden = false;
          } else if (poll.status === "expired" || poll.status === "failed") {
            stopTgQrPolling();
            if (cancelBtn) cancelBtn.hidden = true;
            if (stEl) stEl.textContent = poll.error || "QR login expired; click Show Telegram QR Code to generate a new one.";
          } else if (img && poll.qr_image_data_url && img.src !== poll.qr_image_data_url) {
            img.src = poll.qr_image_data_url;
            if (stEl) stEl.textContent = "QR code refreshed automatically — scan with Telegram Mobile.";
          }
        } catch (_err) {
          stopTgQrPolling();
          if (cancelBtn) cancelBtn.hidden = true;
        }
      }, 2000);
    } catch (err) {
      if (cancelBtn) cancelBtn.hidden = true;
      showToast(`Telegram QR login error: ${err.message}`);
    }
  });

  // ------------------------------------------------------------------
  // WhatsApp Personal — Official QR & Companion Controls
  // ------------------------------------------------------------------
  async function renderWhatsAppQr(payload) {
    const box = qs("#sh-wa-qr-box");
    const img = qs("#sh-wa-qr-img");
    const stEl = qs("#sh-wa-qr-status");
    const linkEl = qs("#sh-wa-qr-link");
    try {
      const res = await request("/api/v1/social-hub/whatsapp/qr", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (img && res.qr_image_data_url) img.src = res.qr_image_data_url;
      if (stEl) stEl.textContent = res.instructions || res.note || "";
      if (linkEl) {
        const href = safeExternalHref(res.target_url);
        if (href) {
          linkEl.href = href;
          linkEl.hidden = false;
          linkEl.textContent = res.mode === "web_companion" ? "Open web.whatsapp.com ↗" : "Open wa.me chat link ↗";
        } else {
          linkEl.hidden = true;
        }
      }
      if (box) box.hidden = false;
    } catch (err) {
      showToast(`WhatsApp QR error: ${err.message}`);
    }
  }

  qs("#sh-wa-chat-qr-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await renderWhatsAppQr({
      mode: "chat",
      phone_e164: qs("#sh-wa-qr-phone")?.value?.trim() || "",
      prefill_text: qs("#sh-wa-qr-text")?.value?.trim() || "",
    });
  });

  qs("#sh-wa-web-qr-btn")?.addEventListener("click", async () => {
    await renderWhatsAppQr({ mode: "web_companion" });
  });

  qs("#sh-wa-open-web-qr-btn")?.addEventListener("click", async () => {
    try {
      const res = await request("/api/v1/personal/desktop/action", {
        method: "POST",
        body: JSON.stringify({ action: "open_app", target: "chrome", url: "https://web.whatsapp.com" }),
      });
      if (res && (res.ok || res.launched || res.verified)) {
        showToast("Opened Official WhatsApp Web in Chrome — scan the Linked Devices QR code.");
      } else {
        window.open("https://web.whatsapp.com", "_blank", "noopener,noreferrer");
        showToast("Opened Official WhatsApp Web in a new browser tab.");
      }
    } catch (_err) {
      window.open("https://web.whatsapp.com", "_blank", "noopener,noreferrer");
      showToast("Opened Official WhatsApp Web in a new browser tab.");
    }
  });

  qs("#sh-wa-open-desktop-btn")?.addEventListener("click", async () => {
    try {
      const res = await request("/api/v1/personal/desktop/action", {
        method: "POST",
        body: JSON.stringify({ action: "open_app", target: "whatsapp" }),
      });
      if (res && (res.ok || res.launched || res.verified)) {
        showToast("Launched WhatsApp Desktop — open Settings → Linked Devices to scan QR.");
      } else {
        showToast(res?.error || "Could not launch WhatsApp Desktop.");
      }
    } catch (err) {
      showToast(`WhatsApp Desktop error: ${err.message}`);
    }
  });

  qs("#sh-wa-check-companion-btn")?.addEventListener("click", async () => {
    const badgeEl = qs("#sh-wa-companion-badge");
    const statusEl = qs("#sh-wa-companion-status");
    try {
      const res = await request("/api/v1/personal/desktop/windows");
      const wins = Array.isArray(res?.windows) ? res.windows : [];
      const found = wins.find((w) => {
        const hay = `${w.title || ""} ${w.process_name || ""} ${w.app || ""}`.toLowerCase();
        return hay.includes("whatsapp");
      });
      if (found) {
        if (badgeEl) badgeEl.textContent = "WHATSAPP ACTIVE ON DESKTOP";
        if (statusEl) statusEl.textContent = `Detected open window: ${found.title || found.process_name || "WhatsApp"}.`;
      } else {
        if (badgeEl) badgeEl.textContent = "NOT DETECTED ON DESKTOP";
        if (statusEl) statusEl.textContent = "WhatsApp Desktop window not currently detected. Click Open WhatsApp Desktop or Open Official WhatsApp Web QR.";
      }
    } catch (err) {
      if (badgeEl) badgeEl.textContent = "DESKTOP UNAVAILABLE";
      if (statusEl) statusEl.textContent = `Could not inspect desktop windows: ${err.message}`;
    }
  });

  qs("#sh-tg-2fa-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await request("/api/v1/social-hub/telegram/personal/2fa", {
        method: "POST",
        body: JSON.stringify({
          login_id: tgLoginId,
          password: qs("#sh-tg-2fa-password").value,
        }),
      });
      e.target.reset();
      e.target.hidden = true;
      const box = qs("#sh-tg-qr-box");
      if (box) box.hidden = true;
      showToast(`Personal Telegram connected: ${res.account?.display_name || "Authorized"}`);
      await loadSocialHub();
    } catch (err) {
      const pwInput = qs("#sh-tg-2fa-password");
      if (pwInput) {
        pwInput.value = "";
        pwInput.focus();
      }
      e.target.hidden = false;
      const box = qs("#sh-tg-qr-box");
      const stEl = qs("#sh-tg-qr-status");
      if (stEl && box && !box.hidden) {
        stEl.textContent = `2FA verification failed: ${err.message}`;
      }
      showToast(`2FA verification failed: ${err.message}`);
      await refreshConnectionConfigStatuses();
    }
  });

  qs("#sh-tg-phone-start-btn")?.addEventListener("click", async () => {
    try {
      const res = await request("/api/v1/social-hub/telegram/personal/phone/start", {
        method: "POST",
        body: JSON.stringify({ phone_number: qs("#sh-tg-phone-number").value }),
      });
      tgLoginId = res.login_id;
      showToast("Verification code sent to your Telegram app/SMS.");
    } catch (err) {
      showToast(`Could not start Telegram phone login: ${err.message}`);
    }
  });

  qs("#sh-tg-phone-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await request("/api/v1/social-hub/telegram/personal/phone/verify", {
        method: "POST",
        body: JSON.stringify({
          login_id: tgLoginId,
          code: qs("#sh-tg-phone-code").value,
        }),
      });
      if (res.status === "password_required") {
        const twoFaForm = qs("#sh-tg-2fa-form");
        const twoFaHint = qs("#sh-tg-2fa-hint");
        if (twoFaHint && res.password_hint) twoFaHint.textContent = `Password hint: ${res.password_hint}`;
        if (twoFaForm) twoFaForm.hidden = false;
        showToast("Code accepted — enter your Telegram 2FA Cloud Password.");
        return;
      }
      e.target.reset();
      showToast(`Personal Telegram connected: ${res.account?.display_name || "Authorized"}`);
      await loadSocialHub();
    } catch (err) {
      const codeInput = qs("#sh-tg-phone-code");
      if (codeInput) {
        codeInput.select?.();
        codeInput.focus();
      }
      showToast(`Phone login verification failed: ${err.message}`);
    }
  });

  qs("#sh-tg-personal-sync-btn")?.addEventListener("click", async () => {
    const personalAcc = shState.accounts.find((a) => a.connection_kind === "telegram_personal" && a.connection_status === "connected");
    if (!personalAcc) return showToast("Telegram Personal Account is not connected yet.");
    try {
      const res = await request(`/api/v1/social-hub/accounts/${personalAcc.id}/sync`, { method: "POST" });
      showToast(`Synced Telegram Personal Account: ${res.items_new} new item(s).`);
      await loadSocialHub();
    } catch (err) {
      showToast(`Telegram personal sync failed: ${err.message}`);
    }
  });

  qs("#sh-tg-personal-logout-btn")?.addEventListener("click", async () => {
    const personalAcc = shState.accounts.find((a) => a.connection_kind === "telegram_personal");
    if (!personalAcc) return;
    if (!window.confirm("Log out of your Telegram Personal Account and delete the local TDLib session?")) return;
    try {
      await request(`/api/v1/social-hub/accounts/${personalAcc.id}/logout?confirmed=true`, { method: "POST" });
      showToast("Logged out of Telegram Personal Account and wiped local TDLib session.");
      await loadSocialHub();
    } catch (err) {
      showToast(`Logout failed: ${err.message}`);
    }
  });

  qs("#social-account-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/social-hub/accounts", {
        method: "POST",
        body: JSON.stringify({
          platform: qs("#social-account-platform").value,
          display_name: qs("#social-account-name").value,
          account_identifier: qs("#social-account-identifier").value,
        }),
      });
      e.target.reset();
      showToast("Local account reference saved.");
      await loadSocialHub();
    } catch (err) {
      showToast(`Could not save reference: ${err.message}`);
    }
  });

  // ------------------------------------------------------------------
  // 3-6. Unified Inbox & AI Response Assistant
  // ------------------------------------------------------------------
  async function loadInbox() {
    const params = new URLSearchParams();
    if (shState.platformFilter) params.set("platform", shState.platformFilter);
    if (shState.accountFilter) params.set("account_id", shState.accountFilter);
    if (shState.inboxFilter) params.set("filter_tag", shState.inboxFilter);
    if (shState.inboxSearch.trim()) params.set("search", shState.inboxSearch.trim());

    const items = await request(`/api/v1/social-hub/inbox?${params.toString()}`);
    shState.inbox = items;
    qs("#sh-inbox-count").textContent = `${items.length} ITEMS`;
    const list = qs("#sh-inbox-list");
    list.replaceChildren();

    if (items.length === 0) {
      list.append(el("p", "muted small", "No inbox interactions match the current filter."));
      qs("#sh-inbox-detail").replaceChildren(
        el("p", "muted", "Synchronize a connected account or clear filters to inspect messages and comments."),
      );
      return;
    }

    for (const item of items) {
      const btn = el(
        "button",
        `sh-inbox-item${item.is_read ? "" : " unread"}${shState.selectedInboxId === item.id ? " selected" : ""}`,
      );
      btn.type = "button";
      const head = el("div", "sh-card-head");
      head.append(
        platformTag(item.platform),
        makeBadge(item.sentiment, item.sentiment === "positive" ? "ok" : item.sentiment === "negative" || item.sentiment === "harmful" ? "danger" : ""),
        makeBadge(item.priority, item.priority === "urgent" ? "danger" : ""),
      );
      btn.append(
        head,
        el("strong", "small", `${item.sender_name} · ${item.item_type.replaceAll("_", " ")}`),
        el("p", "note-card-body", String(item.body || "").replace(/\s+/g, " ").trim().slice(0, 140)),
        el("span", "muted small", `${item.intent} · ${item.is_answered ? "Answered" : "Needs review"}`),
      );
      btn.addEventListener("click", () => selectInboxItem(item.id));
      list.append(btn);
    }

    if (shState.selectedInboxId && items.some((i) => i.id === shState.selectedInboxId)) {
      await selectInboxItem(shState.selectedInboxId);
    } else {
      await selectInboxItem(items[0].id);
    }
  }

  async function selectInboxItem(itemId, cachedAssessment = null) {
    shState.selectedInboxId = itemId;
    document.querySelectorAll(".sh-inbox-item").forEach((elItem) => {
      elItem.classList.remove("selected");
    });
    const detail = qs("#sh-inbox-detail");
    const item = await request(`/api/v1/social-hub/inbox/${itemId}`);
    detail.className = "sh-inbox-detail-content";
    detail.replaceChildren();

    const head = el("div", "sh-card-head");
    head.append(
      platformTag(item.platform),
      el("strong", "", `${item.sender_name} (${item.sender_handle || item.sender_external_id})`),
      makeBadge(item.intent),
    );
    detail.append(head);
    detail.append(el("p", "muted small", `Account: ${item.account_name} · Received: ${item.received_at}`));

    if (item.escalated_to_owner) {
      const warn = el("div", "notice");
      warn.append(el("span", "", "!"), el("span", "", `High-risk topic (${item.risk_category.replaceAll("_", " ")}): Escalated to owner. Automatic sending is blocked.`));
      detail.append(warn);
    }

    if (item.related_post_excerpt) {
      detail.append(el("p", "muted small", `Subject / Context: "${item.related_post_excerpt}"`));
    }

    let showingHtml = Boolean(item.html_body);
    const viewerToolbar = el("div", "sh-action-row");
    const msgViewer = el("div", "sh-email-viewer");
    const renderBodyView = () => {
      msgViewer.replaceChildren();
      if (showingHtml && item.html_body) {
        if (!renderSanitizedEmailHtml(msgViewer, item.html_body)) {
          renderLinkifiedText(msgViewer, item.body);
        }
      } else {
        renderLinkifiedText(msgViewer, item.body);
      }
    };
    renderBodyView();

    if (item.html_body) {
      const toggleViewBtn = el("button", "sh-pill", "View Plain Text");
      toggleViewBtn.type = "button";
      toggleViewBtn.addEventListener("click", () => {
        showingHtml = !showingHtml;
        toggleViewBtn.textContent = showingHtml ? "View Plain Text" : "View Formatted Email";
        renderBodyView();
      });
      viewerToolbar.append(toggleViewBtn);
      detail.append(viewerToolbar);
    }
    detail.append(msgViewer);

    if (Array.isArray(item.links) && item.links.length > 0) {
      const linksBar = el("div", "sh-links-bar");
      linksBar.append(el("span", "muted small", "Active links:"));
      for (const lnk of item.links.slice(0, 10)) {
        const href = safeExternalHref(lnk.url);
        if (!href) continue;
        const a = el("a", "sh-msg-cta-link", `${lnk.label || href} ↗`);
        a.href = href;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.title = href;
        linksBar.append(a);
      }
      if (linksBar.querySelector("a")) detail.append(linksBar);
    }

    const aiAssessOut = el("div", "sh-ai-assess-box");
    if (cachedAssessment && cachedAssessment.assessment) {
      const a = cachedAssessment.assessment;
      aiAssessOut.replaceChildren(
        el("strong", "", `AI Assessment · Urgency: ${String(a.urgency_level || "normal").toUpperCase()}${a.ai_powered ? " (Gemini)" : ""}`),
        el("p", "", a.summary || ""),
        el("p", "muted", `Why: ${a.urgency_reason || ""}`),
        el("p", "muted", `Actions: ${(a.key_actions || []).join(" · ")}`),
      );
      aiAssessOut.hidden = false;
    } else {
      aiAssessOut.hidden = true;
    }
    detail.append(aiAssessOut);

    // Conversation management actions
    const convActions = el("div", "sh-action-row");
    const toggleAction = (label, patchObj) => {
      const b = el("button", "sh-pill", label);
      b.type = "button";
      b.addEventListener("click", async () => {
        await request(`/api/v1/social-hub/inbox/${item.id}`, {
          method: "PATCH",
          body: JSON.stringify(patchObj),
        });
        await loadInbox();
      });
      convActions.append(b);
    };
    toggleAction(item.is_read ? "Mark unread" : "Mark read", { is_read: !item.is_read });
    toggleAction(item.is_saved ? "Unsave" : "Save", { is_saved: !item.is_saved });
    toggleAction(item.is_flagged ? "Unflag" : "Flag follow-up", { is_flagged: !item.is_flagged });
    toggleAction(item.is_archived ? "Unarchive" : "Archive", { is_archived: !item.is_archived });

    const likeBtn = el("button", "sh-pill", item.is_liked ? "Liked" : "Like / React");
    likeBtn.type = "button";
    likeBtn.addEventListener("click", async () => {
      try {
        await request(`/api/v1/social-hub/inbox/${item.id}/react`, {
          method: "POST",
          body: JSON.stringify({ reaction: "like" }),
        });
        showToast("Reaction sent.");
        await selectInboxItem(item.id);
      } catch (e) {
        showToast(e.message);
      }
    });
    convActions.append(likeBtn);

    const remBtn = el("button", "sh-pill", "Remind me tomorrow");
    remBtn.type = "button";
    remBtn.addEventListener("click", async () => {
      const tomorrow = new Date(Date.now() + 24 * 3600 * 1000).toISOString();
      await request(`/api/v1/social-hub/inbox/${item.id}/followup-reminder`, {
        method: "POST",
        body: JSON.stringify({
          scheduled_at: tomorrow,
          timezone_name: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
        }),
      });
      showToast("Follow-up reminder scheduled.");
    });
    convActions.append(remBtn);

    if (item.original_url) {
      const safeOrig = safeExternalHref(item.original_url);
      if (safeOrig) {
        const link = el("a", "sh-pill", item.platform === "gmail" ? "Open in Gmail ↗" : "Open original ↗");
        link.href = safeOrig;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        convActions.append(link);
      }
    }
    detail.append(convActions);

    // Conversation history
    if (item.conversation_history?.length) {
      detail.append(el("p", "eyebrow", "CONVERSATION HISTORY"));
      const thread = el("div", "sh-thread-box");
      for (const msg of item.conversation_history) {
        const row = el("div", "small");
        row.append(el("strong", "", `${msg.sender_name}: `));
        appendRichInlineText(row, msg.body || "");
        thread.append(row);
      }
      detail.append(thread);
    }

    // AI Response Assistant
    const respBox = el("div", "sh-response-box");
    respBox.append(el("p", "eyebrow", "AI RESPONSE ASSISTANT (EXPLICIT APPROVAL REQUIRED)"));
    const styleSel = el("select");
    for (const st of ["professional", "friendly", "concise", "detailed", "technical", "appreciative", "diplomatic", "business"]) {
      styleSel.append(el("option", "", st));
    }
    const modeSel = el("select");
    modeSel.append(el("option", "", "public"), el("option", "", "private"));

    const latest = (item.response_drafts || [])[0] || null;
    if (latest) {
      styleSel.value = latest.style;
      modeSel.value = latest.reply_mode;
    }

    const genBtn = el("button", "button button-primary sh-btn-sm", latest ? "Generate new draft" : "Generate response");
    genBtn.type = "button";
    const aiAssessBtn = el("button", "button button-secondary sh-btn-sm", "AI Assess & Draft");
    aiAssessBtn.type = "button";
    const controls = el("div", "sh-inline-row");
    controls.append(styleSel, modeSel, genBtn, aiAssessBtn);
    respBox.append(controls);

    const textarea = el("textarea");
    textarea.value = latest ? latest.edited_content : "";
    textarea.placeholder = "Click 'Generate response' or 'AI Assess & Draft', or write your reply here…";
    respBox.append(textarea);

    aiAssessBtn.addEventListener("click", async () => {
      aiAssessBtn.disabled = true;
      try {
        const res = await request(`/api/v1/social-hub/inbox/${item.id}/ai-assess?style=${encodeURIComponent(styleSel.value)}`, {
          method: "POST",
        });
        showToast("AI assessment and draft ready for review.");
        await selectInboxItem(item.id, res);
      } catch (e) {
        showToast(`AI assessment failed: ${e.message}`);
      } finally {
        aiAssessBtn.disabled = false;
      }
    });

    genBtn.addEventListener("click", async () => {
      const created = await request(`/api/v1/social-hub/inbox/${item.id}/responses`, {
        method: "POST",
        body: JSON.stringify({ style: styleSel.value, reply_mode: modeSel.value }),
      });
      showToast("AI response draft generated.");
      await selectInboxItem(item.id);
    });

    if (latest) {
      respBox.append(el("span", "muted small", `Status: ${latest.status} · ${latest.context_summary}`));
      const actRow = el("div", "sh-action-row");
      const addTransform = (lbl, action) => {
        const b = el("button", "sh-pill", lbl);
        b.type = "button";
        b.addEventListener("click", async () => {
          await request(`/api/v1/social-hub/responses/${latest.id}/transform`, {
            method: "POST",
            body: JSON.stringify({ action, style: styleSel.value }),
          });
          await selectInboxItem(item.id);
        });
        actRow.append(b);
      };
      addTransform("Regenerate", "regenerate");
      addTransform("Make shorter", "shorter");
      addTransform("More detailed", "detailed");
      addTransform("Apply tone", "change_tone");

      const saveBtn = el("button", "sh-pill", "Save draft edit");
      saveBtn.type = "button";
      saveBtn.addEventListener("click", async () => {
        await request(`/api/v1/social-hub/responses/${latest.id}`, {
          method: "PATCH",
          body: JSON.stringify({ edited_content: textarea.value, style: styleSel.value, reply_mode: modeSel.value }),
        });
        showToast("Response draft saved.");
        await selectInboxItem(item.id);
      });
      actRow.append(saveBtn);

      const copyBtn = el("button", "sh-pill", "Copy");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", async () => {
        await navigator.clipboard?.writeText(textarea.value);
        showToast("Response copied.");
      });
      actRow.append(copyBtn);

      const sendBtn = el("button", "button button-primary sh-btn-sm", "Approve & Send");
      sendBtn.type = "button";
      sendBtn.addEventListener("click", async () => {
        if (!window.confirm(`Approve and send this ${modeSel.value} reply to ${item.sender_name} on ${item.platform}?`)) return;
        try {
          await request(`/api/v1/social-hub/responses/${latest.id}`, {
            method: "PATCH",
            body: JSON.stringify({ edited_content: textarea.value, style: styleSel.value, reply_mode: modeSel.value }),
          });
          await request(`/api/v1/social-hub/responses/${latest.id}/send`, {
            method: "POST",
            body: JSON.stringify({ approve_now: true }),
          });
          showToast("Response approved and sent.");
          await loadInbox();
        } catch (e) {
          showToast(`Send failed: ${e.message}`);
        }
      });
      actRow.append(sendBtn);

      const rejBtn = el("button", "note-action", "Reject");
      rejBtn.type = "button";
      rejBtn.addEventListener("click", async () => {
        await request(`/api/v1/social-hub/responses/${latest.id}/decision`, {
          method: "POST",
          body: JSON.stringify({ decision: "reject" }),
        });
        showToast("Response rejected.");
        await selectInboxItem(item.id);
      });
      actRow.append(rejBtn);
      respBox.append(actRow);
    }

    detail.append(respBox);
  }

  qs("#sh-inbox-filter-pills")?.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-inbox-filter]");
    if (!btn) return;
    shState.inboxFilter = btn.dataset.inboxFilter;
    document.querySelectorAll("[data-inbox-filter]").forEach((b) => b.classList.toggle("active", b === btn));
    loadInbox();
  });

  let inboxTimer;
  qs("#sh-inbox-search")?.addEventListener("input", (e) => {
    shState.inboxSearch = e.target.value;
    window.clearTimeout(inboxTimer);
    inboxTimer = window.setTimeout(loadInbox, 250);
  });

  // ------------------------------------------------------------------
  // 7. Content Studio
  // ------------------------------------------------------------------
  async function loadStudio() {
    const drafts = await request("/api/v1/social-hub/drafts");
    shState.drafts = drafts;
    const sel = qs("#sh-pub-draft-select");
    if (sel) {
      sel.replaceChildren(el("option", "", "Write custom post below…"));
      sel.firstChild.value = "";
      for (const d of drafts) {
        const opt = el("option", "", `${d.title} (${d.platform})`);
        opt.value = d.id;
        sel.append(opt);
      }
    }
    const list = qs("#social-draft-list");
    list.replaceChildren();
    if (drafts.length === 0) {
      list.append(el("p", "muted small", "No drafts saved yet."));
      return;
    }
    for (const draft of drafts) {
      const card = el("article", "note-card social-draft-card");
      const head = el("div", "social-draft-heading");
      head.append(el("h3", "", `${draft.title} (v${draft.version || 1})`), makeBadge(draft.status.replaceAll("_", " ")));
      card.append(head, el("p", "muted small", `${draft.platform} · ${draft.content_type || "text"} · ${(draft.hashtags || []).join(" ")}`), el("p", "note-card-body", draft.content));
      const actions = el("div", "note-actions");
      const addBtn = (lbl, cb) => {
        const b = el("button", "note-action", lbl);
        b.type = "button";
        b.addEventListener("click", cb);
        actions.append(b);
      };
      addBtn("Edit", () => {
        shState.editingDraftId = draft.id;
        qs("#social-draft-form-heading").textContent = "Edit draft";
        qs("#social-draft-platform").value = draft.platform;
        qs("#social-draft-type").value = draft.content_type || "text";
        qs("#social-draft-title").value = draft.title;
        qs("#social-draft-content").value = draft.content;
        qs("#social-draft-hashtags").value = (draft.hashtags || []).join(", ");
        qs("#social-draft-mentions").value = (draft.mentions || []).join(", ");
        qs("#social-draft-link").value = draft.link_url || "";
        qs("#save-social-draft").textContent = "Update draft";
        qs("#cancel-social-draft-edit").hidden = false;
      });
      addBtn("Validate & Preview", async () => {
        const prev = await request(`/api/v1/social-hub/drafts/${draft.id}/preview`, {
          method: "POST",
          body: JSON.stringify({ target_platforms: ["linkedin", "facebook", "x", "instagram"] }),
        });
        renderStudioPreviews(prev.previews);
      });
      if (draft.status === "draft" || draft.status === "rejected") {
        addBtn("Request review", async () => {
          await request(`/api/v1/social-hub/drafts/${draft.id}/request-review`, { method: "POST" });
          showToast("Review requested.");
          await loadStudio();
        });
      }
      if (draft.status === "pending_review") {
        addBtn("Approve draft", async () => {
          await request(`/api/v1/social-hub/drafts/${draft.id}/decision`, {
            method: "POST",
            body: JSON.stringify({ approval_id: draft.approval_id, decision: "approve" }),
          });
          showToast("Draft approved locally.");
          await loadStudio();
        });
      }
      addBtn("Delete", async () => {
        if (!window.confirm("Delete this draft?")) return;
        await request(`/api/v1/social-hub/drafts/${draft.id}?confirmed=true`, { method: "DELETE" });
        await loadStudio();
      });
      card.append(actions);
      list.append(card);
    }
  }

  function renderStudioPreviews(previews) {
    const box = qs("#sh-studio-previews");
    box.replaceChildren();
    for (const [plat, p] of Object.entries(previews || {})) {
      const card = el("div", "sh-card");
      const head = el("div", "sh-card-head");
      head.append(
        platformTag(plat),
        makeBadge(p.validation.valid ? "Valid" : "Needs adjustment", p.validation.valid ? "ok" : "danger"),
      );
      card.append(head, el("strong", "small", p.title), el("p", "note-card-body", p.content));
      if (p.validation.errors?.length) {
        card.append(el("p", "form-error", p.validation.errors.join(" · ")));
      }
      if (p.validation.warnings?.length) {
        card.append(el("p", "muted small", p.validation.warnings.join(" · ")));
      }
      box.append(card);
    }
  }

  document.querySelectorAll("[data-studio-assist]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const mode = btn.dataset.studioAssist;
      const res = await request("/api/v1/social-hub/studio/assist", {
        method: "POST",
        body: JSON.stringify({
          mode,
          topic: qs("#sh-studio-topic").value,
          draft_title: qs("#social-draft-title").value,
          draft_content: qs("#social-draft-content").value,
          platform: qs("#social-draft-platform").value || "linkedin",
          source_note_id: qs("#sh-studio-note-select").value || null,
        }),
      });
      if (res.title && !qs("#social-draft-title").value) qs("#social-draft-title").value = res.title;
      qs("#social-draft-content").value = res.result || "";
      if (res.hashtags?.length) qs("#social-draft-hashtags").value = res.hashtags.join(", ");
      showToast(`Generated ${mode} content.`);
    });
  });

  qs("#social-draft-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const mediaUrl = qs("#social-draft-media-url").value.trim();
    const payload = {
      platform: qs("#social-draft-platform").value,
      content_type: qs("#social-draft-type").value,
      title: qs("#social-draft-title").value,
      content: qs("#social-draft-content").value,
      hashtags: qs("#social-draft-hashtags").value.split(",").map((s) => s.trim()).filter(Boolean),
      mentions: qs("#social-draft-mentions").value.split(",").map((s) => s.trim()).filter(Boolean),
      link_url: qs("#social-draft-link").value.trim(),
      media: mediaUrl ? [{ media_type: qs("#social-draft-type").value === "video" ? "video" : "image", url: mediaUrl }] : [],
      source_note_id: qs("#sh-studio-note-select").value || null,
    };
    try {
      const saved = await request(
        shState.editingDraftId ? `/api/v1/social-hub/drafts/${shState.editingDraftId}` : "/api/v1/social-hub/drafts",
        { method: shState.editingDraftId ? "PATCH" : "POST", body: JSON.stringify(payload) },
      );
      shState.editingDraftId = null;
      e.target.reset();
      qs("#social-draft-form-heading").textContent = "Create a post draft";
      qs("#save-social-draft").textContent = "Save draft";
      qs("#cancel-social-draft-edit").hidden = true;
      showToast(saved.duplicate_warning || "Draft saved locally (versioned).");
      await loadStudio();
    } catch (err) {
      showToast(`Could not save draft: ${err.message}`);
    }
  });

  qs("#cancel-social-draft-edit")?.addEventListener("click", () => {
    shState.editingDraftId = null;
    qs("#social-draft-form").reset();
    qs("#social-draft-form-heading").textContent = "Create a post draft";
    qs("#save-social-draft").textContent = "Save draft";
    qs("#cancel-social-draft-edit").hidden = true;
  });

  qs("#sh-adapt-preview-btn")?.addEventListener("click", async () => {
    const title = qs("#social-draft-title").value.trim() || "Untitled post";
    const content = qs("#social-draft-content").value;
    const platform = qs("#social-draft-platform").value || "linkedin";
    const mediaUrl = qs("#social-draft-media-url").value.trim();
    const hashtags = qs("#social-draft-hashtags").value.split(",").map((s) => s.trim()).filter(Boolean);
    const linkUrl = qs("#social-draft-link").value.trim();
    let draftId = shState.editingDraftId;
    if (!draftId) {
      const created = await request("/api/v1/social-hub/drafts", {
        method: "POST",
        body: JSON.stringify({
          platform,
          content_type: qs("#social-draft-type").value,
          title,
          content,
          hashtags,
          link_url: linkUrl,
          media: mediaUrl ? [{ media_type: qs("#social-draft-type").value === "video" ? "video" : "image", url: mediaUrl }] : [],
        }),
      });
      draftId = created.id;
      shState.editingDraftId = draftId;
      qs("#save-social-draft").textContent = "Update draft";
      qs("#cancel-social-draft-edit").hidden = false;
      await loadStudio();
    }
    const prev = await request(`/api/v1/social-hub/drafts/${draftId}/preview`, {
      method: "POST",
      body: JSON.stringify({ target_platforms: ["linkedin", "facebook", "instagram", "x", "youtube"] }),
    });
    renderStudioPreviews(prev.previews);
    showToast("Generated multi-platform adaptations & validation.");
  });

  // ------------------------------------------------------------------
  // 8. Publishing Calendar
  // ------------------------------------------------------------------
  async function loadSocialCalendar() {
    const cal = await request(`/api/v1/social-hub/calendar?view=${shState.calendarView}`);
    const list = qs("#sh-calendar-list");
    list.replaceChildren();
    const all = [...(cal.scheduled || []), ...(cal.published || []), ...(cal.failed || [])];
    if (all.length === 0) {
      list.append(el("p", "muted small", "No staged, scheduled, or published posts yet."));
      return;
    }
    for (const pub of all) {
      const card = el("div", "sh-card");
      const head = el("div", "sh-card-head");
      head.append(
        platformTag(pub.platform),
        el("strong", "small", pub.adapted_title || pub.account_name),
        makeBadge(pub.status, pub.status === "published" ? "ok" : pub.status === "failed" ? "danger" : "warn"),
      );
      card.append(
        head,
        el("p", "note-card-body", pub.adapted_content),
        el("p", "muted small", `Account: ${pub.account_name} · Time: ${pub.scheduled_at || pub.published_at || "Immediate upon approval"}`),
      );
      if (Array.isArray(pub.media) && pub.media.length) {
        const mRow = el("div", "sh-media-chips");
        pub.media.forEach((m) => {
          mRow.append(el("span", `sh-media-chip sh-kind-${m.kind || "document"}`, `${mediaKindIcon(m.kind)} ${m.original_name || m.filename || "file"}`));
        });
        card.append(mRow);
      }
      if (pub.manual_workflow_note) card.append(el("p", "muted small", pub.manual_workflow_note));
      if (pub.last_error) card.append(el("p", "form-error", pub.last_error));

      const actions = el("div", "sh-action-row");
      if (pub.last_error && /not connected|pending_configuration|unauthenticated/i.test(pub.last_error)) {
        const fixBtn = el("button", "button button-primary sh-btn-sm", "🔗 Connect Account");
        fixBtn.type = "button";
        fixBtn.addEventListener("click", () => switchShTab("accounts"));
        actions.append(fixBtn);
      }
      if (pub.status === "awaiting_approval") {
        const isFuture = pub.scheduled_at && new Date(pub.scheduled_at).getTime() > Date.now();
        const autoPubBtn = el(
          "button",
          "button button-primary sh-btn-sm",
          isFuture ? "Approve & Auto-Publish" : "Approve & Publish Now",
        );
        autoPubBtn.type = "button";
        autoPubBtn.addEventListener("click", async () => {
          const msg = isFuture
            ? `Approve automatic publishing to ${pub.platform} (${pub.account_name}) at ${pub.scheduled_at}?`
            : `Approve and publish RIGHT NOW to ${pub.platform} (${pub.account_name})?`;
          if (!window.confirm(msg)) return;
          autoPubBtn.disabled = true;
          try {
            const res = await request(`/api/v1/social-hub/publications/${pub.id}/approve-and-publish`, { method: "POST" });
            showToast(res.auto_publish_scheduled ? "Approved — scheduled for automatic publishing." : "Approved and published!");
          } catch (e) {
            showToast(`Publish failed: ${e.message}`);
          }
          await loadSocialCalendar();
        });
        actions.append(autoPubBtn);

        const appBtn = el("button", "button button-secondary sh-btn-sm", "Approve Only");
        appBtn.type = "button";
        appBtn.addEventListener("click", async () => {
          if (!window.confirm(`Approve staging to ${pub.platform} (${pub.account_name})?`)) return;
          await request(`/api/v1/social-hub/publications/${pub.id}/decision`, {
            method: "POST",
            body: JSON.stringify({ decision: "approve" }),
          });
          showToast("Publication approved.");
          await loadSocialCalendar();
        });
        actions.append(appBtn);
      }
      if (pub.external_url) {
        const extHref = safeExternalHref(pub.external_url);
        if (extHref) {
          const extA = el("a", "sh-pill", "View live post ↗");
          extA.href = extHref;
          extA.target = "_blank";
          extA.rel = "noopener noreferrer";
          actions.append(extA);
        }
      }
      if (pub.status === "scheduled" || pub.status === "failed") {
        const pubNow = el("button", "button button-secondary sh-btn-sm", "Publish now");
        pubNow.type = "button";
        pubNow.addEventListener("click", async () => {
          try {
            await request(`/api/v1/social-hub/publications/${pub.id}/publish`, { method: "POST" });
            showToast("Published successfully.");
          } catch (e) {
            showToast(`Publish failed: ${e.message}`);
          }
          await loadSocialCalendar();
        });
        actions.append(pubNow);
      }
      if (pub.status !== "published" && pub.status !== "cancelled") {
        const canBtn = el("button", "note-action", "Cancel");
        canBtn.type = "button";
        canBtn.addEventListener("click", async () => {
          await request(`/api/v1/social-hub/publications/${pub.id}/cancel`, { method: "POST" });
          await loadSocialCalendar();
        });
        actions.append(canBtn);
      }
      card.append(actions);
      list.append(card);
    }
  }

  document.querySelectorAll("[data-cal-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      shState.calendarView = btn.dataset.calView;
      document.querySelectorAll("[data-cal-view]").forEach((b) => b.classList.toggle("active", b === btn));
      loadSocialCalendar();
    });
  });

  function renderAutopostPlatformPreviews() {
    const tabsEl = qs("#sh-ap-preview-tabs");
    const bodyEl = qs("#sh-ap-preview-body");
    if (!tabsEl || !bodyEl) return;
    tabsEl.replaceChildren();
    bodyEl.replaceChildren();
    const rawText = stripMarkdownForPost(qs("#sh-autopost-topic")?.value || "");
    const checkedCbs = [...document.querySelectorAll('input[name="autopost_account"]:checked')];
    const platforms = [...new Set(checkedCbs.map((cb) => cb.dataset.platform).filter(Boolean))];
    if (!rawText) {
      bodyEl.append(el("p", "muted small", "Write or load a topic in Gemini Composer first."));
      return;
    }
    if (platforms.length === 0) {
      bodyEl.append(el("p", "muted small", "Select at least one target connected social account to preview."));
      return;
    }
    if (!shState.apPreviewPlatform || !platforms.includes(shState.apPreviewPlatform)) {
      shState.apPreviewPlatform = platforms[0];
    }
    for (const plat of platforms) {
      const btn = el("button", `sh-pill${plat === shState.apPreviewPlatform ? " active" : ""}`, plat.toUpperCase());
      btn.type = "button";
      btn.addEventListener("click", () => {
        shState.apPreviewPlatform = plat;
        renderAutopostPlatformPreviews();
      });
      tabsEl.append(btn);
    }
    const activePlat = shState.apPreviewPlatform;
    const spec = shState.platforms.find((p) => p.platform === activePlat);
    const rules = spec?.rules || {};
    const maxLen = Number(rules.max_content_length || 2000);
    const maxTags = Number(rules.max_hashtags ?? 5);
    const adaptedText = rawText.length > maxLen ? `${rawText.slice(0, Math.max(20, maxLen - 1)).trim()}…` : rawText;
    const card = el("div", "sh-ap-preview-card");
    const head = el("div", "sh-card-head");
    head.append(
      el("strong", "", `${(spec?.display_name || activePlat).toUpperCase()} Preview`),
      el("span", `sh-badge ${rawText.length > maxLen ? "warn" : "ok"}`, `${adaptedText.length} / ${maxLen} chars · max ${maxTags} hashtags`),
    );
    card.append(head, el("div", "sh-ap-preview-body", adaptedText));
    if (rules.requires_media) {
      card.append(el("div", "muted small", "⚠ This platform requires an image or video attachment before live publishing."));
    }
    if (rules.requires_video) {
      card.append(el("div", "muted small", "⚠ This platform requires a video attachment before live publishing."));
    }
    if (rules.supports_direct_publish === false) {
      card.append(el("div", "muted small", "ℹ Direct API publishing is unavailable — MARDA will prepare copy for manual posting."));
    }
    bodyEl.append(card);
  }

  document.querySelectorAll("[data-ap-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchAutopostTab(btn.dataset.apTab));
  });

  qs("#sh-ap-preview-btn")?.addEventListener("click", () => switchAutopostTab("preview"));

  qs("#sh-ap-load-last-btn")?.addEventListener("click", () => {
    if (!shState.lastAiSummary) {
      showToast("Run a query in ✨ Social AI first to load the last answer.");
      return;
    }
    const ta = qs("#sh-autopost-topic");
    if (ta) ta.value = shState.lastAiSummary.slice(0, 6000);
    ta?.focus();
    showToast("Loaded last Social AI answer.");
  });

  qs("#sh-ap-clear-btn")?.addEventListener("click", () => {
    const ta = qs("#sh-autopost-topic");
    if (ta) ta.value = "";
    const out = qs("#sh-autopost-result");
    if (out) out.hidden = true;
    ta?.focus();
  });

  document.querySelectorAll("[data-ap-assist]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const mode = btn.dataset.apAssist;
      const ta = qs("#sh-autopost-topic");
      const current = ta?.value?.trim() || "";
      if (!current) {
        showToast("Enter a topic or idea first.");
        ta?.focus();
        return;
      }
      const checkedCb = document.querySelector('input[name="autopost_account"]:checked');
      const platform = checkedCb?.dataset?.platform || "linkedin";
      const origLabel = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Thinking…";
      try {
        const res = await request("/api/v1/social-hub/studio/assist", {
          method: "POST",
          body: JSON.stringify({
            mode,
            topic: current.slice(0, 480),
            draft_title: buildShortTitleFromText(current),
            draft_content: current,
            platform,
            source_note_id: qs("#sh-autopost-note")?.value || null,
          }),
        });
        const nextText = stripMarkdownForPost(res.result || "");
        if (nextText && ta) {
          ta.value = nextText.slice(0, 6000);
          showToast(res.ai_powered ? `✨ Gemini (${mode}) applied.` : `Template (${mode}) applied.`);
        }
      } catch (err) {
        showToast(`Gemini assist error: ${err.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = origLabel;
      }
    });
  });

  document.querySelectorAll("[data-ap-sched]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = qs("#sh-autopost-scheduled-at");
      if (!inp) return;
      const kind = btn.dataset.apSched;
      if (kind === "now") {
        inp.value = "";
        showToast("Set to publish immediately after approval.");
        return;
      }
      const dt = new Date();
      if (kind === "1h") dt.setHours(dt.getHours() + 1, 0, 0, 0);
      if (kind === "tonight") {
        dt.setHours(19, 0, 0, 0);
        if (dt.getTime() <= Date.now()) dt.setDate(dt.getDate() + 1);
      }
      if (kind === "tomorrow9") {
        dt.setDate(dt.getDate() + 1);
        dt.setHours(9, 0, 0, 0);
      }
      const pad = (n) => String(n).padStart(2, "0");
      inp.value = `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
      showToast(`Scheduled for ${btn.textContent}.`);
    });
  });

  qs("#sh-ai-autopost-top-btn")?.addEventListener("click", () => {
    switchShTab("calendar");
    switchAutopostTab("compose");
    qs("#sh-autopost-topic")?.focus();
  });

  qs("#sh-ai-autopost-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const accountIds = [...document.querySelectorAll('input[name="autopost_account"]:checked')].map((c) => c.value);
    if (accountIds.length === 0) {
      showToast("Select at least one target connected account.");
      return;
    }
    const topic = qs("#sh-autopost-topic")?.value?.trim() || "";
    const tone = qs("#sh-autopost-tone")?.value || "professional";
    const noteId = qs("#sh-autopost-note")?.value || null;
    const schedVal = qs("#sh-autopost-scheduled-at")?.value || "";
    const adapt = qs("#sh-autopost-adapt")?.checked ?? true;
    const btn = qs("#sh-autopost-submit-btn");
    const out = qs("#sh-autopost-result");
    if (btn) btn.disabled = true;
    try {
      const res = await request("/api/v1/social-hub/studio/ai-auto-post", {
        method: "POST",
        body: JSON.stringify({
          topic,
          tone,
          account_ids: accountIds,
          source_note_id: noteId,
          media: shState.attachedMedia,
          link_url: (qs("#sh-media-link-url")?.value || "").trim(),
          scheduled_at: schedVal ? new Date(schedVal).toISOString() : null,
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
          adapt_per_platform: adapt,
        }),
      });
      if (out) {
        out.replaceChildren(
          el(
            "strong",
            "",
            `${res.ai_powered ? "✨ Generated by Gemini" : "Generated locally"} · Staged ${res.publications?.length || 0} post(s) below for approval`,
          ),
          el("p", "small", `${res.generated?.title || ""} ${(res.generated?.hashtags || []).join(" ")}`),
        );
        out.hidden = false;
      }
      e.target.reset();
      showToast(`Staged ${res.publications?.length || 0} post(s) — click Approve & Publish below.`);
      await loadSocialCalendar();
    } catch (err) {
      showToast(`AI Auto-Post error: ${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  qs("#sh-publish-stage-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const accountIds = [...document.querySelectorAll('input[name="pub_account"]:checked')].map((c) => c.value);
    const schedVal = qs("#sh-pub-scheduled-at").value;
    try {
      await request("/api/v1/social-hub/publications", {
        method: "POST",
        body: JSON.stringify({
          account_ids: accountIds,
          draft_id: qs("#sh-pub-draft-select").value || null,
          title: qs("#sh-pub-title").value,
          content: qs("#sh-pub-content").value,
          media: shState.attachedMedia,
          link_url: (qs("#sh-media-link-url")?.value || "").trim(),
          scheduled_at: schedVal ? new Date(schedVal).toISOString() : null,
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC",
          adapt_per_platform: qs("#sh-pub-adapt").checked,
        }),
      });
      e.target.reset();
      showToast("Staged for explicit owner approval.");
      await loadSocialCalendar();
    } catch (err) {
      showToast(`Could not stage publication: ${err.message}`);
    }
  });

  qs("#sh-media-file-input")?.addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const fd = new FormData();
      fd.append("file", file);
      const resp = await fetch("/api/v1/social-hub/media/upload", {
        method: "POST",
        body: fd,
        credentials: "same-origin",
      });
      if (!resp.ok) {
        const j = await resp.json().catch(() => ({}));
        throw new Error(j.detail || `HTTP ${resp.status}`);
      }
      const uploaded = await resp.json();
      addAttachedMedia(uploaded);
      showToast(`Attached ${mediaKindIcon(uploaded.kind)} ${uploaded.original_name}`);
    } catch (err) {
      showToast(`Upload failed: ${err.message}`);
    } finally {
      e.target.value = "";
    }
  });

  qs("#sh-media-library-add-btn")?.addEventListener("click", () => {
    const id = qs("#sh-media-library-select")?.value;
    const item = shState.libraryItems.find((x) => x.id === id);
    if (item) {
      addAttachedMedia(item);
      showToast(`Attached ${mediaKindIcon(item.kind)} ${item.original_name}`);
    }
  });

  qs("#sh-media-website-select")?.addEventListener("change", (e) => {
    const comp = shState.companiesList.find((c) => c.id === e.target.value);
    if (comp?.website_url && qs("#sh-media-link-url")) {
      qs("#sh-media-link-url").value = comp.website_url;
    }
  });

  qs("#sh-fwd-company-select")?.addEventListener("change", (e) => {
    const comp = shState.companiesList.find((c) => c.id === e.target.value);
    if (comp?.website_url && qs("#sh-fwd-website-url")) {
      qs("#sh-fwd-website-url").value = comp.website_url;
    }
  });

  let lastForwardResult = null;
  qs("#sh-forward-website-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const out = qs("#sh-fwd-result");
    try {
      const title = (qs("#sh-fwd-title")?.value || qs("#sh-pub-title")?.value || "").trim();
      const content = (qs("#sh-pub-content")?.value || qs("#sh-autopost-topic")?.value || "").trim();
      const res = await request("/api/v1/social-hub/forward-to-website", {
        method: "POST",
        body: JSON.stringify({
          company_id: qs("#sh-fwd-company-select")?.value || "",
          website_url: (qs("#sh-fwd-website-url")?.value || "").trim(),
          title,
          content,
          media: shState.attachedMedia,
          webhook_url: (qs("#sh-fwd-webhook")?.value || "").trim(),
        }),
      });
      lastForwardResult = res;
      if (out) {
        out.replaceChildren(
          el(
            "strong",
            "",
            res.webhook_delivered
              ? `✅ Forwarded live to ${res.brand_name || res.website_url} (HTTP ${res.webhook_status})`
              : `🌐 Embed & UTM Link Ready for ${res.brand_name || res.website_url}`,
          ),
          el("p", "small", `Tracked URL: ${res.tracked_url}`),
        );
        if (res.webhook_error) out.append(el("p", "form-error", res.webhook_error));
        const pre = document.createElement("textarea");
        pre.rows = 5;
        pre.readOnly = true;
        pre.value = res.embed_html || "";
        out.append(pre);
        out.hidden = false;
      }
      if (qs("#sh-fwd-copy-html-btn")) qs("#sh-fwd-copy-html-btn").hidden = false;
      if (qs("#sh-fwd-copy-url-btn")) qs("#sh-fwd-copy-url-btn").hidden = false;
      showToast("Website embed & UTM link ready!");
    } catch (err) {
      showToast(`Website forward failed: ${err.message}`);
    }
  });

  qs("#sh-fwd-copy-html-btn")?.addEventListener("click", () => {
    if (lastForwardResult?.embed_html) {
      navigator.clipboard?.writeText(lastForwardResult.embed_html).catch(() => {});
      showToast("Copied website HTML embed!");
    }
  });
  qs("#sh-fwd-copy-url-btn")?.addEventListener("click", () => {
    if (lastForwardResult?.tracked_url) {
      navigator.clipboard?.writeText(lastForwardResult.tracked_url).catch(() => {});
      showToast("Copied UTM-tracked URL!");
    }
  });

  // ------------------------------------------------------------------
  // 9. Analytics
  // ------------------------------------------------------------------
  async function loadAnalytics() {
    const params = new URLSearchParams();
    if (shState.platformFilter) params.set("platform", shState.platformFilter);
    if (shState.accountFilter) params.set("account_id", shState.accountFilter);
    const [overview, ai] = await Promise.all([
      request(`/api/v1/social-hub/analytics/overview?${params.toString()}`),
      request(`/api/v1/social-hub/analytics/ai-analysis${shState.platformFilter ? "?platform=" + shState.platformFilter : ""}`),
    ]);

    const kpis = qs("#sh-analytics-kpis");
    kpis.replaceChildren();
    const items = [
      ["Impressions", overview.totals.impressions],
      ["Likes", overview.totals.likes],
      ["Comments", overview.totals.comments],
      ["Shares", overview.totals.shares],
    ];
    for (const [label, val] of items) {
      const c = el("article", "status-card");
      c.append(el("div", "card-label", label), el("div", "card-value", val === null || val === undefined ? "Unavailable" : String(val)));
      kpis.append(c);
    }

    const chart = qs("#sh-analytics-chart");
    chart.replaceChildren();
    const trends = overview.trends || [];
    if (trends.length === 0) {
      chart.append(el("p", "muted small", "No historical analytics snapshots recorded yet."));
    } else {
      const maxVal = Math.max(1, ...trends.map((t) => t.impressions || t.likes || t.views || 1));
      for (const t of trends.slice(-10)) {
        const col = el("div", "sh-bar-col");
        const val = t.impressions || t.likes || t.views || 0;
        const fill = el("div", "sh-bar-fill");
        fill.style.height = `${Math.max(8, Math.round((val / maxVal) * 80))}px`;
        col.append(fill, el("span", "", t.snapshot_date.slice(5)));
        chart.append(col);
      }
    }

    const postsEl = qs("#sh-analytics-posts");
    postsEl.replaceChildren();
    for (const p of overview.posts || []) {
      const card = el("div", "sh-card");
      card.append(
        platformTag(p.platform),
        el("strong", "small", p.title || "Post"),
        el("p", "muted small", `Impressions: ${p.impressions ?? "—"} · Likes: ${p.likes ?? "—"} · Comments: ${p.comments_count ?? "—"} · Engagement: ${p.engagement_rate ?? "—"}%`),
      );
      postsEl.append(card);
    }

    const aiEl = qs("#sh-analytics-ai");
    aiEl.replaceChildren();
    aiEl.append(
      el("div", "sh-card", `Measured Posts: ${ai.measured_results.total_posts_measured} · Avg Engagement: ${ai.measured_results.average_engagement_rate ?? "Unavailable"}`),
    );
    for (const interp of ai.ai_interpretations || []) {
      aiEl.append(el("div", "sh-card", interp));
    }
    aiEl.append(el("p", "muted small", ai.disclaimer));
  }
  qs("#sh-refresh-analytics-btn")?.addEventListener("click", loadAnalytics);

  // ------------------------------------------------------------------
  // 10. Audience Insights
  // ------------------------------------------------------------------
  async function loadInsights() {
    const items = await request("/api/v1/social-hub/audience-insights");
    const list = qs("#sh-insights-list");
    list.replaceChildren();
    if (items.length === 0) {
      list.append(el("p", "muted small", "No audience insights generated yet. Sync comments/messages and click Analyze interactions."));
      return;
    }
    for (const ins of items) {
      const card = el("div", "sh-card");
      const head = el("div", "sh-card-head");
      head.append(el("strong", "", ins.title), makeBadge(`${ins.evidence_count} interaction(s)`, "ok"));
      card.append(head, el("p", "note-card-body", ins.summary), el("p", "small", `Recommended: ${ins.recommended_action}`));
      list.append(card);
    }
  }
  qs("#sh-generate-insights-btn")?.addEventListener("click", async () => {
    await request("/api/v1/social-hub/audience-insights/generate", { method: "POST" });
    showToast("Audience insights updated from real interactions.");
    await loadInsights();
  });

  // ------------------------------------------------------------------
  // 11. Reports & Exports
  // ------------------------------------------------------------------
  async function loadReports() {
    const reps = await request("/api/v1/social-hub/reports");
    const list = qs("#sh-reports-list");
    list.replaceChildren();
    if (reps.length === 0) {
      list.append(el("p", "muted small", "No reports generated yet."));
      return;
    }
    for (const r of reps) {
      const card = el("div", "sh-card");
      const head = el("div", "sh-card-head");
      head.append(el("strong", "", `${r.period_type.toUpperCase()} Report`), el("span", "muted small", `${r.date_from.slice(0, 10)} → ${r.date_to.slice(0, 10)}`));
      const sum = r.summary || {};
      card.append(
        head,
        el("p", "small", `Sources: ${(r.data_sources || []).join(", ") || "None"} · Unavailable metrics: ${(r.unavailable_metrics || []).join(", ") || "None"}`),
        el("p", "muted small", `Posts: ${sum.published_posts ?? 0} · Inbox: ${sum.inbox_items_total ?? 0} · Unanswered: ${sum.unanswered_items ?? 0} · Opportunities: ${sum.business_opportunities ?? 0}`),
      );
      const actions = el("div", "sh-action-row");
      for (const fmt of ["pdf", "csv", "xlsx"]) {
        const a = el("a", "sh-pill", `Export ${fmt.toUpperCase()}`);
        a.href = `/api/v1/social-hub/reports/${r.id}/export?format=${fmt}`;
        actions.append(a);
      }
      card.append(actions);
      list.append(card);
    }
  }
  qs("#sh-inbox-clear-read-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Clear all read and archived messages from Unified Inbox?")) return;
    const res = await request("/api/v1/social-hub/inbox/clear?scope=read_or_archived", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} read/archived inbox item(s).`);
    await loadInbox();
  });

  qs("#sh-inbox-clear-all-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Delete ALL synced inbox items (including unread)?")) return;
    const res = await request("/api/v1/social-hub/inbox/clear?scope=all", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} inbox item(s).`);
    await loadInbox();
  });

  qs("#sh-cal-clear-history-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Clear published, cancelled, and failed posts from queue history? Scheduled and awaiting-approval posts will be kept.")) return;
    const res = await request("/api/v1/social-hub/publications/clear-history", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} queue history item(s).`);
    await loadSocialCalendar();
  });

  qs("#sh-reports-clear-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Delete all generated Social Hub reports?")) return;
    const res = await request("/api/v1/social-hub/reports/clear", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} report(s).`);
    await loadReports();
  });

  qs("#sh-audit-clear-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Clear Social Hub audit log history?")) return;
    const res = await request("/api/v1/social-hub/audit-log/clear", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} audit log entry(ies).`);
    await loadSettingsTab();
  });

  qs("#sh-generate-report-btn")?.addEventListener("click", async () => {
    await request("/api/v1/social-hub/reports/generate", {
      method: "POST",
      body: JSON.stringify({ period_type: qs("#sh-report-period").value }),
    });
    showToast("Report generated.");
    await loadReports();
  });

  // ------------------------------------------------------------------
  // 12. Automation & Owner Profile
  // ------------------------------------------------------------------
  async function loadAutomationTab() {
    const [profile, policies] = await Promise.all([
      request("/api/v1/social-hub/owner-profile"),
      request("/api/v1/social-hub/automation-policies"),
    ]);
    qs("#sh-profile-bio").value = profile.professional_bio || "";
    qs("#sh-profile-topics").value = (profile.expertise_topics || []).join(", ");
    qs("#sh-profile-tone").value = profile.default_tone || "professional";
    qs("#sh-profile-signature").value = profile.signature_notes || "";

    const list = qs("#sh-automation-list");
    list.replaceChildren();
    for (const p of policies) {
      const card = el("div", "sh-card");
      const head = el("div", "sh-card-head");
      head.append(platformTag(p.platform), makeBadge(p.enabled ? "Enabled" : "Disabled", p.enabled ? "ok" : ""));
      card.append(head, el("p", "muted small", `Permitted: ${p.permitted_categories.join(", ") || "None"} · Require owner review: ${p.require_owner_review}`));
      const revBtn = el("button", "note-action", "Revoke");
      revBtn.type = "button";
      revBtn.addEventListener("click", async () => {
        await request(`/api/v1/social-hub/automation-policies/${p.id}/revoke`, { method: "POST" });
        showToast("Automation rule revoked.");
        await loadAutomationTab();
      });
      card.append(revBtn);
      list.append(card);
    }
  }

  qs("#sh-owner-profile-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await request("/api/v1/social-hub/owner-profile", {
      method: "PUT",
      body: JSON.stringify({
        professional_bio: qs("#sh-profile-bio").value,
        expertise_topics: qs("#sh-profile-topics").value.split(",").map((s) => s.trim()).filter(Boolean),
        default_tone: qs("#sh-profile-tone").value,
        signature_notes: qs("#sh-profile-signature").value,
      }),
    });
    showToast("Owner communication profile saved.");
  });

  qs("#sh-automation-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await request("/api/v1/social-hub/automation-policies", {
      method: "PUT",
      body: JSON.stringify({
        platform: qs("#sh-auto-platform").value,
        enabled: qs("#sh-auto-enabled").checked,
        permitted_categories: qs("#sh-auto-categories").value.split(",").map((s) => s.trim()).filter(Boolean),
        require_owner_review: qs("#sh-auto-require-review").checked,
      }),
    });
    showToast("Automation policy updated.");
    await loadAutomationTab();
  });

  // ------------------------------------------------------------------
  // 13. Integration Settings & Audit Log
  // ------------------------------------------------------------------
  async function loadSettingsTab() {
    const [apps, prefs, audits] = await Promise.all([
      request("/api/v1/social-hub/oauth-apps"),
      request("/api/v1/social-hub/notifications/preferences"),
      request("/api/v1/social-hub/audit-events?limit=50"),
    ]);

    const appList = qs("#sh-oauth-app-list");
    appList.replaceChildren();
    if (apps.length === 0) {
      appList.append(el("p", "muted small", "No OAuth developer applications configured yet."));
    } else {
      for (const a of apps) {
        appList.append(el("div", "sh-card", `${a.platform.toUpperCase()} · Client ID: ${a.client_id} · Redirect: ${a.redirect_uri}`));
      }
    }

    qs("#sh-notif-min-priority").value = prefs.min_priority || "low";
    qs("#sh-notif-frequency").value = prefs.frequency || "realtime";
    qs("#sh-notif-quiet-start").value = prefs.quiet_hours_start || "";
    qs("#sh-notif-quiet-end").value = prefs.quiet_hours_end || "";
    qs("#sh-notif-desktop").checked = Boolean(prefs.desktop_notifications);
    qs("#sh-notif-sound").checked = Boolean(prefs.sound_enabled);

    const auditList = qs("#sh-audit-list");
    auditList.replaceChildren();
    if (audits.length === 0) {
      auditList.append(el("p", "muted small", "No Social Hub audit events recorded yet."));
    } else {
      for (const ev of audits) {
        auditList.append(
          el("div", "sh-card", `${ev.created_at} · ${ev.event_type} · ${ev.outcome} · ${JSON.stringify(ev.details)}`),
        );
      }
    }
  }

  function syncOAuthSetupHints() {
    const platSel = qs("#sh-oauth-app-platform");
    if (!platSel) return;
    const info = shState.platforms.find((p) => p.platform === platSel.value);
    if (!info) return;
    const cbInput = qs("#sh-oauth-default-callback");
    const scopeInput = qs("#sh-oauth-scopes");
    if (cbInput) cbInput.value = info.default_redirect_uri || "";
    if (scopeInput && !scopeInput.dataset.userEdited) {
      scopeInput.value = (info.default_scopes || []).join(", ");
    }
  }

  qs("#sh-oauth-app-platform")?.addEventListener("change", () => {
    const scopeInput = qs("#sh-oauth-scopes");
    if (scopeInput) delete scopeInput.dataset.userEdited;
    syncOAuthSetupHints();
  });
  qs("#sh-oauth-scopes")?.addEventListener("input", (e) => {
    e.target.dataset.userEdited = "true";
  });
  qs("#sh-copy-callback-btn")?.addEventListener("click", async () => {
    const uri = qs("#sh-oauth-default-callback")?.value || "";
    if (!uri) return;
    await navigator.clipboard?.writeText(uri);
    showToast("Callback URI copied to clipboard.");
  });

  qs("#sh-oauth-app-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const rawScopes = qs("#sh-oauth-scopes")?.value.trim() || "";
    const scopes = rawScopes ? rawScopes.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean) : null;
    try {
      await request(`/api/v1/social-hub/oauth-apps/${qs("#sh-oauth-app-platform").value}`, {
        method: "PUT",
        body: JSON.stringify({
          client_id: qs("#sh-oauth-client-id").value,
          client_secret: qs("#sh-oauth-client-secret").value,
          redirect_uri: qs("#sh-oauth-redirect-uri").value,
          scopes,
        }),
      });
      e.target.reset();
      if (qs("#sh-oauth-scopes")) delete qs("#sh-oauth-scopes").dataset.userEdited;
      syncOAuthSetupHints();
      showToast("OAuth application credentials encrypted and stored.");
      await loadSettingsTab();
    } catch (err) {
      showToast(`Failed to save OAuth client: ${err.message}`);
    }
  });

  let awaitingOAuthWindow = false;
  qs("#sh-start-oauth-btn")?.addEventListener("click", () => {
    awaitingOAuthWindow = true;
  });
  window.addEventListener("focus", () => {
    if (awaitingOAuthWindow && !qs("#social-content").hidden) {
      awaitingOAuthWindow = false;
      loadSocialHub();
    }
  });

  qs("#sh-notif-prefs-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await request("/api/v1/social-hub/notifications/preferences", {
      method: "PUT",
      body: JSON.stringify({
        min_priority: qs("#sh-notif-min-priority").value,
        frequency: qs("#sh-notif-frequency").value,
        quiet_hours_start: qs("#sh-notif-quiet-start").value,
        quiet_hours_end: qs("#sh-notif-quiet-end").value,
        desktop_notifications: qs("#sh-notif-desktop").checked,
        sound_enabled: qs("#sh-notif-sound").checked,
      }),
    });
    showToast("Notification preferences saved.");
  });

  // Handle OAuth redirect feedback parameters
  const urlParams = new URLSearchParams(window.location.search);
  const oauthOutcome = urlParams.get("social_oauth_result") || urlParams.get("gmail_result");
  if (oauthOutcome) {
    const plat = urlParams.get("platform") || (urlParams.has("gmail_result") ? "gmail" : "social");
    const reason = urlParams.get("reason");
    window.history.replaceState({}, document.title, window.location.pathname);
    window.setTimeout(() => {
      showToast(reason ? `${plat}: OAuth ${oauthOutcome} — ${reason}` : `${plat}: OAuth ${oauthOutcome}.`);
    }, 300);
  }
})();
