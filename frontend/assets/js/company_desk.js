(() => {
  const qs = (sel) => document.querySelector(sel);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function makeBadge(text, tone = "") {
    return el("span", `sh-badge${tone ? " " + tone : ""}`, String(text || "").replaceAll("_", " "));
  }

  const cdState = {
    companies: [],
    selectedCompanyId: "",
    view: "desk",
    status: "open",
    channel: "",
    query: "",
    tickets: [],
    selectedConvId: "",
    replyMode: "reply",
    canned: [],
    socialAccounts: [],
  };

  function selectedCompany() {
    return cdState.companies.find((c) => c.id === cdState.selectedCompanyId) || null;
  }

  function setInnerView(view) {
    cdState.view = view;
    document.querySelectorAll("[data-cd-view]").forEach((b) => {
      b.classList.toggle("active", b.dataset.cdView === view);
    });
    const map = {
      desk: "#cd-view-desk",
      analysis: "#cd-view-analysis",
      crm: "#cd-view-crm",
      widget: "#cd-view-widget",
    };
    for (const [k, sel] of Object.entries(map)) {
      const node = qs(sel);
      if (node) node.hidden = k !== view;
    }
    if (view === "desk") loadTickets();
    if (view === "analysis") renderAnalysisBase();
    if (view === "crm") {
      loadContacts();
      loadCanned();
    }
    if (view === "widget") renderWidgetAndLinks();
  }

  document.querySelectorAll("[data-cd-view]").forEach((btn) => {
    btn.addEventListener("click", () => setInnerView(btn.dataset.cdView));
  });

  document.querySelectorAll("[data-cd-status]").forEach((btn) => {
    btn.addEventListener("click", () => {
      cdState.status = btn.dataset.cdStatus;
      document.querySelectorAll("[data-cd-status]").forEach((b) => b.classList.toggle("active", b === btn));
      loadTickets();
    });
  });

  qs("#cd-toggle-add-company-btn")?.addEventListener("click", () => {
    const f = qs("#cd-add-company-form");
    if (f) f.hidden = !f.hidden;
  });
  qs("#cd-cancel-add-company-btn")?.addEventListener("click", () => {
    const f = qs("#cd-add-company-form");
    if (f) f.hidden = true;
  });
  qs("#cd-refresh-all-btn")?.addEventListener("click", () => loadCompanyDesk());

  async function runChannelSync() {
    const btn = qs("#cd-sync-channels-btn");
    if (btn) btn.disabled = true;
    try {
      const query = cdState.selectedCompanyId ? `?company_id=${encodeURIComponent(cdState.selectedCompanyId)}` : "";
      const res = await request(`/api/v1/company-desk/sync-channels${query}`, { method: "POST" });
      if ((res.linked_accounts_checked || 0) === 0) {
        showToast("No linked Gmail/Social accounts yet. Link accounts in Widget & Social Links first.");
      } else {
        showToast(`Synced ${res.imported || 0} new email/social conversation(s) into Desk (${res.skipped || 0} already present).`);
      }
      await loadCompanyDesk();
    } catch (err) {
      showToast(`Sync error: ${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  qs("#cd-sync-channels-btn")?.addEventListener("click", runChannelSync);

  qs("#cd-company-select")?.addEventListener("change", (e) => {
    cdState.selectedCompanyId = e.target.value || "";
    renderCompaniesStrip();
    setInnerView(cdState.view);
  });

  qs("#cd-channel-filter")?.addEventListener("change", (e) => {
    cdState.channel = e.target.value || "";
    loadTickets();
  });

  qs("#cd-search-input")?.addEventListener("input", (e) => {
    cdState.query = e.target.value || "";
    loadTickets();
  });

  qs("#cd-add-company-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const created = await request("/api/v1/company-desk/companies", {
        method: "POST",
        body: JSON.stringify({
          name: qs("#cd-new-name").value.trim(),
          website_url: qs("#cd-new-url").value.trim(),
          industry: qs("#cd-new-industry").value.trim(),
          brand_color: qs("#cd-new-color").value || "#4f46e5",
          description: qs("#cd-new-desc").value.trim(),
        }),
      });
      e.target.reset();
      e.target.hidden = true;
      cdState.selectedCompanyId = created.id;
      showToast(`Added company: ${created.name}`);
      await loadCompanyDesk();
    } catch (err) {
      showToast(`Could not create company: ${err.message}`);
    }
  });

  function renderCompanySelector() {
    const sel = qs("#cd-company-select");
    if (!sel) return;
    sel.replaceChildren();
    const allOpt = el("option", "", "All Companies");
    allOpt.value = "";
    sel.append(allOpt);
    for (const c of cdState.companies) {
      const opt = el("option", "", `${c.name} (${c.open_count} open)`);
      opt.value = c.id;
      sel.append(opt);
    }
    if (cdState.selectedCompanyId && cdState.companies.some((c) => c.id === cdState.selectedCompanyId)) {
      sel.value = cdState.selectedCompanyId;
    } else {
      cdState.selectedCompanyId = "";
      sel.value = "";
    }
  }

  function renderCompaniesStrip() {
    const strip = qs("#cd-companies-strip");
    if (!strip) return;
    strip.replaceChildren();
    if (cdState.companies.length === 0) {
      strip.append(el("p", "muted small", "No companies added yet. Click + Add Company (e.g. Biomedical Horizon Networks) to start tracking website chats, customer reviews, and linked social accounts."));
      return;
    }
    for (const c of cdState.companies) {
      const card = el("button", `cd-company-chip${c.id === cdState.selectedCompanyId ? " active" : ""}`);
      card.type = "button";
      const dot = el("span", "cd-color-dot");
      dot.style.backgroundColor = c.brand_color || "#4f46e5";
      const avgTxt = c.avg_rating !== null && c.avg_rating !== undefined ? ` · ${c.avg_rating}★` : "";
      const meta = el("span", "muted small", `${c.open_count} open · ${c.review_count} rev${avgTxt} · ${c.linked_accounts_count} ch`);
      card.append(dot, el("strong", "small", c.name), meta);
      card.addEventListener("click", () => {
        cdState.selectedCompanyId = c.id;
        renderCompanySelector();
        renderCompaniesStrip();
        renderCompanyConnectionBar();
        setInnerView(cdState.view);
      });
      strip.append(card);
    }
    renderCompanyConnectionBar();
  }

  function renderCompanyConnectionBar() {
    const bar = qs("#cd-company-connection-bar");
    if (!bar) return;
    const comp = selectedCompany();
    if (!comp) {
      bar.hidden = true;
      bar.replaceChildren();
      return;
    }
    const isActive = comp.status === "active";
    bar.hidden = false;
    bar.className = `cd-conn-bar ${isActive ? "is-active" : "is-paused"}`;
    bar.replaceChildren();

    const left = el("div", "pi-row");
    left.append(
      makeBadge(isActive ? "● WEBSITE CONNECTED" : "⏸ WEBSITE PAUSED", isActive ? "ok" : "warn"),
      el("strong", "small", comp.name),
    );
    if (comp.website_url) {
      const a = document.createElement("a");
      a.className = "sh-msg-link small";
      a.href = comp.website_url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.textContent = comp.website_url;
      left.append(a);
    } else {
      left.append(el("span", "muted small", "No URL connected"));
    }

    const right = el("div", "pi-row");
    const setupBtn = el("button", "button button-secondary sh-btn-sm", comp.website_url ? "Manage Website & Links" : "Connect Website");
    setupBtn.type = "button";
    setupBtn.addEventListener("click", () => {
      setInnerView("widget");
      qs("#cd-conn-url-input")?.focus();
    });

    const toggleBtn = el(
      "button",
      `button button-secondary sh-btn-sm${isActive ? " sh-btn-danger-soft" : ""}`,
      isActive ? "Disconnect Website" : "Reconnect Website",
    );
    toggleBtn.type = "button";
    toggleBtn.addEventListener("click", async () => {
      const action = isActive ? "disconnect" : "connect";
      if (isActive && !window.confirm(`Pause/disconnect website widget intake for ${comp.name}?`)) return;
      await request(`/api/v1/company-desk/companies/${comp.id}/website-connection`, {
        method: "POST",
        body: JSON.stringify({ action }),
      });
      showToast(isActive ? `${comp.name} website paused/disconnected.` : `${comp.name} website reconnected.`);
      await loadCompanyDesk();
    });

    const delCompBtn = el("button", "button button-secondary sh-btn-sm sh-btn-danger-soft", "🗑 Delete Company");
    delCompBtn.type = "button";
    delCompBtn.addEventListener("click", async () => {
      if (!window.confirm(`Delete company "${comp.name}" and ALL its tickets, reviews, contacts, and website checks?`)) return;
      await request(`/api/v1/company-desk/companies/${comp.id}`, { method: "DELETE" });
      cdState.selectedCompanyId = "";
      cdState.selectedConvId = "";
      showToast(`Deleted company ${comp.name}.`);
      await loadCompanyDesk();
    });

    right.append(setupBtn, toggleBtn, delCompBtn);
    bar.append(left, right);
  }

  async function loadTickets() {
    const list = qs("#cd-ticket-list");
    if (!list) return;
    const params = new URLSearchParams();
    if (cdState.selectedCompanyId) params.set("company_id", cdState.selectedCompanyId);
    if (cdState.status) params.set("status", cdState.status);
    if (cdState.channel) params.set("channel", cdState.channel);
    if (cdState.query) params.set("query", cdState.query);
    try {
      cdState.tickets = await request(`/api/v1/company-desk/conversations?${params.toString()}`);
    } catch (_e) {
      cdState.tickets = [];
    }
    list.replaceChildren();
    if (cdState.tickets.length === 0) {
      if (cdState.channel === "email" || cdState.channel === "social") {
        const emptyWrap = el("div", "pi-stack");
        const hasLinks = cdState.companies.some((c) => (c.linked_accounts_count || 0) > 0);
        emptyWrap.append(
          el(
            "p",
            "muted small",
            hasLinks
              ? `No synced ${cdState.channel} conversations yet matching this filter.`
              : `No Gmail or Social accounts are linked to a company yet. Link accounts to pull ${cdState.channel} threads into the Desk.`,
          ),
        );
        const actionBtn = el(
          "button",
          "button button-secondary sh-btn-sm",
          hasLinks ? "⇄ Sync Linked Email & Social Now" : "Link Gmail & Social Accounts →",
        );
        actionBtn.type = "button";
        actionBtn.addEventListener("click", () => {
          if (hasLinks) {
            runChannelSync();
          } else {
            setInnerView("widget");
          }
        });
        emptyWrap.append(actionBtn);
        list.append(emptyWrap);
        return;
      }
      list.append(el("p", "muted small", "No conversations matching this filter. Use Widget & Social Links → Test Widget Live to simulate a customer inquiry or review."));
      return;
    }
    for (const t of cdState.tickets) {
      const btn = el("button", `sh-inbox-item${t.id === cdState.selectedConvId ? " selected" : ""}${t.unread_count > 0 ? " unread" : ""}`);
      btn.type = "button";
      const head = el("div", "sh-card-head");
      head.append(
        el("strong", "small", t.contact_name || "Customer"),
        makeBadge(t.priority, t.priority === "urgent" ? "danger" : (t.priority === "high" ? "warn" : "")),
      );
      const tagsRow = el("div", "sh-cap-grid");
      tagsRow.append(makeBadge(t.company_name));
      tagsRow.append(makeBadge(t.channel));
      if (t.rating) tagsRow.append(el("span", "cd-stars", `${"★".repeat(t.rating)}${"☆".repeat(5 - t.rating)}`));
      const preview = String(t.last_message?.body || t.subject || "").replace(/\s+/g, " ").trim().slice(0, 95);
      btn.append(head, tagsRow, el("div", "muted small", preview));
      btn.addEventListener("click", () => selectTicket(t.id));
      list.append(btn);
    }
  }

  async function selectTicket(convId) {
    cdState.selectedConvId = convId;
    document.querySelectorAll("#cd-ticket-list .sh-inbox-item").forEach((b) => b.classList.remove("selected"));
    const detail = await request(`/api/v1/company-desk/conversations/${convId}`).catch(() => null);
    if (!detail) return;
    cdState.selectedConvDetail = detail;
    qs("#cd-thread-empty").hidden = true;
    qs("#cd-thread-wrap").hidden = false;
    syncSendLiveButton();

    const head = qs("#cd-thread-head");
    head.replaceChildren();
    const top = el("div", "sh-card-head");
    top.append(
      el("strong", "", `${detail.subject || detail.channel} — ${detail.contact_name}`),
      makeBadge(detail.status, detail.status === "resolved" ? "ok" : "warn"),
      makeBadge(detail.sentiment, detail.sentiment === "negative" ? "danger" : (detail.sentiment === "positive" ? "ok" : "")),
    );
    if (detail.rating) top.append(el("span", "cd-stars", `${"★".repeat(detail.rating)}${"☆".repeat(5 - detail.rating)}`));
    head.append(top, el("div", "muted small", `${detail.company_name} · ${detail.channel.replaceAll("_", " ")}${detail.contact_email ? ` · ${detail.contact_email}` : ""}`));

    const msgsBox = qs("#cd-thread-messages");
    msgsBox.replaceChildren();
    for (const m of detail.messages || []) {
      const cls = m.is_private
        ? "cd-msg cd-msg-private"
        : (m.sender_type === "agent" ? "cd-msg cd-msg-agent" : "cd-msg cd-msg-customer");
      const bubble = el("div", cls);
      const mHead = el("div", "cd-msg-meta");
      mHead.append(
        el("strong", "small", m.is_private ? `🔒 Private Note · ${m.sender_name}` : m.sender_name),
        el("span", "muted small", m.created_at),
      );
      bubble.append(mHead, el("div", "cd-msg-body", m.body));
      msgsBox.append(bubble);
    }
    msgsBox.scrollTop = msgsBox.scrollHeight;

    renderCrmSidebar(detail);
  }

  function renderCrmSidebar(detail) {
    const box = qs("#cd-crm-sidebar");
    if (!box) return;
    box.replaceChildren();
    const triageBox = el("div", "cd-ai-triage-box");
    const triageBtn = el("button", "button button-secondary sh-btn-sm", "✨ AI Triage & Auto-Tag");
    triageBtn.type = "button";
    const triageOut = el("div", "pi-stack");
    triageBtn.addEventListener("click", async () => {
      triageBtn.disabled = true;
      triageOut.replaceChildren(el("p", "muted small", "Analyzing conversation with Gemini…"));
      try {
        const res = await request(`/api/v1/company-desk/conversations/${detail.id}/ai-triage`, {
          method: "POST",
          body: JSON.stringify({ apply_changes: true }),
        });
        triageOut.replaceChildren();
        triageOut.append(
          makeBadge(res.ai_powered ? "GEMINI AI" : "RULE-BASED", res.ai_powered ? "ok" : "warn"),
          el("div", "small", res.summary || ""),
          el("div", "muted small", `Next: ${res.next_action || ""}`),
        );
        showToast(res.ai_powered ? "✨ Gemini triage & tags applied." : "Rule-based triage applied.");
        await loadTickets();
        await selectTicket(detail.id);
      } catch (err) {
        triageOut.replaceChildren(el("p", "muted small", `Triage failed: ${err.message}`));
      } finally {
        triageBtn.disabled = false;
      }
    });
    triageBox.append(triageBtn, triageOut);

    box.append(
      triageBox,
      el("div", "pi-card-item", `Contact: ${detail.contact_name}\nEmail: ${detail.contact_email || "—"}\nPhone: ${detail.contact_phone || "—"}`),
    );
    if (detail.page_url) {
      box.append(el("div", "muted small", `Source page: ${detail.page_url}`));
    }

    const stSel = document.createElement("select");
    ["open", "pending", "snoozed", "resolved"].forEach((s) => {
      const o = el("option", "", s.toUpperCase());
      o.value = s;
      stSel.append(o);
    });
    stSel.value = detail.status;

    const prSel = document.createElement("select");
    ["low", "normal", "high", "urgent"].forEach((p) => {
      const o = el("option", "", p.toUpperCase());
      o.value = p;
      prSel.append(o);
    });
    prSel.value = detail.priority;

    const lblInp = document.createElement("input");
    lblInp.placeholder = "Labels (comma separated)";
    lblInp.value = (detail.labels || []).join(", ");

    const csatSel = document.createElement("select");
    const noneCsat = el("option", "", "CSAT: Not rated");
    noneCsat.value = "";
    csatSel.append(noneCsat);
    [5, 4, 3, 2, 1].forEach((n) => {
      const o = el("option", "", `CSAT: ${n}★`);
      o.value = String(n);
      csatSel.append(o);
    });
    csatSel.value = detail.csat_score ? String(detail.csat_score) : "";

    const saveBtn = el("button", "button button-primary sh-btn-sm", "Update Ticket");
    saveBtn.type = "button";
    saveBtn.addEventListener("click", async () => {
      const updated = await request(`/api/v1/company-desk/conversations/${detail.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          status: stSel.value,
          priority: prSel.value,
          labels: lblInp.value.split(",").map((x) => x.trim()).filter(Boolean),
          csat_score: csatSel.value ? Number(csatSel.value) : null,
        }),
      });
      showToast("Conversation updated.");
      await loadTickets();
      await selectTicket(updated.id);
    });

    const f1 = el("div", "marda-field");
    f1.append(el("label", "", "Status"), stSel);
    const f2 = el("div", "marda-field");
    f2.append(el("label", "", "Priority"), prSel);
    const f3 = el("div", "marda-field");
    f3.append(el("label", "", "Labels"), lblInp);
    const f4 = el("div", "marda-field");
    f4.append(el("label", "", "CSAT Score"), csatSel);

    const delTicketBtn = el("button", "button button-secondary sh-btn-sm sh-btn-danger-soft", "🗑 Delete Ticket");
    delTicketBtn.type = "button";
    delTicketBtn.addEventListener("click", async () => {
      if (!window.confirm(`Delete this conversation with ${detail.contact_name}?`)) return;
      await request(`/api/v1/company-desk/conversations/${detail.id}`, { method: "DELETE" });
      cdState.selectedConvId = "";
      qs("#cd-thread-wrap").hidden = true;
      qs("#cd-thread-empty").hidden = false;
      showToast("Conversation deleted.");
      await loadCompanyDesk();
    });

    box.append(f1, f2, f3, f4, saveBtn, delTicketBtn);
  }

  function syncSendLiveButton() {
    const liveBtn = qs("#cd-reply-send-live-btn");
    if (!liveBtn) return;
    const detail = cdState.selectedConvDetail;
    const canLive = Boolean(detail && detail.linked_social_item_id && cdState.replyMode === "reply");
    liveBtn.hidden = !canLive;
    if (canLive) {
      const plat = String(detail.linked_social_platform || detail.channel || "external").toUpperCase();
      liveBtn.textContent = `🚀 Approve & Send Live (${plat})`;
    }
  }

  function setReplyMode(mode) {
    cdState.replyMode = mode;
    const isNote = mode === "note";
    qs("#cd-mode-reply-btn")?.classList.toggle("active", !isNote);
    qs("#cd-mode-note-btn")?.classList.toggle("active", isNote);
    const btn = qs("#cd-reply-submit-btn");
    if (btn) btn.textContent = isNote ? "Add Private Note" : "Send Reply";
    const ta = qs("#cd-reply-body");
    if (ta) ta.placeholder = isNote ? "Internal yellow note (never sent to customer)…" : "Type a reply to the customer…";
    syncSendLiveButton();
  }

  qs("#cd-reply-send-live-btn")?.addEventListener("click", async () => {
    const detail = cdState.selectedConvDetail;
    if (!cdState.selectedConvId || !detail?.linked_social_item_id) return;
    const ta = qs("#cd-reply-body");
    const body = ta?.value?.trim() || "";
    if (!body) {
      showToast("Write or AI-draft a reply first.");
      ta?.focus();
      return;
    }
    const plat = String(detail.linked_social_platform || detail.channel || "external").toUpperCase();
    if (!window.confirm(`Approve and send this reply LIVE via ${plat} to ${detail.contact_name || "recipient"}?`)) return;
    const btn = qs("#cd-reply-send-live-btn");
    if (btn) btn.disabled = true;
    try {
      const res = await request(`/api/v1/company-desk/conversations/${cdState.selectedConvId}/send-live`, {
        method: "POST",
        body: JSON.stringify({ body, approved: true }),
      });
      if (ta) ta.value = "";
      const ref = res.external_reply_id ? ` (ID: ${res.external_reply_id})` : "";
      showToast(`✓ Delivered live via ${String(res.platform || plat).toUpperCase()}${ref}`);
      await selectTicket(cdState.selectedConvId);
      await loadTickets();
    } catch (err) {
      showToast(`Live send failed: ${err.message}`);
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  qs("#cd-mode-reply-btn")?.addEventListener("click", () => setReplyMode("reply"));
  qs("#cd-mode-note-btn")?.addEventListener("click", () => setReplyMode("note"));

  qs("#cd-canned-picker")?.addEventListener("change", (e) => {
    const val = e.target.value;
    if (!val) return;
    const ta = qs("#cd-reply-body");
    if (ta) ta.value = ta.value ? `${ta.value}\n${val}` : val;
    e.target.value = "";
    ta?.focus();
  });

  qs("#cd-ai-draft-btn")?.addEventListener("click", async () => {
    if (!cdState.selectedConvId) return showToast("Select a conversation first.");
    const btn = qs("#cd-ai-draft-btn");
    btn.disabled = true;
    const style = qs("#cd-ai-style")?.value || "professional";
    try {
      const res = await request(`/api/v1/company-desk/conversations/${cdState.selectedConvId}/ai-draft`, {
        method: "POST",
        body: JSON.stringify({ style }),
      });
      const ta = qs("#cd-reply-body");
      if (ta) ta.value = res.draft || "";
      setReplyMode("reply");
      showToast(res.ai_powered ? `✨ Gemini (${style}) reply draft ready.` : "Rule-based fallback draft ready (check Gemini config).");
    } catch (err) {
      showToast(`AI draft error: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });

  qs("#cd-reply-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!cdState.selectedConvId) return showToast("Select a conversation first.");
    const ta = qs("#cd-reply-body");
    const body = ta?.value?.trim() || "";
    if (!body) return;
    try {
      await request(`/api/v1/company-desk/conversations/${cdState.selectedConvId}/messages`, {
        method: "POST",
        body: JSON.stringify({ body, is_private: cdState.replyMode === "note" }),
      });
      ta.value = "";
      showToast(cdState.replyMode === "note" ? "Private note saved." : "Reply recorded.");
      await selectTicket(cdState.selectedConvId);
      await loadTickets();
    } catch (err) {
      showToast(`Could not send message: ${err.message}`);
    }
  });

  async function loadCanned() {
    try {
      cdState.canned = await request(`/api/v1/company-desk/canned-responses${cdState.selectedCompanyId ? `?company_id=${encodeURIComponent(cdState.selectedCompanyId)}` : ""}`);
    } catch (_e) {
      cdState.canned = [];
    }
    const picker = qs("#cd-canned-picker");
    if (picker) {
      picker.replaceChildren();
      const first = el("option", "", "/ Canned reply…");
      first.value = "";
      picker.append(first);
      for (const c of cdState.canned) {
        const o = el("option", "", `/${c.short_code} — ${c.title}`);
        o.value = c.content;
        picker.append(o);
      }
    }
    const list = qs("#cd-canned-list");
    if (list) {
      list.replaceChildren();
      for (const c of cdState.canned) {
        const card = el("div", "sh-card");
        const head = el("div", "sh-card-head");
        head.append(el("strong", "small", `/${c.short_code} · ${c.title}`));
        const del = el("button", "note-action", "Delete");
        del.type = "button";
        del.addEventListener("click", async () => {
          await request(`/api/v1/company-desk/canned-responses/${c.id}`, { method: "DELETE" });
          await loadCanned();
        });
        head.append(del);
        card.append(head, el("div", "muted small", c.content));
        list.append(card);
      }
    }
  }

  qs("#cd-canned-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/company-desk/canned-responses", {
        method: "POST",
        body: JSON.stringify({
          company_id: cdState.selectedCompanyId || null,
          short_code: qs("#cd-canned-code").value.trim(),
          title: qs("#cd-canned-title").value.trim(),
          content: qs("#cd-canned-content").value.trim(),
        }),
      });
      e.target.reset();
      showToast("Canned response added.");
      await loadCanned();
    } catch (err) {
      showToast(`Canned error: ${err.message}`);
    }
  });

  async function loadContacts() {
    const list = qs("#cd-contacts-list");
    if (!list) return;
    const params = new URLSearchParams();
    if (cdState.selectedCompanyId) params.set("company_id", cdState.selectedCompanyId);
    const q = qs("#cd-contacts-search")?.value?.trim() || "";
    if (q) params.set("query", q);
    const rows = await request(`/api/v1/company-desk/contacts?${params.toString()}`).catch(() => []);
    list.replaceChildren();
    if (rows.length === 0) {
      list.append(el("p", "muted small", "No customer contacts yet."));
      return;
    }
    for (const ct of rows) {
      const card = el("div", "sh-card");
      card.append(
        el("strong", "small", `${ct.name} (${ct.company_name})`),
        el("div", "muted small", `${ct.email || "No email"} · ${ct.phone || "No phone"} · ${ct.ticket_count} ticket(s)`),
      );
      const nInp = document.createElement("input");
      nInp.placeholder = "Add private CRM note…";
      nInp.value = ct.notes || "";
      const sBtn = el("button", "note-action", "Save note");
      sBtn.type = "button";
      sBtn.addEventListener("click", async () => {
        await request(`/api/v1/company-desk/contacts/${ct.id}`, {
          method: "PATCH",
          body: JSON.stringify({ notes: nInp.value }),
        });
        showToast("Contact note saved.");
      });
      const aiBtn = el("button", "note-action", "✨ AI Summarize");
      aiBtn.type = "button";
      aiBtn.addEventListener("click", async () => {
        aiBtn.disabled = true;
        try {
          const res = await request(`/api/v1/company-desk/contacts/${ct.id}/ai-summary`, {
            method: "POST",
            body: JSON.stringify({ save_to_notes: true }),
          });
          nInp.value = res.summary || "";
          showToast(res.ai_powered ? "✨ Gemini CRM summary saved." : "Summary saved from ticket facts.");
        } catch (err) {
          showToast(`Summary failed: ${err.message}`);
        } finally {
          aiBtn.disabled = false;
        }
      });
      const delCtBtn = el("button", "note-action sh-btn-danger-soft", "Delete");
      delCtBtn.type = "button";
      delCtBtn.addEventListener("click", async () => {
        if (!window.confirm(`Delete contact "${ct.name}" and their conversations?`)) return;
        await request(`/api/v1/company-desk/contacts/${ct.id}`, { method: "DELETE" });
        showToast("Contact deleted.");
        await loadContacts();
      });
      const actRow = el("div", "pi-row");
      actRow.append(sBtn, aiBtn, delCtBtn);
      card.append(nInp, actRow);
      list.append(card);
    }
  }

  qs("#cd-contacts-search")?.addEventListener("input", loadContacts);

  function renderAnalysisBase() {
    const comp = selectedCompany() || cdState.companies[0] || null;
    const wb = qs("#cd-website-status-box");
    const rv = qs("#cd-reviews-summary-box");
    if (!comp) {
      if (wb) wb.replaceChildren(el("p", "muted small", "Add a company first."));
      if (rv) rv.replaceChildren(el("p", "muted small", "Add a company first."));
      return;
    }
    if (wb) {
      wb.replaceChildren();
      const chk = comp.latest_website_check;
      if (!chk) {
        wb.append(el("p", "muted small", comp.website_url ? `Ready to check ${comp.website_url}.` : "No website URL set for this company."));
      } else {
        const ok = chk.http_status && chk.http_status < 400 && !chk.error;
        wb.append(
          makeBadge(ok ? `HTTP ${chk.http_status} OK` : (chk.error || `HTTP ${chk.http_status}`), ok ? "ok" : "danger"),
          el("div", "small", `${chk.checked_url} · ${chk.response_ms || "?"} ms · SSL: ${chk.ssl_ok ? "Yes" : "No"}`),
          el("strong", "small", chk.page_title || "(No title tag)"),
          el("div", "muted small", chk.meta_description || chk.content_excerpt || ""),
        );
      }
    }
    if (rv) {
      rv.replaceChildren(
        el("div", "small", `Reviews: ${comp.review_count} · Average rating: ${comp.avg_rating !== null && comp.avg_rating !== undefined ? `${comp.avg_rating}★` : "No ratings yet"}`),
        el("div", "small", `Open tickets: ${comp.open_count} · Urgent: ${comp.urgent_count} · Linked social accounts: ${comp.linked_accounts_count}`),
      );
    }
  }

  qs("#cd-check-website-btn")?.addEventListener("click", async () => {
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Add a company first.");
    const btn = qs("#cd-check-website-btn");
    btn.disabled = true;
    try {
      await request(`/api/v1/company-desk/companies/${comp.id}/check-website`, { method: "POST" });
      await loadCompanyDesk();
      renderAnalysisBase();
      showToast(`Checked ${comp.website_url}`);
    } catch (err) {
      showToast(`Website check error: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });

  qs("#cd-analyze-company-btn")?.addEventListener("click", async () => {
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Add a company first.");
    const btn = qs("#cd-analyze-company-btn");
    const box = qs("#cd-analysis-report-box");
    btn.disabled = true;
    try {
      const rep = await request(`/api/v1/company-desk/companies/${comp.id}/analyze`, { method: "POST" });
      box.replaceChildren();
      const head = el("div", "sh-card-head");
      head.append(
        el("strong", "", `Executive Intelligence · ${comp.name}`),
        makeBadge(rep.ai_powered ? "GEMINI AI" : "RULE-BASED FACTS", rep.ai_powered ? "ok" : "warn"),
      );
      box.append(head, el("p", "", rep.executive_summary));
      const f = rep.measured_facts || {};
      box.append(
        el("div", "muted small", `Measured Facts: ${f.total_desk_tickets || 0} ticket(s) · ${f.review_count || 0} review(s)${f.avg_rating !== null && f.avg_rating !== undefined ? ` (avg ${f.avg_rating}★)` : ""} · Sentiment +${f.sentiments?.positive || 0} / ~${f.sentiments?.neutral || 0} / -${f.sentiments?.negative || 0} · Social: ${f.social?.total_messages || 0} msg(s) (${f.social?.unread_count || 0} unread)`),
      );
      if (Array.isArray(rep.key_themes) && rep.key_themes.length > 0) {
        const themesRow = el("div", "sh-cap-grid");
        for (const theme of rep.key_themes) {
          themesRow.append(makeBadge(theme));
        }
        box.append(themesRow);
      }
      for (const r of rep.recommendations || []) {
        box.append(el("div", "pi-card-item", `→ ${r}`));
      }
      const postBtn = el("button", "button button-secondary sh-btn-sm", "📣 Draft Social Update from Report");
      postBtn.type = "button";
      postBtn.addEventListener("click", () => {
        document.querySelector('[data-sh-tab="studio"]')?.click();
        const tEl = qs("#social-draft-title");
        const cEl = qs("#social-draft-content");
        if (tEl) tEl.value = `${comp.name} — Customer & Community Update`;
        if (cEl) cEl.value = `${rep.executive_summary}\n\n${(rep.recommendations || []).map((x) => `• ${x}`).join("\n")}`;
        tEl?.focus();
        showToast("Report copied into Social Studio composer — refine & publish anytime.");
      });
      box.append(postBtn);
      showToast(rep.ai_powered ? "✨ Gemini company intelligence report ready." : "Rule-based company report ready.");
    } catch (err) {
      showToast(`Analysis error: ${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });

  qs("#cd-clear-resolved-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Clear all resolved tickets for the selected company filter?")) return;
    const qp = new URLSearchParams({ resolved_only: "true" });
    if (cdState.selectedCompanyId) qp.set("company_id", cdState.selectedCompanyId);
    const res = await request(`/api/v1/company-desk/conversations/clear?${qp.toString()}`, { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} resolved ticket(s).`);
    await loadCompanyDesk();
  });

  qs("#cd-clear-all-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Delete ALL tickets & messages for the selected company filter?")) return;
    const qp = new URLSearchParams({ resolved_only: "false" });
    if (cdState.selectedCompanyId) qp.set("company_id", cdState.selectedCompanyId);
    const res = await request(`/api/v1/company-desk/conversations/clear?${qp.toString()}`, { method: "POST" });
    cdState.selectedConvId = "";
    qs("#cd-thread-wrap").hidden = true;
    qs("#cd-thread-empty").hidden = false;
    showToast(`Cleared ${res?.cleared || 0} ticket(s).`);
    await loadCompanyDesk();
  });

  qs("#cd-clear-checks-btn")?.addEventListener("click", async () => {
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Select a company first.");
    if (!window.confirm(`Clear website health check history for ${comp.name}?`)) return;
    const res = await request(`/api/v1/company-desk/companies/${comp.id}/website-checks`, { method: "DELETE" });
    showToast(`Cleared ${res?.cleared || 0} website check(s).`);
    await loadCompanyDesk();
    renderAnalysisBase();
  });

  qs("#cd-website-conn-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Add a company first.");
    const url = qs("#cd-conn-url-input")?.value?.trim() || "";
    try {
      await request(`/api/v1/company-desk/companies/${comp.id}/website-connection`, {
        method: "POST",
        body: JSON.stringify({ action: "connect", website_url: url || null }),
      });
      if (url) {
        await request(`/api/v1/company-desk/companies/${comp.id}/check-website`, { method: "POST" }).catch(() => null);
      }
      showToast(`${comp.name} website connected!`);
      await loadCompanyDesk();
    } catch (err) {
      showToast(`Connect failed: ${err.message}`);
    }
  });

  qs("#cd-conn-pause-btn")?.addEventListener("click", async () => {
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Select a company first.");
    if (!window.confirm(`Pause/disconnect website widget intake for ${comp.name}?`)) return;
    await request(`/api/v1/company-desk/companies/${comp.id}/website-connection`, {
      method: "POST",
      body: JSON.stringify({ action: "disconnect", clear_url: false }),
    });
    showToast(`${comp.name} website widget paused/disconnected.`);
    await loadCompanyDesk();
  });

  qs("#cd-conn-clear-btn")?.addEventListener("click", async () => {
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Select a company first.");
    if (!window.confirm(`Disconnect website AND clear the URL for ${comp.name}?`)) return;
    await request(`/api/v1/company-desk/companies/${comp.id}/website-connection`, {
      method: "POST",
      body: JSON.stringify({ action: "disconnect", clear_url: true, rotate_token: true }),
    });
    showToast(`${comp.name} website detached and widget token rotated.`);
    await loadCompanyDesk();
  });

  qs("#cd-conn-rotate-btn")?.addEventListener("click", async () => {
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Select a company first.");
    if (!window.confirm(`Rotate widget token for ${comp.name}? Existing embed snippets will stop working until replaced.`)) return;
    await request(`/api/v1/company-desk/companies/${comp.id}/website-connection`, {
      method: "POST",
      body: JSON.stringify({ action: "rotate_token" }),
    });
    showToast("Widget token rotated — copy the new embed snippet below.");
    await loadCompanyDesk();
  });

  function renderWidgetAndLinks() {
    const comp = selectedCompany() || cdState.companies[0] || null;
    const snip = qs("#cd-widget-snippet");
    const checks = qs("#cd-channel-links-checks");
    const urlInp = qs("#cd-conn-url-input");
    if (!comp) {
      if (snip) snip.value = "";
      if (urlInp) urlInp.value = "";
      if (checks) checks.replaceChildren(el("p", "muted small", "Add a company first."));
      return;
    }
    if (urlInp) urlInp.value = comp.website_url || "";
    if (snip) {
      snip.value = `<script src="${window.location.origin}/api/v1/company-desk/widget/${comp.widget_token}.js" async></script>`;
    }
    if (checks) {
      checks.replaceChildren();
      const linkedSet = new Set(comp.linked_account_ids || []);
      if (cdState.socialAccounts.length === 0) {
        checks.append(el("p", "muted small", "No Social Hub accounts connected yet."));
      } else {
        for (const a of cdState.socialAccounts) {
          const lbl = el("label", "sh-check-inline");
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.name = "cd_link_account";
          cb.value = a.id;
          cb.checked = linkedSet.has(a.id);
          lbl.append(cb, el("span", "", `${a.display_name} (${a.platform} · ${a.connection_status})`));
          checks.append(lbl);
        }
      }
    }
  }

  qs("#cd-copy-widget-btn")?.addEventListener("click", async () => {
    const txt = qs("#cd-widget-snippet")?.value || "";
    if (!txt) return showToast("Select a company first.");
    try {
      await navigator.clipboard.writeText(txt);
      showToast("Widget embed snippet copied!");
    } catch (_e) {
      showToast("Copy blocked by browser.");
    }
  });

  qs("#cd-save-channels-btn")?.addEventListener("click", async () => {
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Select a company first.");
    const ids = [...document.querySelectorAll('input[name="cd_link_account"]:checked')].map((c) => c.value);
    const res = await request(`/api/v1/company-desk/companies/${comp.id}/channels`, {
      method: "PUT",
      body: JSON.stringify({ social_account_ids: ids }),
    });
    showToast(`Linked ${ids.length} account(s) to ${comp.name} · synced ${res.synced_imported || 0} new email/social thread(s).`);
    await loadCompanyDesk();
  });

  qs("#cd-sim-intake-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const comp = selectedCompany() || cdState.companies[0];
    if (!comp) return showToast("Add a company first.");
    const ch = qs("#cd-sim-channel").value;
    const payload = {
      channel: ch,
      sender_name: qs("#cd-sim-name").value.trim(),
      sender_email: qs("#cd-sim-email").value.trim(),
      body: qs("#cd-sim-body").value.trim(),
      page_url: comp.website_url || window.location.origin,
    };
    if (ch === "website_review") payload.rating = Number(qs("#cd-sim-rating").value);
    try {
      const res = await fetch(`/api/v1/company-desk/public/intake/${comp.widget_token}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      e.target.reset();
      showToast("Test customer message delivered to Omnichannel Desk!");
      await loadCompanyDesk();
      setInnerView("desk");
    } catch (err) {
      showToast(`Simulator error: ${err.message}`);
    }
  });

  async function loadCompanyDesk() {
    try {
      const [comps, accts] = await Promise.all([
        request("/api/v1/company-desk/companies"),
        request("/api/v1/social-hub/accounts").catch(() => []),
      ]);
      cdState.companies = comps;
      cdState.socialAccounts = accts;
      renderCompanySelector();
      renderCompaniesStrip();
      await loadCanned();
      setInnerView(cdState.view);
    } catch (err) {
      showToast(`Company Desk load error: ${err.message}`);
    }
  }

  window.loadCompanyDesk = loadCompanyDesk;
})();
