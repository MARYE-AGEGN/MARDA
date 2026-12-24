(() => {
  const qs = (sel) => document.querySelector(sel);

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function badge(text, tone = "") {
    return el("span", `pi-badge${tone ? " pi-badge-" + tone : ""}`, text);
  }

  function toneForStatus(status) {
    if (["available", "connected", "succeeded", "executed", "done"].includes(status)) return "ok";
    if (["failed", "error", "denied", "expired", "urgent", "unavailable"].includes(status)) return "err";
    return "warn";
  }

  const pState = {
    conversationId: null,
    selectedProjectId: null,
    plannerView: "daily",
    notifFilter: "",
  };

  // =================================================================== Overview
  async function loadOverviewStatus() {
    try {
      const [sys, routines] = await Promise.all([
        request("/api/v1/personal/system/status"),
        request("/api/v1/personal/routines"),
      ]);
      const summary = qs("#pi-overview-summary");
      if (summary) {
        summary.replaceChildren();
        const items = [
          ["Knowledge items", String(sys.knowledge?.total ?? 0), "knowledge"],
          ["Active projects", String(sys.projects_active ?? 0), "projects"],
          ["Overdue tasks", String(sys.overdue_tasks ?? 0), "planner"],
          ["Unread alerts", String(sys.unread_notifications ?? 0), "notifications"],
          ["Pending approvals", String(sys.pending_approvals ?? 0), "automation"],
          [
            "AI usage & cost",
            `${sys.ai_usage?.total_requests ?? 0} req · $${Number(sys.ai_usage?.estimated_cost_usd ?? 0).toFixed(4)}`,
            "settings",
          ],
          [
            "Social accounts",
            `${sys.social_accounts?.connected ?? 0}/${sys.social_accounts?.total ?? 0} connected`,
            "accounts",
          ],
        ];
        for (const [label, val, sec] of items) {
          const card = el("div", "pi-card-item");
          card.append(el("div", "muted small", label), el("strong", "", val));
          const btn = el("button", "note-action", "Open");
          btn.type = "button";
          btn.addEventListener("click", () => window.showMardaSection?.(sec));
          card.append(el("div", "pi-row", ""));
          card.lastChild.append(btn);
          summary.append(card);
        }
      }

      const issuesList = qs("#pi-overview-issues");
      if (issuesList) {
        issuesList.replaceChildren();
        const issues = [];
        for (const iss of sys.social_accounts?.issues || []) {
          issues.push(`${iss.platform}: ${iss.status}${iss.error ? " — " + iss.error : ""}`);
        }
        if (sys.calendar_sync?.status !== "connected") {
          issues.push(`External calendar sync: ${sys.calendar_sync?.status || "not_connected"}${sys.calendar_sync?.last_error ? " (" + sys.calendar_sync.last_error + ")" : ""}`);
        }
        if (!sys.chrome?.connected) {
          issues.push("Chrome DevTools not attached (start Chrome with --remote-debugging-port=9222 to list live tabs; URL inspection still works).");
        }
        if (sys.voice?.status !== "available") {
          issues.push(`Voice hardware: ${sys.voice?.status} (${(sys.voice?.missing || []).join(", ")})`);
        }
        for (const src of sys.research_sources || []) {
          if (src.last_status === "failed") {
            issues.push(`Research source '${src.label}' failed: ${src.last_error}`);
          }
        }
        if (issues.length === 0) {
          issuesList.append(el("p", "muted small", "No integration failures reported."));
        } else {
          for (const msg of issues) {
            issuesList.append(el("div", "pi-card-item", msg));
          }
        }
      }

      const schedList = qs("#pi-overview-scheduler");
      if (schedList) {
        schedList.replaceChildren();
        for (const job of sys.scheduler_jobs || []) {
          const card = el("div", "pi-card-item");
          const head = el("div", "pi-card-head");
          head.append(el("strong", "", job.name), badge(job.last_status, toneForStatus(job.last_status)));
          card.append(head, el("div", "muted small", `Runs: ${job.run_count} · Last: ${job.last_finished_at || "never"}`));
          if (job.last_error) card.append(el("p", "small", job.last_error));
          schedList.append(card);
        }
        if ((sys.scheduler_jobs || []).length === 0) {
          schedList.append(el("p", "muted small", "Scheduler active; waiting for first tick."));
        }
      }

      const morningCard = qs("#pi-overview-routines");
      if (morningCard) {
        morningCard.replaceChildren();
        for (const r of routines) {
          const row = el("div", "pi-card-item");
          const head = el("div", "pi-card-head");
          head.append(
            el("strong", "", r.name),
            badge(r.enabled ? (r.last_status || "scheduled") : "disabled", r.enabled ? toneForStatus(r.last_status || "ok") : "warn"),
          );
          row.append(head, el("div", "muted small", `Time: ${r.time_of_day} (${r.timezone}) · Next: ${r.next_run_at || "manual"}`));
          morningCard.append(row);
        }
      }
    } catch {
      // ignore if logged out
    }
  }

  // =============================================================== AI Assistant
  function sanitizeSpeechTextJs(text) {
    let s = String(text || "");
    s = s.replace(/\[Executed tools:[\s\S]*$/gi, "");
    s = s.replace(/```[\s\S]*?```/g, " ");
    s = s.replace(/\[\s*\{[\s\S]*?\}\s*\]/g, " ");
    s = s.replace(/\{\s*"[^"]+"\s*:[\s\S]*?\}/g, " ");
    s = s.replace(/[A-Za-z]:\\[^\s,;)"']+/g, " ");
    s = s.replace(/https?:\/\/\S+/g, " ");
    s = s.replace(/(^|\s)\/(?:api|Users|home|tmp|var|etc)\/[^\s,;)"']+/g, " ");
    s = s.replace(/\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi, " ");
    s = s.replace(/[*`#]/g, "");
    s = s.replace(/\s+/g, " ").trim();
    if (s.length > 420) {
      const cut = s.slice(0, 420);
      const p = Math.max(cut.lastIndexOf(". "), cut.lastIndexOf("! "), cut.lastIndexOf("? "));
      s = (p >= 140 ? cut.slice(0, p + 1) : cut).trim();
    }
    return s;
  }

  function isStopSpeakingPhrase(text) {
    const clean = String(text || "").toLowerCase().replace(/[^a-z\s]/g, "").replace(/\s+/g, " ").trim();
    return /^(?:please\s+)?(?:stop|stopped|stop it|stop talking|stop speaking|stop reading|be quiet|quiet|silence|shut up|cancel|enough)(?:\s+please)?$/.test(clean);
  }

  function appendChatBubble(role, text, data = null, proposals = []) {
    const log = qs("#pi-chat-log");
    if (!log) return;
    const bubble = el("div", `pi-msg pi-msg-${role}`);
    bubble.append(el("strong", "small muted", role === "user" ? "You" : "MARDA"));
    const cleanText = String(text || "").replace(/\n?\[Executed tools:[\s\S]*$/g, "").trim();
    if (role === "assistant") {
      bubble.append(renderMardaMarkdown(cleanText));
    } else {
      bubble.append(el("div", "pi-pre", cleanText));
    }
    if (Array.isArray(proposals) && proposals.length > 0) {
      for (const p of proposals) {
        if (p && p.id) bubble.append(renderPlannerProposalCard(p));
      }
    }
    if (data && Object.keys(data).length > 0) {
      const details = el("details", "small muted");
      const sum = el("summary", "", "Structured details");
      const pre = el("pre", "pi-pre", JSON.stringify(data, null, 2).slice(0, 2000));
      details.append(sum, pre);
      bubble.append(details);
    }
    log.append(bubble);
    log.scrollTop = log.scrollHeight;
  }

  async function submitAssistantMessage(text) {
    if (!text.trim()) return;
    appendChatBubble("user", text);
    try {
      const res = await request("/api/v1/personal/agent/command", {
        method: "POST",
        body: JSON.stringify({ message: text }),
      });
      if (res.handled) {
        appendChatBubble("assistant", res.reply, res.data, res.proposals || []);
        const syncHints = res.sync_hints || res.data?.sync_hints || {};
        if (syncHints.focus_date && qs("#pi-plan-date")) {
          qs("#pi-plan-date").value = syncHints.focus_date;
          pState.plannerView = "daily";
        }
        if (typeof window.mardaRefreshRelatedSections === "function" && Array.isArray(syncHints.refresh_sections) && syncHints.refresh_sections.length > 0) {
          await window.mardaRefreshRelatedSections(syncHints.refresh_sections);
        }
        await loadApprovals();
        if ((res.proposals || []).length > 0) {
          showToast("Proposal ready — approve right above or on the target tab.");
        }
        return;
      }
      // Fallback to general LLM chat task endpoint
      const chatRes = await request("/api/v1/chat", {
        method: "POST",
        body: JSON.stringify({ message: text, conversation_id: pState.conversationId }),
      });
      pState.conversationId = chatRes.conversation_id;
      for (let i = 0; i < 40; i += 1) {
        await new Promise((r) => window.setTimeout(r, 400));
        const t = await request(`/api/v1/tasks/${chatRes.task_id}`);
        if (["completed", "failed", "cancelled"].includes(t.status)) {
          appendChatBubble("assistant", t.result || `Chat ended with status: ${t.status} (${t.error_code || ""}).`);
          return;
        }
      }
      appendChatBubble("assistant", "Chat task queued; watch live updates for completion.");
    } catch (err) {
      appendChatBubble("assistant", `Error: ${err.message}`);
    }
  }

  qs("#pi-chat-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = qs("#pi-chat-input");
    const msg = input.value;
    input.value = "";
    await submitAssistantMessage(msg);
  });

  document.querySelectorAll("[data-pi-prompt]").forEach((btn) => {
    btn.addEventListener("click", () => submitAssistantMessage(btn.dataset.piPrompt || ""));
  });

  // ========================================================= Research & Trends
  async function loadResearchSection() {
    try {
      const [sources, trends] = await Promise.all([
        request("/api/v1/personal/research/sources"),
        request("/api/v1/personal/research/trends"),
      ]);
      const list = qs("#pi-research-sources");
      if (list) {
        list.replaceChildren();
        if (sources.length === 0) {
          list.append(el("p", "muted small", "No research sources configured yet. Add an RSS feed or arXiv query."));
        }
        for (const s of sources) {
          const card = el("div", "pi-card-item");
          const head = el("div", "pi-card-head");
          head.append(el("strong", "", `${s.label} [${s.kind}]`), badge(s.last_status || (s.enabled ? "ready" : "paused"), toneForStatus(s.last_status || "ok")));
          card.append(head, el("div", "muted small", `${s.target} · Items saved: ${s.items_total}`));
          if (s.last_error) card.append(el("p", "small", s.last_error));
          const row = el("div", "pi-row");
          const fetchBtn = el("button", "note-action", "Fetch now");
          fetchBtn.type = "button";
          fetchBtn.addEventListener("click", async () => {
            const res = await request(`/api/v1/personal/research/sources/${s.id}/fetch`, { method: "POST" });
            showToast(res.status === "succeeded" ? `Fetched ${res.fetched}, added ${res.added} new.` : `Fetch failed: ${res.error}`);
            await loadResearchSection();
          });
          const delBtn = el("button", "note-action", "Delete");
          delBtn.type = "button";
          delBtn.addEventListener("click", async () => {
            await request(`/api/v1/personal/research/sources/${s.id}`, { method: "DELETE" });
            await loadResearchSection();
          });
          row.append(fetchBtn, delBtn);
          card.append(row);
          list.append(card);
        }
      }
      renderTrendReport(trends);
    } catch (err) {
      showToast(`Could not load research: ${err.message}`);
    }
  }

  function renderTrendReport(report) {
    const out = qs("#pi-trends-output");
    if (!out || !report) return;
    out.replaceChildren();
    const facts = el("div", "pi-facts-box");
    facts.append(
      el("strong", "", "FACTS (Observed Data)"),
      el("p", "small", `Knowledge items: ${report.facts?.knowledge_items_analyzed ?? 0} · Social items: ${report.facts?.social_items_analyzed ?? 0}`),
      el("p", "muted small", `Recurring terms: ${(report.facts?.recurring_terms || []).map((t) => `${t.term} (${t.mentions})`).join(", ") || "none yet"}`),
    );
    const interp = el("div", "pi-interp-box");
    interp.append(
      el("strong", "", "INTERPRETATION"),
      el("p", "small", report.interpretation?.overview || ""),
      el("p", "muted small", report.interpretation?.distinction_note || ""),
    );
    out.append(facts, interp);
    for (const sig of report.signals || []) {
      const card = el("div", "pi-card-item");
      const head = el("div", "pi-card-head");
      head.append(el("strong", "", sig.label), badge(`${sig.facts?.evidence_count || 0} source(s) · ${sig.interpretation?.confidence || ""}`));
      card.append(
        head,
        el("div", "small", `Facts (origins: ${(sig.facts?.origins || []).join(", ")}, latest: ${sig.facts?.latest_date || "n/a"}):`),
        el("div", "muted small", (sig.facts?.sources || []).map((x) => `• ${x.title} (${x.origin})`).join(" | ")),
        el("div", "small", `Interpretation: ${sig.interpretation?.summary || ""}`),
      );
      out.append(card);
    }
  }

  qs("#pi-research-source-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/personal/research/sources", {
        method: "POST",
        body: JSON.stringify({
          kind: qs("#pi-src-kind").value,
          label: qs("#pi-src-label").value,
          target: qs("#pi-src-target").value,
          topic: qs("#pi-src-topic").value,
        }),
      });
      e.target.reset();
      showToast("Research source added.");
      await loadResearchSection();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-research-fetch-all")?.addEventListener("click", async () => {
    const res = await request("/api/v1/personal/research/fetch-all", { method: "POST" });
    showToast(`Polled ${res.length} source(s).`);
    await loadResearchSection();
  });

  qs("#pi-trends-analyze")?.addEventListener("click", async () => {
    const rep = await request("/api/v1/personal/research/trends/analyze", {
      method: "POST",
      body: JSON.stringify({ window_days: 30 }),
    });
    renderTrendReport(rep);
    showToast("Trend analysis updated from live records.");
  });

  qs("#pi-research-compare-btn")?.addEventListener("click", async () => {
    const topic = qs("#pi-compare-topic")?.value || "";
    const res = await request("/api/v1/personal/research/compare", {
      method: "POST",
      body: JSON.stringify({ topic, limit: 3 }),
    });
    const box = qs("#pi-compare-output");
    if (!box) return;
    box.replaceChildren();
    box.append(el("p", "small", res.interpretation));
    for (const d of res.directions || []) {
      const c = el("div", "pi-card-item");
      c.append(
        el("strong", "", `${d.direction} (${d.facts.evidence_count} evidence item(s) · ${d.interpretation.strength})`),
        el("p", "small", d.interpretation.comparison_note),
        el("p", "muted small", d.facts.evidence.map((ev) => `${ev.title} [${ev.origin}]`).join(" · ")),
      );
      box.append(c);
    }
  });

  // ========================================================== Knowledge Library
  async function loadKnowledgeLibrary() {
    try {
      const params = new URLSearchParams();
      const q = qs("#pi-kl-search")?.value.trim();
      const k = qs("#pi-kl-kind-filter")?.value;
      const col = qs("#pi-kl-col-filter")?.value;
      if (q) params.set("query", q);
      if (k) params.set("kind", k);
      if (col) params.set("collection_id", col);
      const [items, cols, projects] = await Promise.all([
        request(`/api/v1/personal/knowledge?${params}`),
        request("/api/v1/personal/knowledge/collections"),
        request("/api/v1/personal/projects"),
      ]);

      const projSel = qs("#pi-kl-project");
      if (projSel && projSel.options.length <= 1) {
        for (const p of projects) {
          const opt = el("option", "", p.name);
          opt.value = p.id;
          projSel.append(opt);
        }
      }
      const colSel = qs("#pi-kl-col-filter");
      if (colSel) {
        const cur = colSel.value;
        colSel.replaceChildren(el("option", "", "All collections"));
        colSel.firstChild.value = "";
        for (const c of cols) {
          const opt = el("option", "", `${c.name} (${c.item_count})`);
          opt.value = c.id;
          colSel.append(opt);
        }
        colSel.value = cur;
      }

      const list = qs("#pi-kl-list");
      if (!list) return;
      list.replaceChildren();
      if (items.length === 0) {
        list.append(el("p", "muted small", "No matching knowledge items."));
        return;
      }
      for (const it of items) {
        const card = el("div", "pi-card-item");
        const head = el("div", "pi-card-head");
        head.append(el("strong", "", it.title), badge(`${it.kind} · ${it.origin}`));
        card.append(head);
        if (it.url) card.append(el("div", "muted small", it.url));
        card.append(el("p", "small", it.summary || it.content.slice(0, 260)));
        if (it.tags?.length) card.append(el("div", "muted small", `Tags: ${it.tags.join(", ")}`));
        const actions = el("div", "pi-row");
        const panelSlot = el("div", "marda-ideas-drawer");
        panelSlot.hidden = true;

        const runCardAi = async (mode, btnEl) => {
          const seed = String(it.content || it.summary || it.title || "").trim();
          if (!seed) return showToast("This note has no text yet.");
          const origLabel = btnEl.textContent;
          btnEl.disabled = true;
          btnEl.textContent = "Thinking…";
          try {
            const res = await request("/api/v1/personal/ai/writing-flow", {
              method: "POST",
              body: JSON.stringify({
                action: mode,
                text: seed,
                title: it.title || "",
                context: `Knowledge Library (${it.kind || "note"})`,
                tone: "natural",
              }),
            });
            const outText = String(res.result || "").trim();
            if (!outText) return;
            panelSlot.replaceChildren();
            panelSlot.append(
              el("div", "marda-wf-drawer-head", mode === "ideas" ? "💡 Fresh Ideas for This Note" : "✨ Humanized Rewrite"),
              typeof window.renderMardaMarkdown === "function" ? window.renderMardaMarkdown(outText) : el("p", "small", outText),
            );
            const pActs = el("div", "pi-row");
            const applyBtn = el("button", "button button-primary sh-btn-sm", mode === "ideas" ? "+ Append Ideas to Note" : "✓ Save Rewrite to Note");
            applyBtn.type = "button";
            applyBtn.addEventListener("click", async () => {
              applyBtn.disabled = true;
              const nextContent = mode === "ideas"
                ? `${String(it.content || "").trim()}\n\n${outText}`.trim()
                : outText;
              await request(`/api/v1/personal/knowledge/${it.id}`, {
                method: "PATCH",
                body: JSON.stringify({ content: nextContent, summary: nextContent.slice(0, 400) }),
              });
              showToast(mode === "ideas" ? "Ideas appended & saved to note." : "Humanized text saved to note.");
              await loadKnowledgeLibrary();
            });
            const copyBtn = el("button", "note-action", "📋 Copy");
            copyBtn.type = "button";
            copyBtn.addEventListener("click", async () => {
              await navigator.clipboard?.writeText(outText).catch(() => null);
              showToast("Copied.");
            });
            const closeBtn = el("button", "note-action", "✕ Close");
            closeBtn.type = "button";
            closeBtn.addEventListener("click", () => {
              panelSlot.hidden = true;
            });
            pActs.append(applyBtn, copyBtn, closeBtn);
            panelSlot.append(pActs);
            panelSlot.hidden = false;
          } catch (err) {
            showToast(`AI Assist error: ${err.message}`);
          } finally {
            btnEl.disabled = false;
            btnEl.textContent = origLabel;
          }
        };

        const humBtn = el("button", "marda-wf-btn is-humanize", "✨ Humanize");
        humBtn.type = "button";
        humBtn.addEventListener("click", () => runCardAi("humanize", humBtn));

        const ideaBtn = el("button", "marda-wf-btn is-ideas", "💡 Ideas");
        ideaBtn.type = "button";
        ideaBtn.addEventListener("click", () => runCardAi("ideas", ideaBtn));

        const contBtn = el("button", "note-action", "✍️ Load & Continue");
        contBtn.type = "button";
        contBtn.addEventListener("click", () => {
          if (qs("#pi-kl-title")) qs("#pi-kl-title").value = it.title || "";
          if (qs("#pi-kl-kind") && it.kind) qs("#pi-kl-kind").value = it.kind;
          if (qs("#pi-kl-topic")) qs("#pi-kl-topic").value = it.topic || "";
          if (qs("#pi-kl-content")) qs("#pi-kl-content").value = it.content || it.summary || "";
          if (qs("#pi-kl-notes")) qs("#pi-kl-notes").value = it.user_notes || "";
          if (qs("#pi-kl-tags")) qs("#pi-kl-tags").value = (it.tags || []).join(", ");
          qs("#pi-kl-content")?.scrollIntoView({ behavior: "smooth", block: "center" });
          qs("#pi-kl-content")?.focus();
          showToast("Loaded into editor — use Continue, Humanize, or Ideas below the box.");
        });

        const sugBtn = el("button", "note-action", "Suggest Projects");
        sugBtn.type = "button";
        sugBtn.addEventListener("click", async () => {
          const res = await request(`/api/v1/personal/knowledge/${it.id}/suggest-projects`, { method: "POST" });
          showToast(res.length ? `Suggested ${res.length} project link(s) in Projects.` : "No close project match found.");
        });
        const delBtn = el("button", "note-action", "Delete");
        delBtn.type = "button";
        delBtn.addEventListener("click", async () => {
          if (!window.confirm(`Delete '${it.title}'?`)) return;
          await request(`/api/v1/personal/knowledge/${it.id}`, { method: "DELETE" });
          await loadKnowledgeLibrary();
        });
        actions.append(humBtn, ideaBtn, contBtn, sugBtn, delBtn);
        card.append(actions, panelSlot);
        list.append(card);
      }
    } catch (err) {
      showToast(`Knowledge library error: ${err.message}`);
    }
  }

  qs("#pi-kl-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await request("/api/v1/personal/knowledge", {
        method: "POST",
        body: JSON.stringify({
          title: qs("#pi-kl-title").value,
          kind: qs("#pi-kl-kind").value,
          url: qs("#pi-kl-url").value,
          topic: qs("#pi-kl-topic").value,
          project_id: qs("#pi-kl-project").value || null,
          content: qs("#pi-kl-content").value,
          user_notes: qs("#pi-kl-notes").value,
          tags: qs("#pi-kl-tags").value.split(",").map((s) => s.trim()).filter(Boolean),
          retention_days: qs("#pi-kl-retention").value ? Number(qs("#pi-kl-retention").value) : null,
        }),
      });
      e.target.reset();
      showToast(`Saved item.${res.project_suggestions?.length ? ` ${res.project_suggestions.length} project suggestion(s) ready.` : ""}`);
      await loadKnowledgeLibrary();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-kl-search")?.addEventListener("input", loadKnowledgeLibrary);
  qs("#pi-kl-kind-filter")?.addEventListener("change", loadKnowledgeLibrary);
  qs("#pi-kl-col-filter")?.addEventListener("change", loadKnowledgeLibrary);

  qs("#pi-kl-collection-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/personal/knowledge/collections", {
        method: "POST",
        body: JSON.stringify({ name: qs("#pi-kl-col-name").value }),
      });
      e.target.reset();
      await loadKnowledgeLibrary();
      showToast("Collection created.");
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-kl-export-json")?.addEventListener("click", () => {
    window.open("/api/v1/personal/knowledge/export?fmt=json", "_blank");
  });
  qs("#pi-kl-export-csv")?.addEventListener("click", () => {
    window.open("/api/v1/personal/knowledge/export?fmt=csv", "_blank");
  });

  // =================================================================== Projects
  async function loadProjectsWorkspace() {
    try {
      const [projects, suggestions] = await Promise.all([
        request("/api/v1/personal/projects"),
        request("/api/v1/personal/projects/suggestions"),
      ]);
      const list = qs("#pi-projects-list");
      if (list) {
        list.replaceChildren();
        if (projects.length === 0) list.append(el("p", "muted small", "No active projects yet."));
        for (const p of projects) {
          const card = el("div", "pi-card-item");
          const head = el("div", "pi-card-head");
          head.append(el("strong", "", p.name), badge(`${p.stage || "planning"} · ${p.progress?.percent ?? 0}%`, toneForStatus("ok")));
          const bar = el("div", "pi-progress-bar");
          const fill = el("div", "pi-progress-fill");
          fill.style.width = `${p.progress?.percent ?? 0}%`;
          bar.append(fill);
          card.append(head, bar, el("div", "muted small", `${p.progress?.tasks_done ?? 0}/${p.progress?.tasks_total ?? 0} tasks · ${p.progress?.milestones_done ?? 0}/${p.progress?.milestones_total ?? 0} milestones · Priority: ${p.priority}`));
          const openBtn = el("button", "note-action", "Inspect & Manage");
          openBtn.type = "button";
          openBtn.addEventListener("click", () => loadProjectDetail(p.id));
          card.append(openBtn);
          list.append(card);
        }
      }

      const sugList = qs("#pi-project-suggestions");
      if (sugList) {
        sugList.replaceChildren();
        if (suggestions.length === 0) {
          sugList.append(el("p", "muted small", "No pending relevance suggestions."));
        }
        for (const s of suggestions) {
          const card = el("div", "pi-card-item");
          card.append(
            el("strong", "", `${s.title} -> ${s.project_name}`),
            el("p", "small", `Why relevant: ${s.reason} (score ${s.relevance_score})`),
          );
          const row = el("div", "pi-row");
          for (const [label, accept] of [["Accept link", true], ["Reject", false]]) {
            const btn = el("button", "note-action", label);
            btn.type = "button";
            btn.addEventListener("click", async () => {
              await request(`/api/v1/personal/projects/suggestions/${s.id}/decide`, {
                method: "POST",
                body: JSON.stringify({ accept }),
              });
              await loadProjectsWorkspace();
              if (pState.selectedProjectId) await loadProjectDetail(pState.selectedProjectId);
            });
            row.append(btn);
          }
          card.append(row);
          sugList.append(card);
        }
      }
      if (pState.selectedProjectId) await loadProjectDetail(pState.selectedProjectId);
    } catch (err) {
      showToast(`Projects error: ${err.message}`);
    }
  }

  async function loadProjectDetail(projectId) {
    pState.selectedProjectId = projectId;
    const detail = qs("#pi-project-detail");
    if (!detail) return;
    const p = await request(`/api/v1/personal/projects/${projectId}`);
    detail.replaceChildren();
    detail.append(
      el("h3", "", p.name),
      el("p", "small", p.description || "No description."),
      el("p", "muted small", `Goals: ${(p.goals || []).join("; ") || "None"} · Deadline: ${p.deadline_at || "None"}`),
      el("h4", "", "Milestones"),
    );
    for (const m of p.milestones || []) {
      const row = el("div", "pi-card-item");
      const head = el("div", "pi-card-head");
      head.append(el("span", "", m.title), badge(m.status, toneForStatus(m.status)));
      const btn = el("button", "note-action", m.status === "done" ? "Reopen" : "Mark done");
      btn.type = "button";
      btn.addEventListener("click", async () => {
        await request(`/api/v1/personal/milestones/${m.id}`, {
          method: "PATCH",
          body: JSON.stringify({ status: m.status === "done" ? "open" : "done" }),
        });
        await loadProjectsWorkspace();
      });
      row.append(head, btn);
      detail.append(row);
    }
    const msForm = el("form", "pi-row");
    const msInput = el("input", "");
    msInput.placeholder = "New milestone title";
    msInput.required = true;
    const msBtn = el("button", "button button-secondary", "Add milestone");
    msBtn.type = "submit";
    msForm.append(msInput, msBtn);
    msForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      await request(`/api/v1/personal/projects/${projectId}/milestones`, {
        method: "POST",
        body: JSON.stringify({ title: msInput.value }),
      });
      await loadProjectsWorkspace();
    });
    detail.append(msForm, el("h4", "", "Decisions & Linked Research"));
    for (const d of p.decisions || []) {
      detail.append(el("div", "pi-card-item", `Decision: ${d.title} — ${d.rationale}`));
    }
    for (const l of p.linked_knowledge || []) {
      detail.append(el("div", "pi-card-item", `Knowledge: ${l.title} (${l.reason})`));
    }
    const decForm = el("form", "pi-row");
    const decInput = el("input", "");
    decInput.placeholder = "Record decision title";
    decInput.required = true;
    const decBtn = el("button", "button button-secondary", "Log decision");
    decBtn.type = "submit";
    decForm.append(decInput, decBtn);
    decForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      await request(`/api/v1/personal/projects/${projectId}/decisions`, {
        method: "POST",
        body: JSON.stringify({ title: decInput.value }),
      });
      await loadProjectsWorkspace();
    });
    detail.append(decForm);
  }

  qs("#pi-project-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const p = await request("/api/v1/personal/projects", {
        method: "POST",
        body: JSON.stringify({
          name: qs("#pi-proj-name").value,
          description: qs("#pi-proj-desc").value,
          goals: qs("#pi-proj-goals").value.split(";").map((s) => s.trim()).filter(Boolean),
          priority: qs("#pi-proj-priority").value,
          stage: qs("#pi-proj-stage").value,
          deadline_at: qs("#pi-proj-deadline").value || null,
        }),
      });
      pState.selectedProjectId = p.id;
      e.target.reset();
      showToast("Project created.");
      await loadProjectsWorkspace();
    } catch (err) {
      showToast(err.message);
    }
  });

  // ==================================================================== Planner
  function renderPlannerProposalCard(p) {
    const card = el("div", "marda-proposal-card");
    const head = el("div", "pi-card-head");
    head.append(el("strong", "", p.summary || "Pending Schedule Proposal"), badge("Pending Approval", "warn"));
    card.append(head);

    const blocks = Array.isArray(p?.payload?.events) ? p.payload.events : [];
    if (blocks.length > 0) {
      const list = el("div", "marda-proposal-blocks");
      for (const b of blocks.slice(0, 5)) {
        const startTxt = String(b.starts_at || "").slice(0, 16).replace("T", " ");
        const endTxt = String(b.ends_at || "").slice(11, 16);
        list.append(el("div", "small", `• ${b.title || "Focus block"} (${startTxt}–${endTxt})`));
      }
      card.append(list);
    }

    const row = el("div", "pi-row");
    const appBtn = el("button", "button marda-btn-approve", "✓ Approve & Commit to Calendar");
    appBtn.type = "button";
    appBtn.addEventListener("click", async () => {
      appBtn.disabled = true;
      try {
        const body = p.content_hash ? JSON.stringify({ expected_content_hash: p.content_hash }) : undefined;
        const updated = await request(`/api/v1/personal/approvals/${p.id}/approve`, { method: "POST", body });
        showToast(`Committed to calendar (${updated.status}).`);
        const firstDate = blocks[0]?.starts_at ? String(blocks[0].starts_at).slice(0, 10) : "";
        if (firstDate && qs("#pi-plan-date")) qs("#pi-plan-date").value = firstDate;
        await loadApprovals();
        if (typeof window.mardaRefreshRelatedSections === "function") {
          await window.mardaRefreshRelatedSections(["planner", "calendar", "tasks", "overview"]);
        } else {
          await loadPlannerSection();
        }
      } catch (err) {
        appBtn.disabled = false;
        showToast(err.message);
      }
    });
    const denyBtn = el("button", "button marda-btn-deny", "✕ Deny");
    denyBtn.type = "button";
    denyBtn.addEventListener("click", async () => {
      denyBtn.disabled = true;
      try {
        await request(`/api/v1/personal/approvals/${p.id}/deny`, { method: "POST" });
        showToast("Schedule proposal denied.");
        await loadApprovals();
        await loadPlannerSection();
      } catch (err) {
        denyBtn.disabled = false;
        showToast(err.message);
      }
    });
    row.append(appBtn, denyBtn);
    card.append(row);
    return card;
  }

  async function renderPlannerPendingProposals() {
    const box = qs("#pi-planner-proposals");
    if (!box) return;
    box.replaceChildren();
    try {
      const pending = await request("/api/v1/personal/approvals?status=pending");
      const plannerItems = (pending || []).filter((r) =>
        ["plan.apply", "calendar.event.create", "task.update"].includes(String(r.action_type || "")),
      );
      if (plannerItems.length === 0) return;
      box.append(el("p", "eyebrow", `PENDING SCHEDULE PROPOSALS (${plannerItems.length})`));
      for (const p of plannerItems) {
        box.append(renderPlannerProposalCard(p));
      }
    } catch {
      // ignore
    }
  }

  async function loadPlannerSection() {
    try {
      const [overdue, projects] = await Promise.all([
        request("/api/v1/personal/planner/overdue"),
        request("/api/v1/personal/projects"),
      ]);
      const allocSel = qs("#pi-alloc-project");
      if (allocSel) {
        allocSel.replaceChildren();
        for (const p of projects) {
          const opt = el("option", "", p.name);
          opt.value = p.id;
          allocSel.append(opt);
        }
      }
      const ovBox = qs("#pi-planner-overdue");
      if (ovBox) {
        ovBox.replaceChildren();
        if (overdue.length === 0) ovBox.append(el("p", "muted small", "No overdue tasks."));
        for (const t of overdue) {
          ovBox.append(el("div", "pi-card-item marda-slot-due", `${t.title} (${t.priority}, ${t.days_overdue}d overdue)`));
        }
      }
      await Promise.all([renderPlannerPendingProposals(), renderPlannerView(), loadUpcomingAlarmStrip()]);
    } catch (err) {
      showToast(`Planner error: ${err.message}`);
    }
  }

  async function renderPlannerView() {
    const out = qs("#pi-planner-view");
    if (!out) return;
    out.replaceChildren();
    if (pState.plannerView === "daily") {
      const dateVal = qs("#pi-plan-date")?.value?.trim() || "";
      const suffix = dateVal ? `?date=${encodeURIComponent(dateVal)}` : "";
      const d = await request(`/api/v1/personal/planner/daily${suffix}`);
      out.append(el("h3", "marda-planner-date-heading", `Daily Plan — ${d.date} (${d.timezone})`));
      const kpis = el("div", "marda-planner-kpis");
      const addKpi = (cls, val, lbl) => {
        const tile = el("div", `marda-planner-kpi ${cls}`);
        tile.append(el("strong", "marda-kpi-val", String(val)), el("span", "marda-kpi-lbl", lbl));
        kpis.append(tile);
      };
      addKpi("kpi-events", d.events.length, "Events");
      addKpi("kpi-tasks", d.tasks_due.length, "Due Tasks");
      addKpi("kpi-free", d.free_slots.length, "Free Slots");
      out.append(kpis);
      for (const s of d.free_slots) {
        out.append(el("div", "pi-card-item marda-slot-free", `Free slot: ${s.start.slice(11, 16)}–${s.end.slice(11, 16)} (${s.minutes} min)`));
      }
      for (const ev of d.events) {
        out.append(el("div", "pi-card-item marda-slot-event", `Committed: ${ev.title} (${ev.starts_at.slice(11, 16)}–${ev.ends_at.slice(11, 16)})`));
      }
      for (const t of d.tasks_due) {
        out.append(el("div", "pi-card-item marda-slot-due", `Task due: ${t.title} [${t.priority}]`));
      }
      if (!d.free_slots.length && !d.events.length && !d.tasks_due.length) {
        out.append(el("div", "marda-empty-state", "No events, due tasks, or free slots found for this date."));
      }
    } else if (pState.plannerView === "weekly") {
      const w = await request("/api/v1/personal/planner/weekly");
      out.append(el("h3", "", `Week starting ${w.week_start} (${w.timezone})`));
      for (const day of w.days) {
        out.append(el("div", "pi-card-item", `${day.date}: ${day.events.length} event(s), ${day.tasks_due.length} due, ${day.free_slots.length} free slot(s)`));
      }
    } else {
      const now = new Date();
      const m = await request(`/api/v1/personal/planner/monthly?year=${now.getFullYear()}&month=${now.getMonth() + 1}`);
      out.append(el("h3", "", `Month ${m.year}-${String(m.month).padStart(2, "0")}`));
      out.append(el("p", "small", `${m.events.length} scheduled event(s) · ${m.tasks.length} task deadline(s)`));
      for (const ev of m.events) {
        out.append(el("div", "pi-card-item marda-slot-event", `${ev.starts_at.slice(0, 10)}: ${ev.title}`));
      }
    }
  }

  qs("#pi-plan-date")?.addEventListener("change", async () => {
    document.querySelectorAll("[data-pi-planner-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.piPlannerTab === "daily");
    });
    pState.plannerView = "daily";
    await renderPlannerView();
  });

  document.querySelectorAll("[data-pi-planner-tab]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      document.querySelectorAll("[data-pi-planner-tab]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      pState.plannerView = btn.dataset.piPlannerTab || "daily";
      await renderPlannerView();
    });
  });

  qs("#pi-plan-day-btn")?.addEventListener("click", async () => {
    const res = await request("/api/v1/personal/planner/plan-day", {
      method: "POST",
      body: JSON.stringify({ date: qs("#pi-plan-date")?.value || null }),
    });
    showToast(res.proposal ? "Schedule proposal created — approve below to commit." : res.rationale);
    await loadApprovals();
    await loadPlannerSection();
  });

  qs("#pi-alloc-btn")?.addEventListener("click", async () => {
    const pid = qs("#pi-alloc-project")?.value;
    if (!pid) return;
    const res = await request("/api/v1/personal/planner/allocate", {
      method: "POST",
      body: JSON.stringify({ project_id: pid, hours: Number(qs("#pi-alloc-hours")?.value || 3) }),
    });
    showToast(res.proposal ? "Project allocation proposal ready below — approve to commit." : res.rationale);
    await loadApprovals();
    await loadPlannerSection();
  });

  // ================================================== External Calendar Sync
  async function loadCalendarSyncCard() {
    const box = qs("#pi-cal-sync-status");
    if (!box) return;
    try {
      const st = await request("/api/v1/personal/calendar/sync/status");
      box.replaceChildren();
      box.append(
        el("div", "pi-row", ""),
      );
      box.firstChild.append(el("strong", "", "Google Calendar:"), badge(st.status, toneForStatus(st.status)));
      if (st.account_label) box.append(el("div", "muted small", `Calendar: ${st.account_label} · Last sync: ${st.last_sync_at || "never"}`));
      if (st.last_error) box.append(el("div", "small", st.last_error));
    } catch {
      // ignore
    }
  }

  qs("#pi-cal-connect-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/personal/calendar/sync/connect", {
        method: "POST",
        body: JSON.stringify({ access_token: qs("#pi-cal-token").value }),
      });
      qs("#pi-cal-token").value = "";
      showToast("Google Calendar authenticated.");
      await loadCalendarSyncCard();
    } catch (err) {
      showToast(err.message);
      await loadCalendarSyncCard();
    }
  });

  qs("#pi-cal-pull-btn")?.addEventListener("click", async () => {
    try {
      const r = await request("/api/v1/personal/calendar/sync/pull", { method: "POST" });
      showToast(`Calendar sync: ${r.created} new, ${r.updated} updated.`);
      await loadCalendarSyncCard();
    } catch (err) {
      showToast(err.message);
      await loadCalendarSyncCard();
    }
  });

  // ============================================================== Notifications
  function renderNotificationCard(n) {
    const card = el("div", "pi-card-item");
    const head = el("div", "pi-card-head");
    const sevLabel = n.severity || n.priority;
    head.append(
      el("strong", "", n.title),
      badge(`${sevLabel} · ${n.category || "other"} · ${n.source_app || n.source}`, toneForStatus(n.priority === "urgent" ? "failed" : n.priority)),
    );
    card.append(head);
    if (n.body) card.append(el("p", "small", n.body));
    if (n.ai_summary && n.ai_summary !== n.body) {
      card.append(el("div", "muted small", `Summary: ${n.ai_summary}`));
    }
    if (n.recommendation) card.append(el("div", "muted small", `Suggested: ${n.recommendation}`));
    card.append(el("div", "muted small", `Received: ${n.received_at || n.created_at}${n.requires_response ? " · Needs response" : ""}${n.is_archived ? " · Archived" : ""}`));

    const actions = el("div", "pi-row");
    if (!n.is_read) {
      const readBtn = el("button", "note-action", "Mark read");
      readBtn.type = "button";
      readBtn.addEventListener("click", async () => {
        await request(`/api/v1/personal/notifications/${encodeURIComponent(n.id)}/read`, { method: "POST" });
        await loadNotificationsSection();
      });
      actions.append(readBtn);
    }
    if (!n.is_archived) {
      const archBtn = el("button", "note-action", "Archive");
      archBtn.type = "button";
      archBtn.addEventListener("click", async () => {
        await request(`/api/v1/personal/notifications/${encodeURIComponent(n.id)}/archive`, { method: "POST" });
        await loadNotificationsSection();
      });
      actions.append(archBtn);
    }
    const dismBtn = el("button", "note-action", "Dismiss");
    dismBtn.type = "button";
    dismBtn.addEventListener("click", async () => {
      await request(`/api/v1/personal/notifications/${encodeURIComponent(n.id)}/dismiss`, { method: "POST" });
      await loadNotificationsSection();
    });
    const taskBtn = el("button", "note-action", "Create Task");
    taskBtn.type = "button";
    taskBtn.addEventListener("click", async () => {
      const res = await request(`/api/v1/personal/notifications/${encodeURIComponent(n.id)}/create-task`, { method: "POST" });
      showToast(`Task created: ${res.task.title}`);
      await loadNotificationsSection();
    });
    const remBtn = el("button", "note-action", "Set Reminder");
    remBtn.type = "button";
    remBtn.addEventListener("click", async () => {
      await request(`/api/v1/personal/notifications/${encodeURIComponent(n.id)}/propose-reminder`, { method: "POST" });
      showToast("Reminder proposal queued in Automation.");
      await loadApprovals();
    });
    actions.append(dismBtn, taskBtn, remBtn);
    card.append(actions);
    return card;
  }

  async function loadNotificationsSection(refreshListener = false) {
    try {
      const params = new URLSearchParams();
      if (pState.notifFilter) params.set("source", pState.notifFilter);
      const qSearch = qs("#pi-nf-search")?.value.trim();
      const qApp = qs("#pi-nf-app")?.value.trim();
      const qCat = qs("#pi-nf-cat")?.value;
      const qPrio = qs("#pi-nf-prio")?.value;
      if (qSearch) params.set("search", qSearch);
      if (qApp) params.set("source_app", qApp);
      if (qCat) params.set("category", qCat);
      if (qPrio) params.set("priority", qPrio);
      if (qs("#pi-nf-unread")?.checked) params.set("unread_only", "true");
      if (qs("#pi-nf-reply")?.checked) params.set("requires_response", "true");
      if (qs("#pi-nf-archived")?.checked) params.set("include_archived", "true");

      const [items, summary, listener, rules] = await Promise.all([
        request(`/api/v1/personal/notifications?${params}`),
        request("/api/v1/personal/notifications/summary"),
        request(`/api/v1/personal/notifications/listener/status${refreshListener ? "?refresh=true" : ""}`),
        request("/api/v1/personal/notifications/rules"),
      ]);

      const stBox = qs("#pi-notif-listener-status");
      if (stBox) {
        const tone = listener.access_status === "Allowed" && listener.enabled ? "ok" : "warn";
        stBox.replaceChildren(
          el("div", "pi-card-head"),
          el("div", "muted small", `Acquired total: ${listener.acquired_total} · Last poll: ${listener.last_poll_at || "never"}${listener.last_error ? " · " + listener.last_error : ""}`),
        );
        stBox.firstChild.append(
          el("strong", "", `WinRT UserNotificationListener: ${listener.access_status}`),
          badge(listener.enabled ? "Active" : "Paused", tone),
        );
        const tBtn = qs("#pi-notif-toggle-win");
        if (tBtn) {
          tBtn.textContent = listener.enabled ? "Pause Listener" : "Resume Listener";
          tBtn.dataset.enabled = String(Boolean(listener.enabled));
        }
      }

      const rBox = qs("#pi-notif-rules-list");
      if (rBox) {
        rBox.replaceChildren();
        for (const r of rules) {
          const rc = el("div", "pi-card-item");
          rc.append(el("span", "small", `${r.app_pattern} · cat=${r.default_category || "auto"} · prio=${r.priority_override || "auto"}${r.muted ? " [MUTED]" : ""}${r.auto_archive ? " [AUTO-ARCHIVE]" : ""}`));
          const del = el("button", "note-action", "Delete");
          del.type = "button";
          del.addEventListener("click", async () => {
            await request(`/api/v1/personal/notifications/rules/${r.id}`, { method: "DELETE" });
            await loadNotificationsSection(false);
          });
          rc.append(del);
          rBox.append(rc);
        }
      }

      const sumBox = qs("#pi-notif-summary");
      if (sumBox) {
        sumBox.replaceChildren(el("div", "pi-card-item", summary.summary_text));
      }

      const list = qs("#pi-notifications-list");
      if (!list) return;
      list.replaceChildren();
      if (items.length === 0) {
        list.append(el("p", "muted small", "No matching notifications."));
        return;
      }

      if (qs("#pi-nf-group")?.checked) {
        const grouped = new Map();
        for (const n of items) {
          const app = n.source_app || n.source || "MARDA";
          if (!grouped.has(app)) grouped.set(app, []);
          grouped.get(app).push(n);
        }
        for (const [app, groupItems] of grouped.entries()) {
          list.append(el("h3", "small", `${app} (${groupItems.length})`));
          for (const n of groupItems) list.append(renderNotificationCard(n));
        }
      } else {
        for (const n of items) list.append(renderNotificationCard(n));
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  qs("#pi-notif-sync-win")?.addEventListener("click", async () => {
    const res = await request("/api/v1/personal/notifications/listener/sync", { method: "POST" });
    showToast(`Windows sync (${res.status}): ${res.acquired} new, ${res.skipped_duplicates} duplicate(s).`);
    await loadNotificationsSection(false);
  });

  qs("#pi-notif-req-access")?.addEventListener("click", async () => {
    const res = await request("/api/v1/personal/notifications/listener/request-access", { method: "POST" });
    showToast(`Windows notification access status: ${res.access_status}`);
    await loadNotificationsSection(false);
  });

  qs("#pi-notif-toggle-win")?.addEventListener("click", async (e) => {
    const currentlyEnabled = e.currentTarget.dataset.enabled !== "false";
    await request("/api/v1/personal/notifications/listener/toggle", {
      method: "POST",
      body: JSON.stringify({ enabled: !currentlyEnabled }),
    });
    await loadNotificationsSection(false);
  });

  qs("#pi-notif-rule-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await request("/api/v1/personal/notifications/rules", {
      method: "PUT",
      body: JSON.stringify({
        app_pattern: qs("#pi-nr-app").value,
        default_category: qs("#pi-nr-cat").value,
        priority_override: qs("#pi-nr-prio").value,
        muted: Boolean(qs("#pi-nr-muted")?.checked),
        auto_archive: Boolean(qs("#pi-nr-auto-archive")?.checked),
      }),
    });
    e.target.reset();
    showToast("Notification app rule saved.");
    await loadNotificationsSection(false);
  });

  qs("#pi-nf-apply")?.addEventListener("click", () => loadNotificationsSection(false));

  qs("#pi-desktop-notif-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const res = await request("/api/v1/personal/notifications/desktop", {
      method: "POST",
      body: JSON.stringify({
        app_name: qs("#pi-dn-app").value,
        title: qs("#pi-dn-title").value,
        body: qs("#pi-dn-body").value,
        propose_reminder: true,
      }),
    });
    e.target.reset();
    showToast(`Classified as ${res.notification.priority}.${res.proposal ? " Reminder proposal queued for approval." : ""}`);
    await loadNotificationsSection(false);
    await loadApprovals();
  });

  qs("#pi-notif-read-all")?.addEventListener("click", async () => {
    await request("/api/v1/personal/notifications/read-all", { method: "POST" });
    await loadNotificationsSection(false);
  });

  qs("#pi-notif-clear-read")?.addEventListener("click", async () => {
    if (!window.confirm("Clear all read and dismissed notifications?")) return;
    const res = await request("/api/v1/personal/notifications/clear?read_only=true", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} read notification(s).`);
    await loadNotificationsSection(false);
  });

  qs("#pi-notif-clear-all")?.addEventListener("click", async () => {
    if (!window.confirm("Delete ALL notification history (including unread)?")) return;
    const res = await request("/api/v1/personal/notifications/clear?read_only=false", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} notification(s).`);
    await loadNotificationsSection(false);
  });

  qs("#notif-clear-read")?.addEventListener("click", async () => {
    const res = await request("/api/v1/personal/notifications/clear?read_only=true", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} read notification(s).`);
    await loadNotificationsSection(false);
  });

  qs("#pi-approvals-clear-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Clear past approvals and permission audit log? Pending approvals will be kept.")) return;
    const res = await request("/api/v1/personal/approvals/clear-history?include_audit=true", { method: "POST" });
    showToast(`Cleared ${res?.cleared_requests || 0} past approval(s) and ${res?.cleared_audit || 0} audit entry(ies).`);
    await loadApprovals();
  });

  qs("#topbar-approvals-badge")?.addEventListener("click", () => {
    if (typeof window.showMardaSection === "function") window.showMardaSection("automation");
  });

  // =================================================== Approvals & Routines
  function syncGlobalPendingUI(reqs) {
    const pending = (reqs || []).filter((r) => r.status === "pending");
    const pill = qs("#topbar-approvals-badge");
    if (pill) {
      pill.hidden = pending.length === 0;
      pill.textContent = `${pending.length} Pending`;
    }
    const bar = qs("#marda-copilot-pending-bar");
    if (bar) {
      bar.replaceChildren();
      bar.hidden = pending.length === 0;
      if (pending.length > 0) {
        const latest = pending[0];
        const info = el("span", "small", `${pending.length} pending action: ${latest.summary || latest.action_type}`);
        const acts = el("div", "pi-row");
        const okBtn = el("button", "button marda-btn-approve marda-btn-xs", "✓ Approve Latest");
        okBtn.type = "button";
        okBtn.addEventListener("click", async () => {
          okBtn.disabled = true;
          try {
            const body = latest.content_hash ? JSON.stringify({ expected_content_hash: latest.content_hash }) : undefined;
            const upd = await request(`/api/v1/personal/approvals/${latest.id}/approve`, { method: "POST", body });
            showToast(`Committed (${upd.status}).`);
            await loadApprovals();
            if (typeof window.mardaRefreshRelatedSections === "function") {
              await window.mardaRefreshRelatedSections(["planner", "calendar", "tasks", "reminders", "projects", "automation", "overview"]);
            }
          } catch (err) {
            okBtn.disabled = false;
            showToast(err.message);
          }
        });
        const viewBtn = el("button", "button button-secondary marda-btn-xs", "Review All");
        viewBtn.type = "button";
        viewBtn.addEventListener("click", () => {
          if (typeof window.showMardaSection === "function") window.showMardaSection("automation");
        });
        acts.append(okBtn, viewBtn);
        bar.append(info, acts);
      }
    }
  }

  async function loadApprovals() {
    try {
      const [reqs, audit] = await Promise.all([
        request("/api/v1/personal/approvals"),
        request("/api/v1/personal/approvals/audit"),
      ]);
      syncGlobalPendingUI(reqs);
      const box = qs("#pi-approvals-list");
      if (box) {
        box.replaceChildren();
        if (reqs.length === 0) box.append(el("p", "muted small", "No approval requests yet."));
        for (const r of reqs) {
          const card = el("div", "pi-card-item");
          const head = el("div", "pi-card-head");
          head.append(el("strong", "", r.summary), badge(`${r.status} · ${r.risk || "medium"} · ${r.action_type}`, toneForStatus(r.status)));
          card.append(head);
          if (r.preview?.account_or_recipient || r.hard_limit_triggered) {
            card.append(
              el(
                "div",
                "muted small",
                `${r.hard_limit_triggered ? "Hard limit: " + (r.hard_limit_rule || "mandatory") + " · " : ""}Target: ${r.preview?.target_platform_or_app || r.action_type} · Account/Recipient: ${r.preview?.account_or_recipient || "local"}`,
              ),
            );
          }
          if (r.result?.error) card.append(el("p", "small", `Error: ${r.result.error}`));
          if (r.status === "pending") {
            const row = el("div", "pi-row");
            for (const [label, op] of [["Approve & Execute", "approve"], ["Deny", "deny"], ["Revoke", "revoke"]]) {
              const btn = el("button", "note-action", label);
              btn.type = "button";
              btn.addEventListener("click", async () => {
                const body = op === "approve" && r.content_hash ? JSON.stringify({ expected_content_hash: r.content_hash }) : undefined;
                const updated = await request(`/api/v1/personal/approvals/${r.id}/${op}`, { method: "POST", body });
                showToast(`Request ${updated.status}.`);
                await loadApprovals();
              });
              row.append(btn);
            }
            card.append(row);
          }
          box.append(card);
        }
      }
      const auditBox = qs("#pi-approvals-audit");
      if (auditBox) {
        auditBox.replaceChildren();
        for (const a of audit.slice(0, 20)) {
          auditBox.append(el("div", "muted small", `${a.created_at} · ${a.event} · ${a.detail}`));
        }
      }
    } catch {
      // ignore
    }
  }

  async function loadRoutines() {
    const box = qs("#pi-routines-list");
    if (!box) return;
    const [routines, schedHist] = await Promise.all([
      request("/api/v1/personal/routines"),
      request("/api/v1/personal/scheduler/history?limit=15").catch(() => []),
    ]);
    box.replaceChildren();
    for (const r of routines) {
      const card = el("div", "pi-card-item");
      const head = el("div", "pi-card-head");
      head.append(el("strong", "", r.name), badge(r.enabled ? "enabled" : "disabled", r.enabled ? "ok" : "warn"));
      card.append(head, el("div", "muted small", `Kind: ${r.kind} · Time: ${r.time_of_day}${r.cron_expr ? " · Cron: " + r.cron_expr : ""} · Policy: ${r.misfire_policy || "skip"} · Next: ${r.next_run_at || "n/a"}`));
      const controls = el("div", "pi-row");
      const timeInp = el("input", "");
      timeInp.type = "time";
      timeInp.value = r.time_of_day;
      const saveBtn = el("button", "note-action", "Save schedule");
      saveBtn.type = "button";
      saveBtn.addEventListener("click", async () => {
        await request(`/api/v1/personal/routines/${r.id}`, {
          method: "PATCH",
          body: JSON.stringify({ time_of_day: timeInp.value }),
        });
        showToast("Routine schedule updated.");
        await loadRoutines();
      });
      const toggleBtn = el("button", "note-action", r.enabled ? "Disable" : "Enable");
      toggleBtn.type = "button";
      toggleBtn.addEventListener("click", async () => {
        await request(`/api/v1/personal/routines/${r.id}`, {
          method: "PATCH",
          body: JSON.stringify({ enabled: !r.enabled }),
        });
        await loadRoutines();
      });
      const runBtn = el("button", "note-action", "Run now");
      runBtn.type = "button";
      runBtn.addEventListener("click", async () => {
        const res = await request(`/api/v1/personal/routines/${r.id}/run`, { method: "POST" });
        showToast(`${r.name} completed.`);
        const outBox = qs("#pi-routine-output");
        if (outBox) outBox.textContent = JSON.stringify(res.output, null, 2);
        await loadRoutines();
      });
      controls.append(timeInp, saveBtn, toggleBtn, runBtn);
      card.append(controls);
      box.append(card);
    }
    const histBox = qs("#pi-scheduler-history");
    if (histBox) {
      histBox.replaceChildren();
      if (!schedHist || schedHist.length === 0) {
        histBox.append(el("p", "muted small", "No scheduler history recorded yet."));
      }
      for (const h of (schedHist || []).slice(0, 12)) {
        histBox.append(el("div", "muted small", `${h.started_at} · ${h.job_name} · ${h.status} · processed ${h.processed_count}${h.detail ? " · " + h.detail : ""}${h.error ? " · err: " + h.error : ""}`));
      }
    }
  }

  // ============================================================ Chrome & Voice
  function renderScreenshotList(shots) {
    const box = qs("#pi-screenshot-preview");
    if (!box) return;
    box.replaceChildren();
    if (!shots || shots.length === 0) {
      box.append(el("p", "muted small", "No screenshots captured yet."));
      return;
    }
    const latest = shots[0];
    const img = document.createElement("img");
    img.className = "pi-media-img";
    img.src = latest.url;
    img.alt = latest.filename;
    box.append(
      el("div", "small", `${latest.filename} (${fmtBytes(latest.size_bytes)})`),
      img,
    );
  }

  async function loadDesktopSection() {
    const [st, winData, sysInfo, shots, sessInfo] = await Promise.all([
      request("/api/v1/personal/desktop/status"),
      request("/api/v1/personal/desktop/windows").catch((err) => ({ _error: err.message, windows: [] })),
      request("/api/v1/personal/desktop/system"),
      request("/api/v1/personal/desktop/screenshots?limit=5"),
      request("/api/v1/personal/desktop/session").catch(() => null),
    ]);

    const sysBox = qs("#pi-desktop-sys");
    if (sysBox) {
      const nodes = [];
      if (sessInfo) {
        const ctrl = el("div", "pi-card-item");
        const head = el("div", "pi-card-head");
        const connected = Boolean(sessInfo.controller_connected);
        const backend = sessInfo.backend || {};
        const bridge = sessInfo.bridge || {};
        const winCount = Array.isArray(winData?.windows) ? winData.windows.length : 0;
        const statusLabel = connected
          ? (sessInfo.effective_mode === "interactive_bridge"
            ? `Connected via Bridge (${bridge.bridge_desktop || "Default"}, Session ${bridge.bridge_session_id ?? backend.active_console_session_id ?? "?"})`
            : `Connected (${backend.thread_desktop || "Default"}, Session ${backend.session_id ?? "?"})`)
          : "Not Connected to Active Desktop Session";
        head.append(
          el("strong", "", "Interactive Desktop Controller"),
          badge(statusLabel, connected ? "connected" : "error"),
        );
        ctrl.append(head);
        const bridgeLine = bridge.connected
          ? `Bridge PID ${bridge.bridge_pid} (Session ${bridge.bridge_session_id ?? "?"}, '${bridge.bridge_desktop || "?"}', Heartbeat ${bridge.heartbeat_ok ? "OK" : "DOWN"}${bridge.latency_ms != null ? ` ${bridge.latency_ms}ms` : ""})`
          : `Bridge: Disconnected (${bridge.error || "not running"})`;
        const ctrlParts = [
          sessInfo.message || "",
          `Backend PID ${backend.pid ?? "?"} (Session ${backend.session_id ?? "?"}, '${backend.thread_desktop || "?"}')`,
          bridgeLine,
          `Active Console: Session ${backend.active_console_session_id ?? "?"} ('${backend.active_input_desktop || "?"}')`,
          `Visible Windows: ${winCount}`,
        ].filter(Boolean);
        ctrl.append(el("div", "muted small", ctrlParts.join(" · ")));
        nodes.push(ctrl);
      }
      nodes.push(
        el(
          "div",
          "pi-card-item",
          `RAM load: ${sysInfo.memory_load_pct}% (${sysInfo.memory_avail_gb}/${sysInfo.memory_total_gb} GB free) · Disk free: ${sysInfo.disk_free_gb} GB · Audio I/O: ${sysInfo.wave_in_count} in / ${sysInfo.wave_out_count} out`,
        ),
      );
      sysBox.replaceChildren(...nodes);
    }

    const wBox = qs("#pi-desktop-windows");
    if (wBox) {
      wBox.replaceChildren();
      const wins = winData.windows || [];
      if (winData._error) {
        wBox.append(el("p", "muted small", winData._error));
      } else if (wins.length === 0) {
        wBox.append(el("p", "muted small", "No visible windows reported in this session. Launch Chrome or Notepad above to verify."));
      }
      for (const w of wins.slice(0, 12)) {
        const card = el("div", "pi-card-item");
        const head = el("div", "pi-card-head");
        const badgeRow = el("div", "pi-row");
        badgeRow.append(
          badge(w.is_marda ? "MARDA UI" : "External App", w.is_marda ? "warn" : "connected"),
          badge(w.minimized ? "minimized" : (w.foreground ? "active" : "open")),
        );
        head.append(el("strong", "", `${w.process || "app"}: ${w.title}`), badgeRow);
        card.append(head);
        card.append(el("div", "muted small", `PID ${w.pid || "?"} · HWND ${w.hwnd || "?"}${w.executable ? ` · ${w.executable}` : ""}`));
        const row = el("div", "pi-row");
        const targetArg = w.is_marda ? "marda" : w.title;
        for (const [label, action] of [["Focus", "focus"], ["Minimize", "minimize"], ["Restore", "restore"]]) {
          const btn = el("button", "note-action", label);
          btn.type = "button";
          btn.addEventListener("click", async () => {
            await request("/api/v1/personal/desktop/action", {
              method: "POST",
              body: JSON.stringify({ action, target: targetArg }),
            });
            await loadDesktopSection();
          });
          row.append(btn);
        }
        const shotBtn = el("button", "note-action", "Capture Window");
        shotBtn.type = "button";
        shotBtn.addEventListener("click", async () => {
          try {
            const shot = await request("/api/v1/personal/desktop/screenshot", {
              method: "POST",
              body: JSON.stringify({ window_target: w.title }),
            });
            renderScreenshotList([shot]);
            showToast(`Captured ${shot.filename}`);
          } catch (err) {
            showToast(err.message);
          }
        });
        row.append(shotBtn);
        if (!w.is_marda) {
          const closeBtn = el("button", "note-action", "Close");
          closeBtn.type = "button";
          closeBtn.addEventListener("click", async () => {
            try {
              const r = await request("/api/v1/personal/desktop/action", {
                method: "POST",
                body: JSON.stringify({ action: "close_now", target: w.title }),
              });
              showToast(r.verified ? `Closed ${w.title}.` : (r.error || `Could not verify close for ${w.title}.`));
              await loadDesktopSection();
            } catch (err) {
              showToast(err.message);
            }
          });
          row.append(closeBtn);
        }
        card.append(row);
        wBox.append(card);
      }
    }

    renderScreenshotList(shots);

    const cBox = qs("#pi-chrome-status");
    if (cBox) {
      cBox.replaceChildren();
      cBox.append(badge(st.chrome.connected ? "Connected" : "Disconnected", toneForStatus(st.chrome.connected ? "connected" : "warn")));
      cBox.append(el("p", "small", st.chrome.connected ? `${st.chrome.tabs.length} open tab(s) detected.` : st.chrome.error));
      for (const tab of st.chrome.tabs || []) {
        cBox.append(el("div", "pi-card-item", `${tab.title || "(no title)"} — ${tab.url}`));
      }
    }

    await loadBluetoothSection(false);
  }

  function renderBluetoothState(bt) {
    const stBox = qs("#pi-bluetooth-status");
    const devBox = qs("#pi-bluetooth-devices");
    if (!stBox || !devBox) return;

    stBox.replaceChildren();
    devBox.replaceChildren();

    if (bt && bt._error) {
      stBox.append(badge("Unavailable", "error"));
      stBox.append(el("p", "muted small", bt._error));
      return;
    }

    const radio = (bt && bt.radio) || {};
    const devices = (bt && bt.devices) || [];
    const enabled = Boolean(radio.enabled);
    const label = radio.available
      ? `Radio: ${String(radio.state || "unknown").toUpperCase()} (${radio.radio_name || "Bluetooth"})`
      : "Bluetooth Adapter Unavailable";
    const statusRow = el("div", "pi-row");
    statusRow.append(
      badge(label, enabled ? "connected" : "warn"),
      el("span", "muted small", `${bt?.paired_count || 0} paired · ${bt?.connected_count || 0} connected${bt?.scanned ? " · Scan complete" : ""}`),
    );
    stBox.append(statusRow);

    if (devices.length === 0) {
      devBox.append(el("p", "muted small", "No Bluetooth devices reported yet. Click Scan Nearby to discover nearby devices."));
      return;
    }

    for (const d of devices) {
      const card = el("div", "pi-card-item");
      const head = el("div", "pi-card-head");
      const badges = el("div", "pi-row");
      badges.append(
        badge(d.connected ? "Connected" : (d.paired ? "Paired" : "Available"), d.connected ? "connected" : (d.paired ? "warn" : "neutral")),
        badge(String(d.protocol || "classic").toUpperCase()),
      );
      head.append(el("strong", "", d.name || d.address || "Unknown Device"), badges);
      card.append(head);
      card.append(el("div", "muted small", `MAC ${d.address || "unknown"}${d.can_pair && !d.paired ? " · Ready to pair" : ""}`));

      const row = el("div", "pi-row");
      const target = d.id || d.address || d.name;
      const runBtAction = async (action, labelText) => {
        try {
          const r = await request("/api/v1/personal/desktop/bluetooth/action", {
            method: "POST",
            body: JSON.stringify({ action, device: target }),
          });
          if (r.verified) {
            showToast(`${labelText} succeeded for ${d.name || d.address}.`);
          } else {
            showToast(r.error || `${labelText} could not be verified.`);
          }
          await loadBluetoothSection(false);
        } catch (err) {
          showToast(err.message);
        }
      };

      if (!d.paired) {
        const pairBtn = el("button", "note-action", "Pair");
        pairBtn.type = "button";
        pairBtn.addEventListener("click", () => runBtAction("pair", "Pair"));
        row.append(pairBtn);
      } else {
        const connBtn = el("button", "note-action", d.connected ? "Disconnect" : "Connect");
        connBtn.type = "button";
        connBtn.addEventListener("click", () => runBtAction(d.connected ? "disconnect" : "connect", d.connected ? "Disconnect" : "Connect"));
        const unpairBtn = el("button", "note-action", "Unpair");
        unpairBtn.type = "button";
        unpairBtn.addEventListener("click", () => runBtAction("unpair", "Unpair"));
        row.append(connBtn, unpairBtn);
      }
      card.append(row);
      devBox.append(card);
    }
  }

  async function loadBluetoothSection(scan = false) {
    const bt = await request(`/api/v1/personal/desktop/bluetooth${scan ? "?scan=true" : ""}`).catch((err) => ({ _error: err.message }));
    renderBluetoothState(bt);
  }

  const triggerBtQuickAction = async (action, verb) => {
    try {
      const r = await request("/api/v1/personal/desktop/bluetooth/action", {
        method: "POST",
        body: JSON.stringify({ action }),
      });
      if (action === "scan") {
        renderBluetoothState(r);
        showToast(`Bluetooth scan found ${(r.devices || []).length} device(s).`);
      } else {
        showToast(r.verified ? `Bluetooth ${verb} verified.` : (r.error || `Bluetooth ${verb} did not verify.`));
        await loadBluetoothSection(false);
      }
    } catch (err) {
      showToast(err.message);
    }
  };

  qs("#pi-win-open-bluetooth")?.addEventListener("click", () => triggerBtQuickAction("open_settings", "settings open"));
  qs("#pi-bt-on")?.addEventListener("click", () => triggerBtQuickAction("turn_on", "turn on"));
  qs("#pi-bt-off")?.addEventListener("click", () => triggerBtQuickAction("turn_off", "turn off"));
  qs("#pi-bt-open")?.addEventListener("click", () => triggerBtQuickAction("open_settings", "settings open"));
  qs("#pi-bt-scan")?.addEventListener("click", () => triggerBtQuickAction("scan", "scan"));

  qs("#pi-win-open-chrome")?.addEventListener("click", async () => {
    try {
      const r = await request("/api/v1/personal/desktop/chrome/launch", { method: "POST" });
      showToast(`Chrome launched (pid ${r.pid}).`);
      await loadDesktopSection();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-win-open-notepad")?.addEventListener("click", async () => {
    try {
      const r = await request("/api/v1/personal/desktop/action", {
        method: "POST",
        body: JSON.stringify({ action: "open_app", target: "notepad" }),
      });
      showToast(`Notepad verified (${r.launch_state || "open"}, pid ${r.pid}).`);
      await loadDesktopSection();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-win-open-explorer")?.addEventListener("click", async () => {
    try {
      const r = await request("/api/v1/personal/desktop/action", {
        method: "POST",
        body: JSON.stringify({ action: "open_app", target: "explorer" }),
      });
      showToast(`File Explorer verified (${r.launch_state || "open"}, pid ${r.pid}).`);
      await loadDesktopSection();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-win-refresh")?.addEventListener("click", () => loadDesktopSection());

  qs("#pi-win-close-all")?.addEventListener("click", async () => {
    try {
      const r = await request("/api/v1/personal/desktop/action", {
        method: "POST",
        body: JSON.stringify({ action: "close_all", target: "all" }),
      });
      showToast(r.verified ? `Closed ${r.closed_windows || 0} external window(s).` : (r.error || "Some windows remained open."));
      await loadDesktopSection();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-win-screenshot")?.addEventListener("click", async () => {
    try {
      const shot = await request("/api/v1/personal/desktop/screenshot", {
        method: "POST",
        body: JSON.stringify({}),
      });
      renderScreenshotList([shot]);
      showToast(`Captured ${shot.filename} (${shot.method}).`);
    } catch (err) {
      const box = qs("#pi-screenshot-preview");
      if (box) {
        box.replaceChildren(
          el("div", "pi-card-item", `Screenshot could not be captured: ${err.message}`),
        );
      }
      showToast(err.message);
    }
  });

  qs("#pi-file-search-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = qs("#pi-file-query").value;
    const hits = await request(`/api/v1/personal/desktop/files/search?query=${encodeURIComponent(q)}`);
    const box = qs("#pi-file-results");
    if (!box) return;
    box.replaceChildren();
    if (hits.length === 0) box.append(el("p", "muted small", "No matching files or folders."));
    for (const h of hits.slice(0, 10)) {
      const card = el("div", "pi-card-item");
      card.append(el("strong", "", `${h.name} [${h.kind}]`), el("div", "muted small", h.path));
      const openBtn = el("button", "note-action", "Open");
      openBtn.type = "button";
      openBtn.addEventListener("click", async () => {
        await request("/api/v1/personal/desktop/action", {
          method: "POST",
          body: JSON.stringify({ action: "open_folder", target: h.path }),
        });
        showToast("Opened in Windows Explorer.");
      });
      card.append(openBtn);
      box.append(card);
    }
  });

  qs("#pi-chrome-search-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const q = qs("#pi-chrome-search-q").value;
      await request("/api/v1/personal/desktop/chrome/search", {
        method: "POST",
        body: JSON.stringify({ query: q }),
      });
      showToast(`Opened Google search for '${q}'.`);
      await loadDesktopSection();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-chrome-back")?.addEventListener("click", async () => {
    try {
      const r = await request("/api/v1/personal/desktop/chrome/navigate", {
        method: "POST",
        body: JSON.stringify({ direction: "back" }),
      });
      showToast(r.verified ? `Chrome navigated back to ${r.title || r.url}` : (r.error || "Back navigation failed."));
      await loadDesktopSection();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-chrome-forward")?.addEventListener("click", async () => {
    try {
      const r = await request("/api/v1/personal/desktop/chrome/navigate", {
        method: "POST",
        body: JSON.stringify({ direction: "forward" }),
      });
      showToast(r.verified ? `Chrome navigated forward to ${r.title || r.url}` : (r.error || "Forward navigation failed."));
      await loadDesktopSection();
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-chrome-read-page")?.addEventListener("click", async () => {
    const page = await request("/api/v1/personal/desktop/chrome/current-page");
    const cBox = qs("#pi-chrome-status");
    if (cBox) {
      cBox.prepend(el("div", "pi-card-item", page.connected ? `Active: ${page.title} (${page.url}) — ${page.summary}` : page.error));
    }
  });

  qs("#pi-inspect-url-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await request("/api/v1/personal/desktop/inspect-url", {
        method: "POST",
        body: JSON.stringify({
          url: qs("#pi-inspect-url").value,
          save_to_knowledge: qs("#pi-inspect-save").checked,
          propose_followup: qs("#pi-inspect-task").checked,
        }),
      });
      const out = qs("#pi-inspect-result");
      if (out) {
        out.replaceChildren(
          el("strong", "", res.title),
          el("p", "small", res.summary),
          el("p", "muted small", `${res.saved_item ? "Saved to Knowledge Library. " : ""}${res.proposal ? "Follow-up task proposal queued." : ""}`),
        );
      }
      await loadApprovals();
    } catch (err) {
      showToast(err.message);
    }
  });

  let camStream = null;

  async function renderMediaItemCard(m, { isLatest = false } = {}) {
    const card = el("div", "pi-card-item");
    const head = el("div", "pi-card-head");
    const catLabel = m.category === "saved_media" ? "SAVED MEDIA" : "TEMPORARY";
    head.append(
      el("strong", "", `${isLatest ? "Latest · " : ""}${m.title || m.media_id}`),
      badge(`${catLabel} · ${m.media_type}`, m.category === "saved_media" ? "ok" : "warn"),
    );
    card.append(
      head,
      el("div", "muted small", `Captured: ${m.created_at} · ${m.width || 0}x${m.height || 0} · ${m.file_size || 0} bytes${m.expires_at ? " · Expires: " + m.expires_at : " · Permanent"}`),
    );
    if (m.url && String(m.mime_type || "").startsWith("image/")) {
      const img = document.createElement("img");
      img.className = "pi-media-img";
      img.src = m.url;
      img.alt = m.title || m.media_type;
      card.append(img);
    }
    const row = el("div", "pi-row");
    if (m.category !== "saved_media") {
      const saveBtn = el("button", "note-action", "Save Permanently");
      saveBtn.type = "button";
      saveBtn.addEventListener("click", async () => {
        try {
          await request(`/api/v1/personal/media/items/${m.media_id}/save`, {
            method: "POST",
            body: JSON.stringify({}),
          });
          showToast("Promoted capture to Saved Media.");
          await renderSnapshotsGallery();
        } catch (err) {
          showToast(`Save failed: ${err.message}`);
        }
      });
      row.append(saveBtn);
    }
    if (m.url) {
      const dl = el("a", "note-action", "Download");
      dl.href = `${m.url}${m.url.includes("?") ? "&" : "?"}download=true`;
      dl.download = m.title || "capture.png";
      row.append(dl);
    }
    const renBtn = el("button", "note-action", "Rename");
    renBtn.type = "button";
    renBtn.addEventListener("click", async () => {
      const next = window.prompt("Rename media item:", m.title || "");
      if (!next || !next.trim()) return;
      try {
        await request(`/api/v1/personal/media/items/${m.media_id}`, {
          method: "PATCH",
          body: JSON.stringify({ title: next.trim() }),
        });
        await renderSnapshotsGallery();
      } catch (err) {
        showToast(err.message);
      }
    });
    const delBtn = el("button", "note-action", "Delete");
    delBtn.type = "button";
    delBtn.addEventListener("click", async () => {
      try {
        await request(`/api/v1/personal/media/items/${m.media_id}`, { method: "DELETE" });
        showToast("Deleted media file.");
        await renderSnapshotsGallery();
      } catch (err) {
        showToast(`Delete failed: ${err.message}`);
      }
    });
    row.append(renBtn, delBtn);
    card.append(row);
    return card;
  }

  async function renderSnapshotsGallery() {
    const cat = qs("#pi-media-filter-cat")?.value || "";
    const mtype = qs("#pi-media-filter-type")?.value || "";
    const search = qs("#pi-media-search")?.value?.trim() || "";
    const params = new URLSearchParams({ limit: "30" });
    if (cat) params.set("category", cat);
    if (mtype) params.set("media_type", mtype);
    if (search) params.set("search", search);

    const [items, allRecent] = await Promise.all([
      request(`/api/v1/personal/media/items?${params}`).catch(() => []),
      request("/api/v1/personal/media/items?limit=1").catch(() => []),
    ]);

    const latestBox = qs("#pi-media-latest-card");
    if (latestBox) {
      latestBox.replaceChildren();
      if (allRecent && allRecent.length > 0) {
        latestBox.append(await renderMediaItemCard(allRecent[0], { isLatest: true }));
      } else {
        latestBox.append(el("p", "muted small", "No active capture yet. Temporary captures expire automatically or can be saved permanently."));
      }
    }

    const g = qs("#pi-cam-gallery");
    if (!g) return;
    g.replaceChildren();
    if (!items || items.length === 0) {
      g.append(el("p", "muted small", "No media items matching current filters."));
      return;
    }
    for (const m of items) {
      g.append(await renderMediaItemCard(m));
    }
  }

  for (const id of ["#pi-media-filter-cat", "#pi-media-filter-type", "#pi-media-search"]) {
    qs(id)?.addEventListener("change", () => renderSnapshotsGallery());
    if (id === "#pi-media-search") qs(id)?.addEventListener("input", () => renderSnapshotsGallery());
  }

  qs("#pi-media-clear-temp-btn")?.addEventListener("click", async () => {
    try {
      const res = await request("/api/v1/personal/media/temporary/clear", {
        method: "POST",
        body: JSON.stringify({ expired_only: false, categories: ["temporary_capture"] }),
      });
      showToast(`Cleared ${res.removed_count || 0} temporary capture(s). Saved media preserved.`);
      await renderSnapshotsGallery();
    } catch (err) {
      showToast(err.message);
    }
  });

  async function openVisibleCamera({ skipStateSync = false } = {}) {
    const stText = qs("#pi-cam-status");
    if (!navigator.mediaDevices?.getUserMedia) {
      const msg = "Camera hardware API (getUserMedia) is unavailable in this browser context.";
      if (stText) stText.textContent = msg;
      if (!skipStateSync) {
        await request("/api/v1/personal/media/camera/state", { method: "POST", body: JSON.stringify({ active: false }) }).catch(() => null);
      }
      return { ok: false, verified: false, camera_active: false, device_label: "", video_width: 0, video_height: 0, active_tracks: 0, message: msg, error: msg };
    }
    try {
      const video = qs("#pi-cam-video");
      if (camStream) {
        const existingTracks = camStream.getVideoTracks().filter((t) => t.readyState === "live");
        if (existingTracks.length > 0 && video && video.videoWidth > 0 && video.videoHeight > 0) {
          const label = existingTracks[0]?.label || "Integrated Camera";
          const msg = `Camera preview active (${video.videoWidth}x${video.videoHeight}).`;
          if (stText) stText.textContent = `Camera ACTIVE (${video.videoWidth}x${video.videoHeight} live frames).`;
          if (qs("#pi-cam-snap")) qs("#pi-cam-snap").disabled = false;
          if (qs("#pi-cam-close")) qs("#pi-cam-close").disabled = false;
          return {
            ok: true,
            verified: true,
            camera_active: true,
            device_label: label,
            video_width: video.videoWidth,
            video_height: video.videoHeight,
            active_tracks: existingTracks.length,
            message: msg,
            error: "",
          };
        }
        for (const t of camStream.getTracks()) {
          try { t.stop(); } catch { /* ignore */ }
        }
        camStream = null;
      }

      camStream = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
      const liveTracks = camStream.getVideoTracks().filter((t) => t.readyState === "live");
      if (!video || liveTracks.length === 0) {
        if (camStream) for (const t of camStream.getTracks()) t.stop();
        camStream = null;
        const msg = "Camera opened without live video tracks.";
        if (stText) stText.textContent = msg;
        if (!skipStateSync) {
          await request("/api/v1/personal/media/camera/state", { method: "POST", body: JSON.stringify({ active: false }) }).catch(() => null);
        }
        return { ok: false, verified: false, camera_active: false, device_label: "", video_width: 0, video_height: 0, active_tracks: 0, message: msg, error: msg };
      }
      video.srcObject = camStream;
      video.hidden = false;
      await video.play().catch(() => null);

      // Wait for actual non-zero video frames before confirming camera active
      const hasFrames = await new Promise((resolve) => {
        const start = performance.now();
        const poll = () => {
          if (video.videoWidth > 0 && video.videoHeight > 0) { resolve(true); return; }
          if ((performance.now() - start) > 3000) { resolve(false); return; }
          setTimeout(poll, 70);
        };
        poll();
      });
      if (!hasFrames) {
        for (const t of camStream.getTracks()) t.stop();
        camStream = null;
        video.srcObject = null;
        video.hidden = true;
        const msg = "Camera did not produce live video frames. Check webcam permission or cover.";
        if (stText) stText.textContent = msg;
        if (!skipStateSync) {
          await request("/api/v1/personal/media/camera/state", { method: "POST", body: JSON.stringify({ active: false }) }).catch(() => null);
        }
        return { ok: false, verified: false, camera_active: false, device_label: "", video_width: 0, video_height: 0, active_tracks: 0, message: msg, error: msg };
      }

      if (qs("#pi-cam-snap")) qs("#pi-cam-snap").disabled = false;
      if (qs("#pi-cam-close")) qs("#pi-cam-close").disabled = false;
      const deviceLabel = liveTracks[0]?.label || "Integrated Camera";
      if (!skipStateSync) {
        await request("/api/v1/personal/media/camera/state", {
          method: "POST",
          body: JSON.stringify({ active: true, camera_name: deviceLabel }),
        }).catch(() => null);
      }
      const msg = `Camera preview verified active (${video.videoWidth}x${video.videoHeight}).`;
      if (stText) stText.textContent = `Camera ACTIVE (${video.videoWidth}x${video.videoHeight} live frames).`;
      return {
        ok: true,
        verified: true,
        camera_active: true,
        device_label: deviceLabel,
        video_width: video.videoWidth,
        video_height: video.videoHeight,
        active_tracks: liveTracks.length,
        message: msg,
        error: "",
      };
    } catch (err) {
      camStream = null;
      if (!skipStateSync) {
        await request("/api/v1/personal/media/camera/state", { method: "POST", body: JSON.stringify({ active: false }) }).catch(() => null);
      }
      const msg = `The camera could not be accessed (${err.message}). Check permission or availability.`;
      if (stText) stText.textContent = msg;
      return { ok: false, verified: false, camera_active: false, device_label: "", video_width: 0, video_height: 0, active_tracks: 0, message: msg, error: msg };
    }
  }

  async function closeVisibleCamera({ skipStateSync = false } = {}) {
    if (camStream) {
      for (const track of camStream.getTracks()) {
        try { track.stop(); } catch { /* ignore */ }
      }
      camStream = null;
    }
    const video = qs("#pi-cam-video");
    if (video) {
      video.srcObject = null;
      video.hidden = true;
    }
    if (qs("#pi-cam-snap")) qs("#pi-cam-snap").disabled = true;
    if (qs("#pi-cam-close")) qs("#pi-cam-close").disabled = true;
    if (!skipStateSync) {
      await request("/api/v1/personal/media/camera/state", {
        method: "POST",
        body: JSON.stringify({ active: false }),
      }).catch(() => null);
    }
    if (qs("#pi-cam-status")) qs("#pi-cam-status").textContent = "Camera closed and tracks released (explicit activation required).";
    return {
      ok: true,
      verified: true,
      camera_active: false,
      active_tracks: 0,
      message: "Camera is closed and all media tracks are released.",
      error: "",
    };
  }

  async function ensureCameraReadyForVision({ skipStateSync = false } = {}) {
    const video = qs("#pi-cam-video");
    const liveTracks = camStream ? camStream.getVideoTracks().filter((t) => t.readyState === "live") : [];
    if (camStream && liveTracks.length > 0 && video && video.videoWidth > 0 && video.videoHeight > 0) {
      return {
        ok: true,
        verified: true,
        camera_active: true,
        device_label: liveTracks[0]?.label || "Integrated Camera",
        video_width: video.videoWidth,
        video_height: video.videoHeight,
        active_tracks: liveTracks.length,
        message: "Camera already active.",
        error: "",
      };
    }
    const opened = await openVisibleCamera({ skipStateSync });
    if (opened.ok) {
      // Allow brief 180ms settle so first frame isn't dark auto-exposure
      await new Promise((r) => window.setTimeout(r, 180));
    }
    return opened;
  }

  function grabFastCameraFrameJpeg(maxWidth = 640, quality = 0.78) {
    const video = qs("#pi-cam-video");
    const canvas = qs("#pi-cam-canvas");
    if (!video || !canvas || !camStream || video.videoWidth <= 0 || video.videoHeight <= 0) {
      return "";
    }
    const srcW = video.videoWidth;
    const srcH = video.videoHeight;
    const scale = srcW > maxWidth ? (maxWidth / srcW) : 1;
    canvas.width = Math.max(1, Math.round(srcW * scale));
    canvas.height = Math.max(1, Math.round(srcH * scale));
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    const dataUrl = canvas.toDataURL("image/jpeg", quality);
    const comma = dataUrl.indexOf(",");
    return comma >= 0 ? dataUrl.slice(comma + 1) : dataUrl;
  }

  const seenCameraRpcIds = new Set();
  window.mardaCameraHandleCommand = async (cmd) => {
    const requestId = String(cmd?.request_id || "").trim();
    const action = String(cmd?.action || "").trim().toLowerCase();
    const params = (cmd && typeof cmd.params === "object" && cmd.params) ? cmd.params : {};
    if (!requestId || !action || seenCameraRpcIds.has(requestId)) return;
    seenCameraRpcIds.add(requestId);
    if (seenCameraRpcIds.size > 64) {
      const first = seenCameraRpcIds.values().next().value;
      if (first) seenCameraRpcIds.delete(first);
    }

    const sendRpcReply = async (payload) => {
      await request("/api/v1/personal/media/camera/rpc-result", {
        method: "POST",
        body: JSON.stringify({ request_id: requestId, action, ...payload }),
      }).catch(() => null);
    };

    try {
      if (action === "open") {
        const res = await openVisibleCamera({ skipStateSync: true });
        await sendRpcReply(res);
        return;
      }
      if (action === "close") {
        const res = await closeVisibleCamera({ skipStateSync: true });
        await sendRpcReply(res);
        return;
      }
      if (action === "frame") {
        const ready = await ensureCameraReadyForVision({ skipStateSync: true });
        if (!ready.ok) {
          await sendRpcReply(ready);
          return;
        }
        const frameB64 = grabFastCameraFrameJpeg(640, 0.78);
        const video = qs("#pi-cam-video");
        const liveTracks = camStream ? camStream.getVideoTracks().filter((t) => t.readyState === "live") : [];
        if (!frameB64 || !video || video.videoWidth <= 0 || liveTracks.length === 0) {
          const msg = "Camera opened, but no live frame could be captured yet.";
          await sendRpcReply({
            ok: false,
            verified: false,
            camera_active: Boolean(liveTracks.length > 0),
            video_width: video?.videoWidth || 0,
            video_height: video?.videoHeight || 0,
            active_tracks: liveTracks.length,
            message: msg,
            error: msg,
          });
          return;
        }
        await sendRpcReply({
          ok: true,
          verified: true,
          camera_active: true,
          device_label: liveTracks[0]?.label || ready.device_label || "Integrated Camera",
          video_width: video.videoWidth,
          video_height: video.videoHeight,
          active_tracks: liveTracks.length,
          image_base64: frameB64,
          mime_type: "image/jpeg",
          message: "Live camera frame captured for Gemini vision.",
          error: "",
        });
        return;
      }
      if (action === "snapshot") {
        const ready = await ensureCameraReadyForVision({ skipStateSync: true });
        if (!ready.ok) {
          await sendRpcReply(ready);
          return;
        }
        const frameB64 = grabFastCameraFrameJpeg(1280, 0.85);
        const video = qs("#pi-cam-video");
        const liveTracks = camStream ? camStream.getVideoTracks().filter((t) => t.readyState === "live") : [];
        if (!frameB64 || !video || video.videoWidth <= 0 || liveTracks.length === 0) {
          const msg = "Camera preview is not producing live frames for a snapshot.";
          await sendRpcReply({
            ok: false,
            verified: false,
            camera_active: Boolean(liveTracks.length > 0),
            video_width: video?.videoWidth || 0,
            video_height: video?.videoHeight || 0,
            active_tracks: liveTracks.length,
            message: msg,
            error: msg,
          });
          return;
        }
        await sendRpcReply({
          ok: true,
          verified: true,
          camera_active: true,
          device_label: liveTracks[0]?.label || ready.device_label || "Integrated Camera",
          video_width: video.videoWidth,
          video_height: video.videoHeight,
          active_tracks: liveTracks.length,
          image_base64: frameB64,
          mime_type: "image/jpeg",
          save_permanently: Boolean(params.save_permanently),
          conversation_id: String(params.conversation_id || vLoop.conversationId || ""),
          message: "Camera snapshot captured cleanly.",
          error: "",
        });
        renderSnapshotsGallery().catch(() => null);
      }
    } catch (err) {
      await sendRpcReply({
        ok: false,
        verified: false,
        camera_active: false,
        error: err?.message || String(err),
        message: err?.message || String(err),
      });
    }
  };

  async function captureVisibleSnapshot() {
    const video = qs("#pi-cam-video");
    const canvas = qs("#pi-cam-canvas");
    if (!video || !canvas || !camStream || video.videoWidth <= 0 || video.videoHeight <= 0) {
      const msg = "Camera preview is not producing live frames. Open the camera first before taking a picture.";
      showToast(msg);
      return { ok: false, message: msg };
    }
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    const dataUrl = canvas.toDataURL("image/jpeg", 0.85);
    const saved = await request("/api/v1/personal/media/camera/snapshot", {
      method: "POST",
      body: JSON.stringify({
        image_base64: dataUrl,
        conversation_id: vLoop.conversationId,
        save_permanently: false,
      }),
    });
    showToast(`Captured verified camera snapshot (${saved.width}x${saved.height}, temporary).`);
    await renderSnapshotsGallery();
    return { ok: true, message: `Picture captured (${saved.width}x${saved.height}) and stored as a temporary preview. Ask me to save it if you want to keep it permanently.`, saved };
  }

  async function askWhatMardaSees(promptText = "Describe what you see right now. If a hand or raised fingers are visible, count the raised fingers accurately.") {
    const ready = await ensureCameraReadyForVision();
    if (!ready.ok) {
      showToast(ready.message);
      return { ok: false, message: ready.message };
    }
    const frameB64 = grabFastCameraFrameJpeg(640, 0.78);
    if (!frameB64) {
      const msg = "Could not read a live frame from the camera.";
      showToast(msg);
      return { ok: false, message: msg };
    }
    const speakReply = Boolean(qs("#pi-voice-speak-reply")?.checked);
    const out = await request("/api/v1/personal/media/camera/analyze", {
      method: "POST",
      body: JSON.stringify({
        image_base64: frameB64,
        prompt: promptText,
        mime_type: "image/jpeg",
        conversation_id: vLoop.conversationId,
        generate_audio: speakReply,
        voice_name: qs("#pi-voice-voice-select")?.value || "",
        speaker_name: qs("#pi-voice-speaker-select")?.value || "",
      }),
    });
    renderVoiceResult(out);
    if (qs("#pi-cam-status")) qs("#pi-cam-status").textContent = out.reply || "Camera view analyzed.";
    if (speakReply && out.reply) {
      await playMardaSpeech(out.reply, out.audio || null, out.log_id || "");
    }
    return { ok: true, out };
  }

  qs("#pi-cam-open")?.addEventListener("click", () => { openVisibleCamera(); });
  qs("#pi-cam-ask")?.addEventListener("click", () => { askWhatMardaSees().catch((err) => showToast(err.message)); });
  qs("#pi-cam-snap")?.addEventListener("click", () => { captureVisibleSnapshot(); });
  qs("#pi-cam-close")?.addEventListener("click", () => { closeVisibleCamera(); });

  // -------------------------------------- Continuous Hands-Free Voice Engine & VAD
  const VOICE_STATES = new Set([
    "IDLE",
    "LISTENING",
    "SPEECH_DETECTED",
    "TRANSCRIBING",
    "THINKING",
    "EXECUTING_TOOL",
    "SPEAKING",
    "INTERRUPTED",
    "RECOVERING",
    "ERROR",
  ]);

  const vLoop = {
    state: "IDLE",
    sessionActive: false,
    continuous: false,
    muted: false,
    stoppedManually: false,
    speechInterrupted: false,
    micStream: null,
    audioCtx: null,
    sourceNode: null,
    hpFilter: null,
    analyserNode: null,
    procNode: null,
    gainNode: null,
    sampleRate: 48000,
    ringBuffer: [],
    utteranceChunks: [],
    speechActive: false,
    speechCandidateSince: 0,
    speechStartAt: 0,
    silenceSince: 0,
    bargeInSince: 0,
    voicedChunkCount: 0,
    noiseFloor: 0.008,
    inFlightTurn: false,
    activeAbort: null,
    playbackResolve: null,
    playbackGen: 0,
    serverSapiActive: false,
    playbackStartedAt: 0,
    playbackEndedAt: 0,
    lastClarifyAt: 0,
    currentSpokenText: "",
    lastSpokenText: "",
    pendingInterruptedReply: "",
    recoverAttempts: 0,
    recognition: null,
    meterRaf: 0,
    wavStopFn: null,
    acceptanceSteps: [],
    activeStepIdx: 0,
    lastVoiceResult: null,
    lastHardwareStatus: null,
    audioUnlocked: false,
    conversationId: localStorage.getItem("marda_active_conv_id") || ("voice-" + Date.now().toString(36)),
  };
  localStorage.setItem("marda_active_conv_id", vLoop.conversationId);

  qs("#topbar-voice-btn")?.addEventListener("click", () => {
    if (typeof window.showMardaSection === "function") window.showMardaSection("voice");
  });

  function hasLiveMicTrack() {
    if (!vLoop.micStream) return false;
    return vLoop.micStream.getAudioTracks().some((t) => t.readyState === "live");
  }

  function syncVoiceButtons() {
    const startBtn = qs("#pi-voice-start-conv-btn");
    const endBtn = qs("#pi-voice-end-conv-btn");
    const muteBtn = qs("#pi-voice-mute-btn");
    const pttBtn = qs("#pi-voice-ptt-btn");
    if (startBtn) startBtn.disabled = vLoop.sessionActive;
    if (endBtn) endBtn.disabled = !vLoop.sessionActive;
    if (muteBtn) {
      muteBtn.disabled = !vLoop.sessionActive;
      muteBtn.textContent = vLoop.muted ? "Unmute Microphone" : "Mute Microphone";
    }
    if (pttBtn) pttBtn.disabled = vLoop.sessionActive;
  }

  function updateMicAndSubIndicators(stateName) {
    const micEl = qs("#pi-voice-mic-indicator");
    if (micEl) {
      if (vLoop.sessionActive && vLoop.muted) {
        micEl.textContent = "MIC MUTED";
        micEl.className = "pi-badge pi-badge-warn";
      } else if (vLoop.sessionActive && hasLiveMicTrack()) {
        micEl.textContent = "MIC LIVE (ACTIVE)";
        micEl.className = "pi-badge pi-badge-ok";
      } else if (stateName === "RECOVERING") {
        micEl.textContent = "MIC RECOVERING";
        micEl.className = "pi-badge pi-badge-warn";
      } else if (stateName === "ERROR") {
        micEl.textContent = "MIC ERROR";
        micEl.className = "pi-badge pi-badge-err";
      } else {
        micEl.textContent = "MIC OFF";
        micEl.className = "pi-badge pi-badge-warn";
      }
    }
    const spkEl = qs("#pi-voice-speaker-state");
    if (spkEl) {
      if (stateName === "SPEAKING") spkEl.textContent = "Speaker: Playing";
      else if (stateName === "INTERRUPTED") spkEl.textContent = "Speaker: Interrupted";
      else spkEl.textContent = vLoop.lastHardwareStatus?.audio_output_available ? "Speaker: Ready" : "Speaker: Idle";
    }
    const toolEl = qs("#pi-voice-tool-live");
    if (toolEl && (stateName === "IDLE" || stateName === "LISTENING" || stateName === "SPEAKING")) {
      if (stateName === "IDLE") toolEl.textContent = "Tool: Idle";
    }
    syncVoiceButtons();
  }

  function setVoiceState(stateName, detailText = "") {
    let resolved = VOICE_STATES.has(stateName) ? stateName : "IDLE";
    // Truthfulness guard: never display LISTENING unless mic stream is genuinely active & unmuted
    if (resolved === "LISTENING" && (!vLoop.sessionActive || vLoop.muted || !hasLiveMicTrack())) {
      resolved = vLoop.sessionActive ? (vLoop.muted ? "IDLE" : "RECOVERING") : "IDLE";
    }
    vLoop.state = resolved;
    const b = qs("#pi-voice-state-badge");
    const d = qs("#pi-voice-state-detail");
    if (b) {
      b.textContent = resolved;
      let tone = "warn";
      if (resolved === "LISTENING" || resolved === "IDLE" || resolved === "SPEAKING") tone = "ok";
      if (resolved === "ERROR") tone = "err";
      b.className = `pi-badge pi-badge-${tone}`;
    }
    if (d && detailText) d.textContent = detailText;
    updateMicAndSubIndicators(resolved);
  }

  window.mardaVoiceHandleEvent = (ev) => {
    if (!ev || !ev.state) return;
    const toolEl = qs("#pi-voice-tool-live");
    if (ev.state === "EXECUTING_TOOL" && ev.tool) {
      if (toolEl) toolEl.textContent = `Tool: Running ${ev.tool}...`;
      if (vLoop.inFlightTurn || vLoop.sessionActive) {
        setVoiceState("EXECUTING_TOOL", `Executing Gemini tool: ${ev.tool}`);
      }
    } else if (ev.state === "THINKING" && (vLoop.inFlightTurn || vLoop.sessionActive)) {
      if (toolEl) toolEl.textContent = `Tool: Gemini reasoning (round ${ev.round || 1})...`;
      setVoiceState("THINKING", "Gemini is deciding which MARDA tools to invoke...");
    }
  };

  function unlockAudioOutput() {
    const audioEl = qs("#pi-voice-audio-player");
    if (!audioEl || vLoop.audioUnlocked) return;
    try {
      audioEl.load();
      vLoop.audioUnlocked = true;
    } catch {
      // ignore
    }
  }

  function stopAllAudioPlayback(markInterrupt = false) {
    vLoop.playbackGen += 1;
    if (markInterrupt) {
      vLoop.speechInterrupted = true;
      if (vLoop.currentSpokenText && !vLoop.pendingInterruptedReply) {
        vLoop.pendingInterruptedReply = vLoop.currentSpokenText;
      }
    }
    const audioEl = qs("#pi-voice-audio-player");
    if (audioEl) {
      try {
        audioEl.onplaying = null;
        audioEl.onended = null;
        audioEl.onerror = null;
        audioEl.pause();
        audioEl.removeAttribute("src");
        audioEl.load();
      } catch {
        // ignore
      }
    }
    if (window.speechSynthesis) {
      try { window.speechSynthesis.cancel(); } catch { /* ignore */ }
    }
    if (vLoop.playbackResolve) {
      const done = vLoop.playbackResolve;
      vLoop.playbackResolve = null;
      done({ played: false, interrupted: Boolean(markInterrupt), cancelled: true, engine: "interrupted" });
    }
  }

  function setMeterUI(pct, labelText) {
    const bar = qs("#pi-voice-level-bar");
    const txt = qs("#pi-voice-level-text");
    if (bar) bar.value = Math.max(0, Math.min(100, Math.round(pct)));
    if (txt) txt.textContent = labelText;
  }

  function resetSegmentBuffers() {
    vLoop.speechActive = false;
    vLoop.speechCandidateSince = 0;
    vLoop.speechStartAt = 0;
    vLoop.silenceSince = 0;
    vLoop.bargeInSince = 0;
    vLoop.voicedChunkCount = 0;
    vLoop.utteranceChunks = [];
  }

  function stopMicStreamAndMeter() {
    if (vLoop.meterRaf) {
      cancelAnimationFrame(vLoop.meterRaf);
      vLoop.meterRaf = 0;
    }
    if (vLoop.wavStopFn) {
      try { vLoop.wavStopFn(); } catch { /* ignore */ }
      vLoop.wavStopFn = null;
    }
    if (vLoop.procNode) {
      try {
        vLoop.procNode.onaudioprocess = null;
        vLoop.procNode.disconnect();
      } catch { /* ignore */ }
      vLoop.procNode = null;
    }
    if (vLoop.hpFilter) {
      try { vLoop.hpFilter.disconnect(); } catch { /* ignore */ }
      vLoop.hpFilter = null;
    }
    if (vLoop.analyserNode) {
      try { vLoop.analyserNode.disconnect(); } catch { /* ignore */ }
      vLoop.analyserNode = null;
    }
    if (vLoop.sourceNode) {
      try { vLoop.sourceNode.disconnect(); } catch { /* ignore */ }
      vLoop.sourceNode = null;
    }
    if (vLoop.gainNode) {
      try { vLoop.gainNode.disconnect(); } catch { /* ignore */ }
      vLoop.gainNode = null;
    }
    if (vLoop.micStream) {
      for (const t of vLoop.micStream.getTracks()) {
        t.onended = null;
        try { t.stop(); } catch { /* ignore */ }
      }
      vLoop.micStream = null;
    }
    if (vLoop.audioCtx) {
      vLoop.audioCtx.close().catch(() => null);
      vLoop.audioCtx = null;
    }
    vLoop.ringBuffer = [];
    resetSegmentBuffers();
    setMeterUI(0, vLoop.sessionActive ? "Reconnecting..." : "Mic Off (0%)");
  }

  async function updatePermissionBanner() {
    const pEl = qs("#pi-voice-perm-status");
    let permState = "unknown";
    if (navigator.permissions?.query) {
      try {
        const res = await navigator.permissions.query({ name: "microphone" });
        permState = res.state;
        res.onchange = () => updatePermissionBanner();
      } catch {
        permState = "unavailable";
      }
    }
    if (pEl) {
      const micName = qs("#pi-voice-mic-select")?.value || vLoop.lastHardwareStatus?.selected_mic || "Default Mic";
      const outAvail = vLoop.lastHardwareStatus?.audio_output_available ? "Speakers ready" : "Checking speaker output";
      pEl.textContent = `Mic Permission: ${permState} · Input: ${micName.replace(/^browser:.+/, "Browser Mic")} · ${outAvail}`;
    }
    return permState;
  }

  async function ensureMicPermissionQuietly() {
    if (!navigator.mediaDevices?.getUserMedia) {
      setVoiceState("ERROR", "Browser getUserMedia audio API is unavailable.");
      return false;
    }
    const permState = await updatePermissionBanner();
    if (permState === "denied") {
      setVoiceState("ERROR", "Microphone permission denied in Chrome. Click the lock/mic icon in Chrome's address bar to allow.");
      return false;
    }
    return true;
  }

  function encodePcm16WavBase64(floatSamples, inputSampleRate) {
    const targetRate = 16000;
    const ratio = inputSampleRate / targetRate;
    const outLen = Math.max(1, Math.floor(floatSamples.length / ratio));
    const buffer = new ArrayBuffer(44 + outLen * 2);
    const view = new DataView(buffer);
    const writeStr = (off, str) => { for (let i = 0; i < str.length; i += 1) view.setUint8(off + i, str.charCodeAt(i)); };
    writeStr(0, "RIFF");
    view.setUint32(4, 36 + outLen * 2, true);
    writeStr(8, "WAVE");
    writeStr(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, targetRate, true);
    view.setUint32(28, targetRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeStr(36, "data");
    view.setUint32(40, outLen * 2, true);
    let offset = 44;
    for (let i = 0; i < outLen; i += 1) {
      const idx = Math.min(floatSamples.length - 1, Math.floor(i * ratio));
      const clamped = Math.max(-1, Math.min(1, floatSamples[idx]));
      view.setInt16(offset, clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff, true);
      offset += 2;
    }
    const bytes = new Uint8Array(buffer);
    let binary = "";
    const chunk = 8192;
    for (let i = 0; i < bytes.length; i += chunk) {
      binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
    }
    return btoa(binary);
  }

  function mergeFloatChunks(chunks) {
    const total = chunks.reduce((acc, c) => acc + c.length, 0);
    const merged = new Float32Array(total);
    let pos = 0;
    for (const c of chunks) {
      merged.set(c, pos);
      pos += c.length;
    }
    return merged;
  }

  function computeVoiceBandRatio(analyser, freqBuf, sampleRate) {
    if (!analyser || !freqBuf) return 0.5;
    analyser.getByteFrequencyData(freqBuf);
    const binHz = (sampleRate || 48000) / (analyser.fftSize || 1024);
    const minBin = Math.max(1, Math.floor(250 / binHz));
    const maxBin = Math.min(freqBuf.length - 1, Math.ceil(3500 / binHz));
    let voiceSum = 0;
    let totalSum = 0;
    for (let i = 1; i < freqBuf.length; i += 1) {
      const val = freqBuf[i];
      totalSum += val;
      if (i >= minBin && i <= maxBin) voiceSum += val;
    }
    return totalSum > 10 ? voiceSum / totalSum : 0.0;
  }

  function isLikelySelfEcho(heardText, spokenText) {
    const cleanA = (heardText || "").toLowerCase().replace(/[^a-z0-9\s]/g, " ").trim();
    const cleanB = (spokenText || "").toLowerCase().replace(/[^a-z0-9\s]/g, " ").trim();
    if (!cleanA || !cleanB) return false;
    const wordsA = cleanA.split(/\s+/).filter((w) => w.length >= 3);
    const wordsB = new Set(cleanB.split(/\s+/).filter((w) => w.length >= 3));
    if (wordsA.length === 0 || wordsB.size === 0) return false;
    let overlap = 0;
    for (const w of wordsA) if (wordsB.has(w)) overlap += 1;
    // Only filter when the majority of a short captured transcript clearly repeats MARDA's own speech
    return wordsA.length <= 14 && overlap / wordsA.length >= 0.72 && !/\b(stop|wait|cancel|open|close|interrupt)\b/.test(cleanA);
  }

  async function reportPlaybackEvent(logId, playbackStatus, engine, error = "") {
    const speakerName = qs("#pi-voice-speaker-select")?.value || "";
    await request("/api/v1/personal/voice/playback-event", {
      method: "POST",
      body: JSON.stringify({
        log_id: logId || "",
        playback_status: playbackStatus,
        playback_engine: engine,
        speaker_device: speakerName,
        error,
      }),
    }).catch(() => null);
  }

  async function playMardaSpeech(text, preGeneratedAudio = null, logId = "") {
    const speakEnabled = Boolean(qs("#pi-voice-speak-reply")?.checked);
    const clean = sanitizeSpeechTextJs(text);
    if (!speakEnabled || !clean) return { played: false };
    stopAllAudioPlayback(false);
    vLoop.speechInterrupted = false;
    const myGen = ++vLoop.playbackGen;
    vLoop.currentSpokenText = clean;
    vLoop.playbackStartedAt = performance.now();

    const playbackMode = qs("#pi-voice-playback-mode")?.value || "browser_audio";
    const speakerSel = qs("#pi-voice-speaker-select")?.value || "";
    const voiceName = qs("#pi-voice-voice-select")?.value || "";

    if (playbackMode === "server_sapi5" || vLoop.serverSapiActive) {
      await request("/api/v1/personal/voice/stop-speaking", { method: "POST" }).catch(() => null);
      vLoop.serverSapiActive = false;
      if (myGen !== vLoop.playbackGen || vLoop.speechInterrupted) {
        return { played: false, interrupted: true, engine: "interrupted" };
      }
    }

    if (playbackMode === "server_sapi5") {
      setVoiceState("SPEAKING", clean.slice(0, 90));
      vLoop.serverSapiActive = true;
      const res = await request("/api/v1/personal/voice/speak", {
        method: "POST",
        body: JSON.stringify({ text: clean, wait: true, speaker_name: speakerSel.replace(/^sink:/, ""), voice_name: voiceName }),
      }).catch((err) => ({ spoken: false, interrupted: false, error: err?.message || String(err) }));
      vLoop.serverSapiActive = false;
      vLoop.playbackEndedAt = performance.now();
      vLoop.lastSpokenText = clean;
      vLoop.currentSpokenText = "";
      if (res.interrupted || myGen !== vLoop.playbackGen || vLoop.speechInterrupted) {
        await reportPlaybackEvent(logId, "interrupted", res.engine || "sapi5_spvoice");
        return { played: false, interrupted: true, engine: res.engine || "sapi5_spvoice" };
      }
      await reportPlaybackEvent(logId, res.spoken ? "ended" : "error", res.engine || "sapi5_spvoice", res.error || "");
      if (!res.spoken) {
        setVoiceState("ERROR", res.error || "SAPI5 playback failed.");
      }
      return { played: Boolean(res.spoken), interrupted: false, engine: res.engine || "sapi5_spvoice" };
    }

    // Primary Audible Playback: verified SAPI5 WAV served to Chrome <audio id="pi-voice-audio-player">
    let audioInfo = preGeneratedAudio;
    if (!audioInfo || !audioInfo.ok || !audioInfo.url) {
      audioInfo = await request("/api/v1/personal/voice/synthesize", {
        method: "POST",
        body: JSON.stringify({ text: clean, voice_name: voiceName }),
      }).catch((err) => ({ ok: false, error: err.message }));
      if (myGen !== vLoop.playbackGen || vLoop.speechInterrupted) {
        vLoop.currentSpokenText = "";
        return { played: false, interrupted: true, engine: "interrupted" };
      }
    }

    const audioEl = qs("#pi-voice-audio-player");
    let browserFailureError = "";
    if (audioEl && audioInfo?.ok && audioInfo.url) {
      try {
        audioEl.muted = false;
        audioEl.volume = 1.0;
        if (speakerSel.startsWith("sink:") && typeof audioEl.setSinkId === "function") {
          await audioEl.setSinkId(speakerSel.slice(5)).catch(() => null);
          if (myGen !== vLoop.playbackGen || vLoop.speechInterrupted) {
            vLoop.currentSpokenText = "";
            return { played: false, interrupted: true, engine: "interrupted" };
          }
        }
        setVoiceState("SPEAKING", clean.slice(0, 90));
        vLoop.playbackStartedAt = performance.now();
        const playbackEngine = (
          String(audioInfo?.mime_type || "").includes("mpeg")
          || String(audioInfo?.url || "").toLowerCase().endsWith(".mp3")
        ) ? "browser_audio_mp3" : "browser_audio_wav";
        const res = await new Promise((resolve) => {
          vLoop.playbackResolve = resolve;
          let timer = 0;
          let startedPlaying = false;
          const cleanup = () => {
            if (timer) clearTimeout(timer);
            audioEl.onplaying = null;
            audioEl.onended = null;
            audioEl.onerror = null;
            vLoop.playbackResolve = null;
          };
          const maxWaitMs = Math.max(7000, Math.round((audioInfo.duration_seconds || 8) * 1000) + 6000);
          timer = setTimeout(() => {
            const finishedPlayback = startedPlaying || audioEl.ended || (audioEl.duration > 0 && audioEl.currentTime >= audioEl.duration - 0.25);
            cleanup();
            if (finishedPlayback) {
              resolve({ played: true, interrupted: false, engine: playbackEngine, duration: audioInfo.duration_seconds, started: true });
            } else {
              resolve({ played: false, engine: playbackEngine, error: "Audio playback wait timeout.", started: false });
            }
          }, maxWaitMs);

          audioEl.onplaying = () => {
            startedPlaying = true;
            vLoop.playbackStartedAt = performance.now();
            reportPlaybackEvent(logId, "started", playbackEngine);
          };
          audioEl.onended = () => {
            cleanup();
            resolve({ played: true, interrupted: false, engine: playbackEngine, duration: audioInfo.duration_seconds, started: true });
          };
          audioEl.onerror = () => {
            cleanup();
            resolve({ played: false, engine: playbackEngine, error: "Browser audio element error loading audio.", started: startedPlaying });
          };
          audioEl.src = audioInfo.url;
          audioEl.play().catch((err) => {
            cleanup();
            const isAbort = err?.name === "AbortError";
            resolve({
              played: false,
              cancelled: isAbort,
              interrupted: isAbort,
              engine: playbackEngine,
              error: err?.message || String(err),
              started: false,
            });
          });
        });

        if (res.interrupted || res.cancelled || myGen !== vLoop.playbackGen || vLoop.speechInterrupted) {
          vLoop.playbackEndedAt = performance.now();
          vLoop.lastSpokenText = clean;
          vLoop.currentSpokenText = "";
          await reportPlaybackEvent(logId, "interrupted", playbackEngine);
          return { played: false, interrupted: true, engine: playbackEngine };
        }
        if (res.played || res.started) {
          vLoop.playbackEndedAt = performance.now();
          vLoop.lastSpokenText = clean;
          vLoop.currentSpokenText = "";
          await reportPlaybackEvent(logId, "ended", playbackEngine);
          return res;
        }
        browserFailureError = res.error || "Browser WAV audio failed to start.";
      } catch (err) {
        browserFailureError = err?.message || String(err);
      }
    } else if (audioInfo?.error) {
      browserFailureError = audioInfo.error;
    }

    if (myGen !== vLoop.playbackGen || vLoop.speechInterrupted) {
      vLoop.currentSpokenText = "";
      return { played: false, interrupted: true, engine: "interrupted" };
    }

    // Fallback: direct Windows SAPI5 playback ONLY if browser audio never started and wasn't interrupted
    setVoiceState("SPEAKING", clean.slice(0, 90));
    vLoop.serverSapiActive = true;
    const srvRes = await request("/api/v1/personal/voice/speak", {
      method: "POST",
      body: JSON.stringify({ text: clean, wait: true, speaker_name: "", voice_name: voiceName }),
    }).catch((err) => ({ spoken: false, interrupted: false, error: err.message }));
    vLoop.serverSapiActive = false;
    vLoop.playbackEndedAt = performance.now();
    vLoop.lastSpokenText = clean;
    vLoop.currentSpokenText = "";
    if (srvRes.interrupted || myGen !== vLoop.playbackGen || vLoop.speechInterrupted) {
      await reportPlaybackEvent(logId, "interrupted", srvRes.engine || "sapi5_spvoice");
      return { played: false, interrupted: true, engine: srvRes.engine || "sapi5_spvoice" };
    }
    const errMsg = srvRes.error || browserFailureError || "Speaker playback failed.";
    await reportPlaybackEvent(logId, srvRes.spoken ? "ended" : "error", srvRes.engine || "sapi5_spvoice", srvRes.spoken ? "" : errMsg);
    if (!srvRes.spoken) {
      setVoiceState("ERROR", errMsg);
    }
    return { played: Boolean(srvRes.spoken), interrupted: false, engine: srvRes.engine || "sapi5_spvoice", error: srvRes.spoken ? "" : errMsg };
  }

  let _verifyPopupTimer = null;

  function showVerificationPopup(summary, verified = true) {
    let toastEl = qs("#marda-verify-toast");
    if (!toastEl) {
      toastEl = document.createElement("div");
      toastEl.id = "marda-verify-toast";
      toastEl.className = "marda-verify-toast";
      toastEl.setAttribute("role", "status");
      toastEl.setAttribute("aria-live", "polite");
      document.body.append(toastEl);
    }
    toastEl.textContent = summary;
    toastEl.classList.remove("is-verified", "is-warn");
    toastEl.classList.add(verified ? "is-verified" : "is-warn", "is-visible");
    if (_verifyPopupTimer) clearTimeout(_verifyPopupTimer);
    _verifyPopupTimer = setTimeout(() => {
      toastEl.classList.remove("is-visible");
    }, 3800);
  }

  // ------------------------------------------------------------------
  // Conversation Actions, Subtitles (.srt) & Social Video Studio
  // ------------------------------------------------------------------
  const vidRec = {
    active: false,
    recorder: null,
    chunks: [],
    canvas: null,
    rafId: 0,
    timerId: 0,
    audioCtx: null,
    audioDest: null,
    micStream: null,
    micSource: null,
    ownsMicStream: false,
    startedAt: 0,
    cues: [],
    lastCueText: "",
    lastCueSpeaker: "",
    lastCueStart: 0,
    lastBlobUrl: "",
    lastExt: "webm",
    transcriptLog: [],
  };

  function _stampStr() {
    return new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
  }

  function triggerBlobDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  function pickSupportedVideoMime() {
    if (typeof MediaRecorder === "undefined") return { mimeType: "", ext: "webm" };
    const candidates = [
      { mimeType: "video/mp4;codecs=avc1,mp4a.40.2", ext: "mp4" },
      { mimeType: "video/mp4", ext: "mp4" },
      { mimeType: "video/webm;codecs=vp9,opus", ext: "webm" },
      { mimeType: "video/webm;codecs=vp8,opus", ext: "webm" },
      { mimeType: "video/webm", ext: "webm" },
    ];
    for (const c of candidates) {
      if (MediaRecorder.isTypeSupported(c.mimeType)) return c;
    }
    return { mimeType: "", ext: "webm" };
  }

  function splitIntoSubtitleChunks(text, maxChars = 78) {
    const clean = String(text || "").replace(/\s+/g, " ").trim();
    if (!clean) return [];
    const sentences = clean.match(/[^.!?]+[.!?]*/g) || [clean];
    const chunks = [];
    for (const raw of sentences) {
      const s = raw.trim();
      if (!s) continue;
      if (s.length <= maxChars) {
        chunks.push(s);
        continue;
      }
      const words = s.split(" ");
      let cur = "";
      for (const w of words) {
        if ((cur ? `${cur} ${w}` : w).length > maxChars && cur) {
          chunks.push(cur);
          cur = w;
        } else {
          cur = cur ? `${cur} ${w}` : w;
        }
      }
      if (cur) chunks.push(cur);
    }
    return chunks;
  }

  function formatSrtTimestamp(sec) {
    const totalMs = Math.max(0, Math.round(Number(sec || 0) * 1000));
    const hrs = Math.floor(totalMs / 3600000);
    const mins = Math.floor((totalMs % 3600000) / 60000);
    const secs = Math.floor((totalMs % 60000) / 1000);
    const ms = totalMs % 1000;
    return `${String(hrs).padStart(2, "0")}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")},${String(ms).padStart(3, "0")}`;
  }

  function buildSrtFromCues(cues) {
    return (cues || [])
      .filter((c) => c && c.text && c.end > c.start)
      .map((c, idx) => `${idx + 1}\n${formatSrtTimestamp(c.start)} --> ${formatSrtTimestamp(c.end)}\n${c.speaker ? `${c.speaker}: ` : ""}${c.text}\n`)
      .join("\n");
  }

  function downloadSubtitlesForText(replyText, userText = "", durationSec = 0) {
    const clean = sanitizeSpeechTextJs(replyText) || String(replyText || "").trim();
    const chunks = splitIntoSubtitleChunks(clean, 78);
    if (chunks.length === 0) {
      showToast("No reply text available for subtitles.");
      return;
    }
    const estDur = durationSec > 1 ? durationSec : Math.max(4, clean.split(/\s+/).length / 2.4);
    const totalChars = chunks.reduce((a, b) => a + b.length, 0) || 1;
    const cues = [];
    let cursor = 0;
    if (userText && userText.trim()) {
      cues.push({ start: 0, end: 2.2, speaker: "YOU", text: userText.trim().slice(0, 120) });
      cursor = 2.2;
    }
    for (const ch of chunks) {
      const seg = Math.max(1.2, (ch.length / totalChars) * estDur);
      cues.push({ start: cursor, end: cursor + seg, speaker: "MARDA", text: ch });
      cursor += seg;
    }
    triggerBlobDownload(new Blob([buildSrtFromCues(cues)], { type: "text/plain;charset=utf-8" }), `marda-subtitles-${_stampStr()}.srt`);
    showToast("Downloaded .srt subtitles.");
  }

  function _wrapCanvasLines(ctx, text, maxWidth, maxLines = 2) {
    const words = String(text || "").split(/\s+/).filter(Boolean);
    const lines = [];
    let line = "";
    for (const w of words) {
      const test = line ? `${line} ${w}` : w;
      if (ctx.measureText(test).width > maxWidth && line) {
        lines.push(line);
        line = w;
        if (lines.length === maxLines - 1) break;
      } else {
        line = test;
      }
    }
    if (line && lines.length < maxLines) lines.push(line);
    return lines;
  }

  function _drawRoundedRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + w - r, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + r);
    ctx.lineTo(x + w, y + h - r);
    ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
    ctx.lineTo(x + r, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - r);
    ctx.lineTo(x, y + r);
    ctx.quadraticCurveTo(x, y, x + r, y);
    ctx.closePath();
  }

  function drawCoverImage(ctx, video, w, h) {
    const vw = video.videoWidth || 1;
    const vh = video.videoHeight || 1;
    const scale = Math.max(w / vw, h / vh);
    const dw = vw * scale;
    const dh = vh * scale;
    ctx.drawImage(video, (w - dw) / 2, (h - dh) / 2, dw, dh);
  }

  function drawStudioBackdrop(ctx, w, h, timeSec, speaker, titleText = "") {
    const grad = ctx.createLinearGradient(0, 0, w, h);
    grad.addColorStop(0, "#0f172a");
    grad.addColorStop(0.52, "#1e1b4b");
    grad.addColorStop(1, "#0f766e");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, w, h);

    // Subtle animated glow orb
    const ox = w * 0.5 + Math.sin(timeSec * 0.7) * 60;
    const oy = h * 0.4 + Math.cos(timeSec * 0.5) * 24;
    const orb = ctx.createRadialGradient(ox, oy, 20, ox, oy, 340);
    orb.addColorStop(0, speaker === "YOU" ? "rgba(56, 189, 248, 0.28)" : "rgba(52, 211, 153, 0.26)");
    orb.addColorStop(1, "rgba(15, 23, 42, 0)");
    ctx.fillStyle = orb;
    ctx.fillRect(0, 0, w, h);

    // Animated waveform bars
    const bars = 28;
    const barW = 10;
    const gap = 8;
    const startX = (w - (bars * barW + (bars - 1) * gap)) / 2;
    const midY = h * 0.44;
    for (let i = 0; i < bars; i++) {
      const wave = Math.abs(Math.sin(timeSec * 4.5 + i * 0.42)) * (speaker ? 62 : 16) + 12;
      ctx.fillStyle = speaker === "YOU" ? "rgba(56, 189, 248, 0.85)" : "rgba(110, 231, 183, 0.85)";
      _drawRoundedRect(ctx, startX + i * (barW + gap), midY - wave / 2, barW, wave, 5);
      ctx.fill();
    }

    if (titleText) {
      ctx.font = "600 26px Segoe UI, Arial, sans-serif";
      ctx.fillStyle = "rgba(241, 245, 249, 0.92)";
      ctx.textAlign = "center";
      ctx.fillText(titleText.slice(0, 68), w / 2, h * 0.23);
    }
    ctx.font = "700 18px Segoe UI, Arial, sans-serif";
    ctx.fillStyle = "rgba(203, 213, 225, 0.78)";
    ctx.textAlign = "center";
    ctx.fillText(speaker ? `${speaker} SPEAKING` : "MARDA CONVERSATION", w / 2, h * 0.59);
  }

  function drawSubtitleOverlay(ctx, w, h, speaker, text) {
    const clean = String(text || "").trim();
    if (!clean) return;
    ctx.save();
    ctx.font = "600 30px Segoe UI, Arial, sans-serif";
    const maxTextW = w - 180;
    const lines = _wrapCanvasLines(ctx, clean, maxTextW, 2);
    const padX = 30;
    const padY = 18;
    const lineH = 38;
    const boxW = Math.min(w - 96, Math.max(260, Math.max(...lines.map((l) => ctx.measureText(l).width)) + padX * 2));
    const boxH = lines.length * lineH + padY * 2 + (speaker ? 26 : 0);
    const boxX = (w - boxW) / 2;
    const boxY = h - boxH - 44;

    ctx.fillStyle = "rgba(9, 13, 24, 0.84)";
    _drawRoundedRect(ctx, boxX, boxY, boxW, boxH, 16);
    ctx.fill();
    ctx.strokeStyle = speaker === "YOU" ? "rgba(56, 189, 248, 0.6)" : "rgba(52, 211, 153, 0.6)";
    ctx.lineWidth = 2;
    ctx.stroke();

    ctx.textAlign = "center";
    let y = boxY + padY + 18;
    if (speaker) {
      ctx.font = "800 17px Segoe UI, Arial, sans-serif";
      ctx.fillStyle = speaker === "YOU" ? "#38bdf8" : "#34d399";
      ctx.fillText(speaker, w / 2, y);
      y += 30;
    }
    ctx.font = "600 30px Segoe UI, Arial, sans-serif";
    ctx.fillStyle = "#f8fafc";
    for (const ln of lines) {
      ctx.fillText(ln, w / 2, y);
      y += lineH;
    }
    ctx.restore();
  }

  function forwardTextToSocialAutoPost(text, titleHint = "") {
    const clean = String(text || "").replace(/\s+/g, " ").trim().slice(0, 1000);
    if (!clean) {
      showToast("No conversation text to forward.");
      return;
    }
    if (typeof window.showMardaSection === "function") {
      window.showMardaSection("social");
    }
    setTimeout(() => {
      document.querySelector('[data-sh-tab="calendar"]')?.click();
      const topicEl = qs("#sh-autopost-topic");
      if (topicEl) {
        topicEl.value = titleHint ? `${titleHint}\n\n${clean}`.slice(0, 1000) : clean;
        topicEl.focus();
      }
      showToast("Forwarded to Social Hub AI Auto-Post.");
    }, 120);
  }

  async function saveConversationToKnowledge(userText, replyText) {
    const title = String(userText || replyText || "Voice Conversation Note").replace(/\s+/g, " ").trim().slice(0, 90);
    const content = `${userText ? `Question: ${userText}\n\n` : ""}MARDA: ${replyText}`;
    try {
      await request("/api/v1/personal/knowledge", {
        method: "POST",
        body: JSON.stringify({
          title,
          kind: "note",
          topic: "voice-conversation",
          content,
        }),
      });
      showToast("Saved to Knowledge Library.");
    } catch (err) {
      showToast(`Could not save note: ${err.message}`);
    }
  }

  function forwardConversationToTask(userText, replyText) {
    if (typeof window.showMardaSection === "function") {
      window.showMardaSection("tasks");
    }
    setTimeout(() => {
      const titleEl = qs("#workspace-task-title");
      const descEl = qs("#workspace-task-description");
      if (titleEl) {
        titleEl.value = String(userText || "Follow up on MARDA conversation").slice(0, 140);
        titleEl.focus();
      }
      if (descEl) descEl.value = String(replyText || "").slice(0, 2000);
      showToast("Pre-filled in Projects & Tasks.");
    }, 120);
  }

  async function exportReplyAsSubtitledVideo({ userText = "", replyText = "", audioUrl = "", triggerBtn = null }) {
    if (!audioUrl) {
      showToast("No audio clip available for this reply yet.");
      return;
    }
    if (typeof MediaRecorder === "undefined") {
      showToast("Video export requires a modern Chromium/Chrome browser.");
      return;
    }
    const origLbl = triggerBtn ? triggerBtn.textContent : "";
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "⏳ Rendering 0%…";
    }
    let ctxAudio = null;
    try {
      const resp = await fetch(audioUrl, { credentials: "same-origin" });
      if (!resp.ok) throw new Error(`Audio fetch failed (HTTP ${resp.status})`);
      const arr = await resp.arrayBuffer();
      const AudioCtor = window.AudioContext || window.webkitAudioContext;
      ctxAudio = new AudioCtor();
      const audioBuf = await ctxAudio.decodeAudioData(arr);
      const durationSec = Math.max(0.5, audioBuf.duration);

      const cleanReply = sanitizeSpeechTextJs(replyText) || String(replyText || "").trim();
      const chunks = splitIntoSubtitleChunks(cleanReply, 76);
      const totalChars = chunks.reduce((a, b) => a + b.length, 0) || 1;
      const cues = [];
      let cursor = 0;
      for (const ch of chunks) {
        const seg = (ch.length / totalChars) * durationSec;
        cues.push({ start: cursor, end: cursor + seg, speaker: "MARDA", text: ch });
        cursor += seg;
      }

      const canvas = document.createElement("canvas");
      canvas.width = 1280;
      canvas.height = 720;
      const c2d = canvas.getContext("2d");
      const dest = ctxAudio.createMediaStreamDestination();
      const src = ctxAudio.createBufferSource();
      src.buffer = audioBuf;
      src.connect(dest);

      const vStream = canvas.captureStream(30);
      const combined = new MediaStream([...vStream.getVideoTracks(), ...dest.stream.getAudioTracks()]);
      const picked = pickSupportedVideoMime();
      const recorder = picked.mimeType
        ? new MediaRecorder(combined, { mimeType: picked.mimeType })
        : new MediaRecorder(combined);
      const blobParts = [];
      recorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) blobParts.push(ev.data);
      };
      const donePromise = new Promise((resolve) => {
        recorder.onstop = () => resolve(new Blob(blobParts, { type: picked.mimeType || "video/webm" }));
      });

      const camVideo = qs("#pi-cam-video");
      const useCam = Boolean(camVideo && !camVideo.hidden && camVideo.videoWidth > 0);
      const startWall = performance.now();
      let rafId = 0;
      const drawFrame = () => {
        const elapsed = (performance.now() - startWall) / 1000;
        if (useCam) {
          drawCoverImage(c2d, camVideo, canvas.width, canvas.height);
        } else {
          drawStudioBackdrop(c2d, canvas.width, canvas.height, elapsed, "MARDA", userText ? `“${userText}”` : "MARDA Voice Reply");
        }
        const activeCue = cues.find((c) => elapsed >= c.start && elapsed <= c.end) || cues[cues.length - 1];
        if (activeCue) {
          drawSubtitleOverlay(c2d, canvas.width, canvas.height, activeCue.speaker, activeCue.text);
        }
        if (triggerBtn) {
          const pct = Math.min(99, Math.round((elapsed / durationSec) * 100));
          triggerBtn.textContent = `⏳ Rendering ${pct}%…`;
        }
        if (elapsed < durationSec + 0.15) {
          rafId = requestAnimationFrame(drawFrame);
        }
      };

      recorder.start(250);
      src.start(0);
      drawFrame();

      await new Promise((resolve) => {
        src.onended = () => setTimeout(resolve, 200);
        setTimeout(resolve, (durationSec + 1.2) * 1000);
      });
      if (rafId) cancelAnimationFrame(rafId);
      recorder.stop();
      const outBlob = await donePromise;
      triggerBlobDownload(outBlob, `marda-subtitled-${_stampStr()}.${picked.ext}`);
      showToast(`Subtitled video downloaded (${picked.ext.toUpperCase()}).`);
    } catch (err) {
      showToast(`Video export failed: ${err.message}`);
    } finally {
      if (ctxAudio) {
        try { await ctxAudio.close(); } catch (_e) {}
      }
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = origLbl;
      }
    }
  }

  function buildConversationActionBar({ userText = "", replyText = "", audioUrl = "" }) {
    const bar = el("div", "marda-conv-actions");
    const fullText = `${userText ? `You: ${userText}\n\n` : ""}MARDA: ${replyText}`;

    const copyBtn = el("button", "marda-conv-act-btn", "📋 Copy");
    copyBtn.type = "button";
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(fullText);
        showToast("Copied to clipboard.");
      } catch (_e) {
        showToast("Copy blocked by browser permissions.");
      }
    });
    bar.append(copyBtn);

    const socialBtn = el("button", "marda-conv-act-btn", "📣 Social Post");
    socialBtn.type = "button";
    socialBtn.addEventListener("click", () => forwardTextToSocialAutoPost(replyText || fullText, userText));
    bar.append(socialBtn);

    const knowBtn = el("button", "marda-conv-act-btn", "📚 Save Knowledge");
    knowBtn.type = "button";
    knowBtn.addEventListener("click", () => saveConversationToKnowledge(userText, replyText));
    bar.append(knowBtn);

    const taskBtn = el("button", "marda-conv-act-btn", "✅ Task");
    taskBtn.type = "button";
    taskBtn.addEventListener("click", () => forwardConversationToTask(userText, replyText));
    bar.append(taskBtn);

    if (audioUrl) {
      const audA = el("a", "marda-conv-act-btn", "🔊 Audio");
      audA.href = audioUrl;
      audA.download = audioUrl.split("/").pop() || "marda-reply.mp3";
      bar.append(audA);

      const vidBtn = el("button", "marda-conv-act-btn is-video", "🎬 Video (Subtitles)");
      vidBtn.type = "button";
      vidBtn.addEventListener("click", () => exportReplyAsSubtitledVideo({ userText, replyText, audioUrl, triggerBtn: vidBtn }));
      bar.append(vidBtn);
    }

    const srtBtn = el("button", "marda-conv-act-btn", "📝 .srt");
    srtBtn.type = "button";
    srtBtn.addEventListener("click", () => downloadSubtitlesForText(replyText, userText));
    bar.append(srtBtn);

    return bar;
  }

  function _recordCue(speaker, text) {
    if (!vidRec.active) return;
    const clean = String(text || "").trim();
    if (!clean) return;
    const t = (performance.now() - vidRec.startedAt) / 1000;
    if (clean === vidRec.lastCueText && speaker === vidRec.lastCueSpeaker) return;
    if (vidRec.lastCueText) {
      vidRec.cues.push({
        start: vidRec.lastCueStart,
        end: Math.max(vidRec.lastCueStart + 0.6, t),
        speaker: vidRec.lastCueSpeaker,
        text: vidRec.lastCueText,
      });
    }
    vidRec.lastCueSpeaker = speaker;
    vidRec.lastCueText = clean;
    vidRec.lastCueStart = t;
    vidRec.transcriptLog.push(`${speaker}: ${clean}`);
  }

  async function startLiveVideoRecording() {
    if (vidRec.active) return;
    if (typeof MediaRecorder === "undefined") {
      showToast("Video recording is not supported in this browser.");
      return;
    }
    const badgeEl = qs("#pi-vid-rec-badge");
    const statusEl = qs("#pi-vid-rec-status");
    const startBtn = qs("#pi-vid-rec-start-btn");
    const stopBtn = qs("#pi-vid-rec-stop-btn");
    const previewBox = qs("#pi-vid-rec-preview");
    const srtBtn = qs("#pi-vid-srt-btn");

    try {
      const AudioCtor = window.AudioContext || window.webkitAudioContext;
      if (!vLoop._sharedAudioCtx) {
        vLoop._sharedAudioCtx = new AudioCtor();
      }
      vidRec.audioCtx = vLoop._sharedAudioCtx;
      if (vidRec.audioCtx.state === "suspended") {
        await vidRec.audioCtx.resume();
      }
      vidRec.audioDest = vidRec.audioCtx.createMediaStreamDestination();

      // Connect MARDA <audio> element ONCE and keep connected to speakers permanently!
      const audioEl = qs("#pi-voice-audio-player");
      if (audioEl && !vLoop._mediaElSourceNode) {
        vLoop._mediaElSourceNode = vidRec.audioCtx.createMediaElementSource(audioEl);
        vLoop._mediaElSourceNode.connect(vidRec.audioCtx.destination);
      }
      if (vLoop._mediaElSourceNode) {
        vLoop._mediaElSourceNode.connect(vidRec.audioDest);
      }

      // Mix microphone (reuse live voice session mic if present, else request temporarily)
      if (vLoop.micStream && vLoop.micStream.active) {
        vidRec.micStream = vLoop.micStream;
        vidRec.ownsMicStream = false;
      } else {
        vidRec.micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        vidRec.ownsMicStream = true;
      }
      vidRec.micSource = vidRec.audioCtx.createMediaStreamSource(vidRec.micStream);
      vidRec.micSource.connect(vidRec.audioDest);

      vidRec.canvas = document.createElement("canvas");
      vidRec.canvas.width = 1280;
      vidRec.canvas.height = 720;
      const c2d = vidRec.canvas.getContext("2d");

      const vStream = vidRec.canvas.captureStream(30);
      const combined = new MediaStream([...vStream.getVideoTracks(), ...vidRec.audioDest.stream.getAudioTracks()]);
      const picked = pickSupportedVideoMime();
      vidRec.lastExt = picked.ext;
      vidRec.chunks = [];
      vidRec.cues = [];
      vidRec.lastCueText = "";
      vidRec.lastCueSpeaker = "";
      vidRec.transcriptLog = [];
      vidRec.startedAt = performance.now();
      vidRec.active = true;

      vidRec.recorder = picked.mimeType
        ? new MediaRecorder(combined, { mimeType: picked.mimeType })
        : new MediaRecorder(combined);
      vidRec.recorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) vidRec.chunks.push(ev.data);
      };
      vidRec.recorder.onstop = () => {
        const blob = new Blob(vidRec.chunks, { type: picked.mimeType || "video/webm" });
        if (vidRec.lastBlobUrl) URL.revokeObjectURL(vidRec.lastBlobUrl);
        vidRec.lastBlobUrl = URL.createObjectURL(blob);
        const player = qs("#pi-vid-rec-player");
        const dl = qs("#pi-vid-download-link");
        if (player) player.src = vidRec.lastBlobUrl;
        if (dl) {
          dl.href = vidRec.lastBlobUrl;
          dl.download = `marda-discussion-${_stampStr()}.${vidRec.lastExt}`;
        }
        if (previewBox) previewBox.hidden = false;
        if (srtBtn) srtBtn.disabled = vidRec.cues.length === 0;
        const clrVidBtn = qs("#pi-vid-clear-btn");
        if (clrVidBtn) clrVidBtn.disabled = false;
        if (statusEl) {
          const kb = Math.round(blob.size / 1024);
          statusEl.textContent = `Saved locally (${kb} KB · ${vidRec.cues.length} subtitle cue(s)). Preview, download, or post on Social Hub below.`;
        }
        showToast("Discussion video ready to download!");
      };

      const renderLoop = () => {
        if (!vidRec.active) return;
        const elapsed = (performance.now() - vidRec.startedAt) / 1000;
        const camVideo = qs("#pi-cam-video");
        const useCam = Boolean(camVideo && !camVideo.hidden && camVideo.videoWidth > 0);
        const burnSubs = qs("#pi-vid-burn-subs")?.checked ?? true;
        const isMardaPlaying = Boolean(audioEl && !audioEl.paused && !audioEl.ended);

        let speaker = "";
        let caption = "";
        if (isMardaPlaying) {
          speaker = "MARDA";
          const rawMarda = vLoop.currentSpokenText || sanitizeSpeechTextJs(vLoop.lastVoiceResult?.reply || "");
          const chunks = splitIntoSubtitleChunks(rawMarda, 76);
          if (chunks.length > 0) {
            const frac = audioEl.duration > 0 ? Math.min(0.999, audioEl.currentTime / audioEl.duration) : 0;
            caption = chunks[Math.floor(frac * chunks.length)];
          }
        } else if (vLoop.lastVoiceResult?.heard || vLoop.lastVoiceResult?.transcript) {
          const liveInterim = qs("#pi-voice-live-interim")?.textContent?.trim() || "";
          if (liveInterim && !liveInterim.toLowerCase().includes("unclear")) {
            speaker = "YOU";
            caption = liveInterim;
          }
        }

        if (useCam) {
          drawCoverImage(c2d, camVideo, 1280, 720);
        } else {
          drawStudioBackdrop(c2d, 1280, 720, elapsed, speaker, "MARDA Discussion Studio");
        }
        // Subtle live badge in top-left corner
        c2d.fillStyle = "rgba(9, 13, 24, 0.72)";
        _drawRoundedRect(c2d, 26, 22, 168, 36, 18);
        c2d.fill();
        c2d.fillStyle = "#ef4444";
        c2d.beginPath();
        c2d.arc(46, 40, 6, 0, Math.PI * 2);
        c2d.fill();
        c2d.fillStyle = "#f8fafc";
        c2d.font = "700 14px Segoe UI, Arial, sans-serif";
        c2d.textAlign = "left";
        c2d.fillText("MARDA · REC", 62, 45);

        if (burnSubs && caption) {
          drawSubtitleOverlay(c2d, 1280, 720, speaker, caption);
          _recordCue(speaker, caption);
        }
        vidRec.rafId = requestAnimationFrame(renderLoop);
      };

      vidRec.recorder.start(250);
      renderLoop();
      if (previewBox) previewBox.hidden = true;
      if (startBtn) startBtn.disabled = true;
      if (stopBtn) stopBtn.disabled = false;
      if (badgeEl) {
        badgeEl.textContent = "● REC 00:00";
        badgeEl.classList.add("marda-rec-pulse");
      }
      if (statusEl) statusEl.textContent = "Recording live discussion (camera/studio + mic + MARDA voice + subtitles)…";
      vidRec.timerId = window.setInterval(() => {
        if (!vidRec.active || !badgeEl) return;
        const sec = Math.floor((performance.now() - vidRec.startedAt) / 1000);
        badgeEl.textContent = `● REC ${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;
      }, 500);
    } catch (err) {
      vidRec.active = false;
      showToast(`Could not start video recording: ${err.message}`);
    }
  }

  function stopLiveVideoRecording() {
    if (!vidRec.active) return;
    vidRec.active = false;
    if (vidRec.lastCueText) {
      const endSec = (performance.now() - vidRec.startedAt) / 1000;
      vidRec.cues.push({
        start: vidRec.lastCueStart,
        end: Math.max(vidRec.lastCueStart + 0.6, endSec),
        speaker: vidRec.lastCueSpeaker,
        text: vidRec.lastCueText,
      });
    }
    if (vidRec.rafId) cancelAnimationFrame(vidRec.rafId);
    if (vidRec.timerId) clearInterval(vidRec.timerId);
    try {
      if (vLoop._mediaElSourceNode && vidRec.audioDest) {
        vLoop._mediaElSourceNode.disconnect(vidRec.audioDest);
      }
    } catch (_e) {}
    try {
      if (vidRec.micSource) vidRec.micSource.disconnect();
    } catch (_e) {}
    if (vidRec.ownsMicStream && vidRec.micStream) {
      vidRec.micStream.getTracks().forEach((t) => t.stop());
    }
    vidRec.micStream = null;
    vidRec.micSource = null;
    if (vidRec.recorder && vidRec.recorder.state !== "inactive") {
      vidRec.recorder.stop();
    }
    const badgeEl = qs("#pi-vid-rec-badge");
    const startBtn = qs("#pi-vid-rec-start-btn");
    const stopBtn = qs("#pi-vid-rec-stop-btn");
    if (badgeEl) {
      badgeEl.textContent = "READY";
      badgeEl.classList.remove("marda-rec-pulse");
    }
    if (startBtn) startBtn.disabled = false;
    if (stopBtn) stopBtn.disabled = true;
  }

  qs("#pi-vid-rec-start-btn")?.addEventListener("click", startLiveVideoRecording);
  qs("#pi-vid-rec-stop-btn")?.addEventListener("click", stopLiveVideoRecording);
  qs("#pi-vid-srt-btn")?.addEventListener("click", () => {
    const srt = buildSrtFromCues(vidRec.cues);
    if (!srt) {
      showToast("No subtitle cues recorded yet.");
      return;
    }
    triggerBlobDownload(new Blob([srt], { type: "text/plain;charset=utf-8" }), `marda-discussion-${_stampStr()}.srt`);
  });
  function deleteRecordedVideo() {
    if (vidRec.active) stopLiveVideoRecording();
    if (vidRec.lastBlobUrl) {
      URL.revokeObjectURL(vidRec.lastBlobUrl);
      vidRec.lastBlobUrl = "";
    }
    vidRec.chunks = [];
    vidRec.cues = [];
    vidRec.transcriptLog = [];
    vidRec.lastCueText = "";
    const player = qs("#pi-vid-rec-player");
    if (player) {
      player.pause();
      player.removeAttribute("src");
      player.load();
    }
    const dl = qs("#pi-vid-download-link");
    if (dl) dl.removeAttribute("href");
    const previewBox = qs("#pi-vid-rec-preview");
    if (previewBox) previewBox.hidden = true;
    const srtBtn = qs("#pi-vid-srt-btn");
    if (srtBtn) srtBtn.disabled = true;
    const clrBtn = qs("#pi-vid-clear-btn");
    if (clrBtn) clrBtn.disabled = true;
    const statusEl = qs("#pi-vid-rec-status");
    if (statusEl) statusEl.textContent = "Recorded video deleted. Click Record Video to capture a new discussion.";
    showToast("Recorded video cleared.");
  }

  qs("#pi-vid-delete-btn")?.addEventListener("click", () => {
    if (!window.confirm("Delete the recorded discussion video and subtitle cues from this studio?")) return;
    deleteRecordedVideo();
  });
  qs("#pi-vid-clear-btn")?.addEventListener("click", () => {
    if (!window.confirm("Delete the recorded discussion video and subtitle cues from this studio?")) return;
    deleteRecordedVideo();
  });

  qs("#pi-voice-clear-audio-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Stop playback, clear the audio player, and delete temporary voice/TTS audio files?")) return;
    try {
      stopActivePlayback?.("cleared");
    } catch (_e) {}
    const player = qs("#pi-voice-audio-player");
    if (player) {
      player.pause();
      player.removeAttribute("src");
      player.load();
    }
    const res = await request("/api/v1/personal/media/temporary/clear", {
      method: "POST",
      body: JSON.stringify({ expired_only: false, categories: ["temporary_voice"] }),
    }).catch(() => ({ deleted: 0 }));
    showToast(`Audio cleared (${res?.deleted ?? res?.removed ?? 0} temp audio file(s) deleted).`);
    await loadStorageManagement().catch(() => null);
  });

  qs("#pi-media-clear-all-btn")?.addEventListener("click", async () => {
    const cat = qs("#pi-media-filter-cat")?.value || "";
    const label = cat === "saved_media" ? "Saved Media Library" : (cat === "temporary_capture" ? "Temporary Captures" : "ALL media items");
    if (!window.confirm(`Delete all items currently shown in ${label}?`)) return;
    const params = new URLSearchParams({ limit: "100" });
    if (cat) params.set("category", cat);
    const mtype = qs("#pi-media-filter-type")?.value || "";
    if (mtype) params.set("media_type", mtype);
    const items = await request(`/api/v1/personal/media/items?${params}`).catch(() => []);
    let count = 0;
    for (const m of items || []) {
      if (!m?.media_id) continue;
      await request(`/api/v1/personal/media/items/${m.media_id}`, { method: "DELETE" }).catch(() => null);
      count += 1;
    }
    showToast(`Deleted ${count} media item(s).`);
    await Promise.all([renderSnapshotsGallery(), loadStorageManagement()]).catch(() => null);
  });

  qs("#pi-vid-forward-social-btn")?.addEventListener("click", async () => {
    const txt = vidRec.transcriptLog.join("\n") || String(vLoop.lastVoiceResult?.reply || "");
    if (vidRec.blob) {
      try {
        showToast("Uploading recorded video for social publishing…");
        const fd = new FormData();
        fd.append("file", vidRec.blob, "marda-discussion.webm");
        const resp = await fetch("/api/v1/social-hub/media/upload", {
          method: "POST",
          body: fd,
          credentials: "same-origin",
        });
        if (resp.ok) {
          const uploaded = await resp.json();
          if (typeof window.mardaAttachMediaToAutoPost === "function") {
            window.mardaAttachMediaToAutoPost(uploaded);
          }
          showToast("🎬 Video converted to MP4 & attached!");
        }
      } catch (_err) {
        // non-fatal; still forward text
      }
    }
    forwardTextToSocialAutoPost(txt, "Video discussion summary");
  });

  qs("#pi-conv-copy-all-btn")?.addEventListener("click", async () => {
    const turns = await request(`/api/v1/personal/voice/conversations/${encodeURIComponent(vLoop.conversationId)}`).catch(() => []);
    if (!turns || turns.length === 0) {
      showToast("No messages in this conversation yet.");
      return;
    }
    const full = turns.map((t) => `You: ${t.user_message}\nMARDA: ${t.assistant_reply}`).join("\n\n");
    try {
      await navigator.clipboard.writeText(full);
      showToast("Full thread copied.");
    } catch (_e) {
      showToast("Copy blocked by browser permissions.");
    }
  });

  qs("#pi-conv-social-all-btn")?.addEventListener("click", async () => {
    const turns = await request(`/api/v1/personal/voice/conversations/${encodeURIComponent(vLoop.conversationId)}`).catch(() => []);
    if (!turns || turns.length === 0) {
      showToast("No messages in this conversation yet.");
      return;
    }
    const full = turns.map((t) => `You: ${t.user_message}\nMARDA: ${t.assistant_reply}`).join("\n\n");
    forwardTextToSocialAutoPost(full, "Highlights from my MARDA conversation");
  });

  function renderVoiceResult(res) {
    vLoop.lastVoiceResult = res;
    const out = qs("#pi-voice-result");
    if (!out) return;
    const data = res.data || {};
    const toolSummary = (data.tool_calls && data.tool_calls.length > 0)
      ? data.tool_calls.map((c) => c.name).join(", ")
      : (res.tool || res.intent || "");
    const cleanReply = String(res.reply || "").replace(/\n?\[Executed tools:[\s\S]*$/g, "").trim();
    const transcriptText = String(res.heard || res.transcript || "").trim();
    out.replaceChildren();
    if (transcriptText) {
      out.append(el("div", "small muted", `You said: "${transcriptText}"`));
      if (vidRec.active) _recordCue("YOU", transcriptText);
    }
    out.append(renderMardaMarkdown(cleanReply));
    if (Array.isArray(res.proposals) && res.proposals.length > 0) {
      for (const p of res.proposals) {
        if (p && p.id) out.append(renderPlannerProposalCard(p));
      }
    }
    const audioUrl = res.audio?.url || qs("#pi-voice-audio-player")?.currentSrc || "";
    out.append(buildConversationActionBar({ userText: transcriptText, replyText: cleanReply, audioUrl }));
    const isVerified = res.verified !== false;
    const cleanTool = toolSummary && toolSummary !== "none" ? ` · ${toolSummary}` : "";
    showVerificationPopup(isVerified ? `✓ Verified${cleanTool}` : `⚠ Needs check${cleanTool}`, isVerified);
  }

  async function loadVoiceHistory() {
    const drawer = qs("#pi-voice-audit-drawer");
    if (drawer && !drawer.open) return;
    const box = qs("#pi-voice-history-list");
    if (!box) return;
    const [execRows, voiceRows] = await Promise.all([
      request("/api/v1/personal/agent/executions?limit=15").catch(() => []),
      request("/api/v1/personal/voice/history?limit=10").catch(() => []),
    ]);
    box.replaceChildren();
    if ((!execRows || execRows.length === 0) && (!voiceRows || voiceRows.length === 0)) {
      box.append(el("p", "muted small", "No tool or voice executions recorded yet."));
      return;
    }
    for (const ex of execRows || []) {
      const card = el("div", "pi-card-item");
      const head = el("div", "pi-card-head");
      head.append(
        el("strong", "", `${ex.tool_name} (${ex.permission_decision})`),
        badge(ex.status, toneForStatus(ex.verified ? "done" : (ex.status === "AWAITING_APPROVAL" ? "pending" : "failed"))),
      );
      card.append(
        head,
        el("div", "small", `Request: "${ex.user_request}" · Method: ${ex.verification_method}`),
        el("div", "muted small", `${ex.created_at} · Evidence: ${JSON.stringify(ex.evidence || {})}${ex.error ? " · Error: " + ex.error : ""}`),
      );
      box.append(card);
    }
    for (const h of voiceRows || []) {
      const card = el("div", "pi-card-item");
      const head = el("div", "pi-card-head");
      head.append(
        el("strong", "", `"${h.transcript}"`),
        badge(`${h.tool || h.intent || "cmd"} · ${h.verified ? "verified" : "unverified"}`, h.verified ? "ok" : "warn"),
      );
      card.append(
        head,
        el("div", "small", h.spoken_response ? `Spoken: ${h.spoken_response}` : "Text reply only."),
        el("div", "muted small", `${h.created_at} · mode=${h.input_mode}${h.error ? " · err: " + h.error : ""}`),
      );
      box.append(card);
    }
  }

  qs("#pi-voice-audit-drawer")?.addEventListener("toggle", (e) => {
    if (e.currentTarget?.open) loadVoiceHistory();
  });

  async function loadConversationHistoryUI() {
    const listBox = qs("#pi-conv-list");
    const turnsBox = qs("#pi-conv-turns-view");
    const q = qs("#pi-conv-search")?.value?.trim() || "";
    const convs = await request(`/api/v1/personal/voice/conversations${q ? "?search=" + encodeURIComponent(q) : ""}`).catch(() => []);
    if (listBox) {
      listBox.replaceChildren();
      if (!convs || convs.length === 0) {
        listBox.append(el("p", "muted small", "No saved conversations yet. Start speaking or typing to create one."));
      }
      for (const c of convs || []) {
        const card = el("div", "pi-card-item");
        const head = el("div", "pi-card-head");
        const isCurrent = c.conversation_id === vLoop.conversationId;
        head.append(
          el("strong", "", `${isCurrent ? "[Active] " : ""}${c.title || c.conversation_id}`),
          badge(`${c.turn_count || 0} turn(s)`, isCurrent ? "ok" : "warn"),
        );
        const row = el("div", "pi-row");
        const openBtn = el("button", "note-action", isCurrent ? "Current" : "Open");
        openBtn.type = "button";
        openBtn.disabled = isCurrent;
        openBtn.addEventListener("click", async () => {
          vLoop.conversationId = c.conversation_id;
          localStorage.setItem("marda_active_conv_id", vLoop.conversationId);
          await loadVoiceSection();
        });
        const renBtn = el("button", "note-action", "Rename");
        renBtn.type = "button";
        renBtn.addEventListener("click", async () => {
          const next = window.prompt("Conversation title:", c.title || "");
          if (!next || !next.trim()) return;
          await request(`/api/v1/personal/voice/conversations/${encodeURIComponent(c.conversation_id)}`, {
            method: "PATCH",
            body: JSON.stringify({ title: next.trim() }),
          });
          await loadConversationHistoryUI();
        });
        const delBtn = el("button", "note-action", "Delete");
        delBtn.type = "button";
        delBtn.addEventListener("click", async () => {
          await request(`/api/v1/personal/voice/conversations/${encodeURIComponent(c.conversation_id)}`, {
            method: "DELETE",
          });
          if (vLoop.conversationId === c.conversation_id) {
            vLoop.conversationId = "voice-" + Date.now().toString(36);
            localStorage.setItem("marda_active_conv_id", vLoop.conversationId);
          }
          await loadConversationHistoryUI();
        });
        row.append(openBtn, renBtn, delBtn);
        card.append(head, el("div", "muted small", `Updated: ${c.updated_at || ""}`), row);
        listBox.append(card);
      }
    }
    if (turnsBox) {
      const turns = await request(`/api/v1/personal/voice/conversations/${encodeURIComponent(vLoop.conversationId)}`).catch(() => []);
      turnsBox.replaceChildren();
      if (!turns || turns.length === 0) {
        turnsBox.append(el("p", "muted small", `Thread ${vLoop.conversationId} has no messages yet.`));
      } else {
        for (const t of turns) {
          const card = el("div", "pi-card-item");
          card.append(
            el("strong", "", `You: ${t.user_message}`),
            renderMardaMarkdown(t.assistant_reply),
            el("div", "muted small", `${t.created_at}`),
            buildConversationActionBar({ userText: t.user_message, replyText: t.assistant_reply, audioUrl: "" }),
          );
          turnsBox.append(card);
        }
      }
    }
  }

  function renderAcceptanceCard() {
    const card = qs("#pi-voice-acceptance-card");
    if (!card) return;
    card.replaceChildren();
    const steps = vLoop.acceptanceSteps || [];
    if (steps.length === 0) {
      card.append(el("p", "muted small", "Acceptance checklist loading..."));
      return;
    }
    const idx = Math.max(0, Math.min(steps.length - 1, vLoop.activeStepIdx));
    vLoop.activeStepIdx = idx;
    const step = steps[idx];
    const passedCount = steps.filter((s) => s.status === "passed").length;

    const head = el("div", "pi-card-head");
    head.append(
      el("strong", "", `Step ${idx + 1} of ${steps.length}: ${step.label}`),
      badge(`${step.status} (${passedCount}/${steps.length} passed)`, toneForStatus(step.status === "passed" ? "done" : step.status)),
    );
    card.append(
      head,
      el("div", "pi-card-item", `Speak aloud: "${step.prompt}"`),
      el("div", "muted small", `Expected: ${step.expected}`),
    );
    if (step.transcript || step.tool) {
      card.append(el("div", "small", `Recorded transcript: "${step.transcript}" · Tool: ${step.tool} · Verified: ${step.verified}`));
    }
    const row = el("div", "pi-row");
    const prevBtn = el("button", "note-action", "Previous");
    prevBtn.type = "button";
    prevBtn.disabled = idx === 0;
    prevBtn.addEventListener("click", () => { vLoop.activeStepIdx -= 1; renderAcceptanceCard(); });

    const speakStepBtn = el("button", "button button-primary", "Speak This Command (PTT)");
    speakStepBtn.type = "button";
    speakStepBtn.addEventListener("click", () => {
      unlockAudioOutput();
      startVoiceTurn(false);
    });

    const passBtn = el("button", "note-action", "Mark Passed");
    passBtn.type = "button";
    passBtn.addEventListener("click", async () => {
      const last = vLoop.lastVoiceResult || {};
      await request("/api/v1/personal/voice/acceptance/record", {
        method: "POST",
        body: JSON.stringify({
          step_key: step.step_key,
          status: "passed",
          transcript: last.transcript || step.transcript || "",
          tool: last.tool || step.tool || "",
          verified: Boolean(last.verified ?? true),
          spoken_response: last.reply || "",
          evidence_url: last.media_url || "",
        }),
      });
      await loadAcceptanceChecklist();
      if (vLoop.activeStepIdx < vLoop.acceptanceSteps.length - 1) vLoop.activeStepIdx += 1;
      renderAcceptanceCard();
    });

    const failBtn = el("button", "note-action", "Mark Failed");
    failBtn.type = "button";
    failBtn.addEventListener("click", async () => {
      const last = vLoop.lastVoiceResult || {};
      await request("/api/v1/personal/voice/acceptance/record", {
        method: "POST",
        body: JSON.stringify({
          step_key: step.step_key,
          status: "failed",
          transcript: last.transcript || "",
          tool: last.tool || "",
          verified: false,
          spoken_response: last.reply || "",
          notes: "Owner marked failed during spoken check.",
        }),
      });
      await loadAcceptanceChecklist();
    });

    const nextBtn = el("button", "note-action", "Next");
    nextBtn.type = "button";
    nextBtn.disabled = idx >= steps.length - 1;
    nextBtn.addEventListener("click", () => { vLoop.activeStepIdx += 1; renderAcceptanceCard(); });

    row.append(prevBtn, speakStepBtn, passBtn, failBtn, nextBtn);
    card.append(row);
  }

  async function loadAcceptanceChecklist() {
    vLoop.acceptanceSteps = await request("/api/v1/personal/voice/acceptance").catch(() => []);
    renderAcceptanceCard();
  }

  function resumeListeningAfterTurn() {
    vLoop.inFlightTurn = false;
    vLoop.activeAbort = null;
    if (!vLoop.sessionActive || vLoop.stoppedManually) {
      setVoiceState("IDLE", "Voice conversation ended. Microphone stopped.");
      return;
    }
    if (vLoop.muted) {
      setVoiceState("IDLE", "Microphone muted — click Unmute Microphone to continue listening.");
      return;
    }
    if (hasLiveMicTrack()) {
      setVoiceState("LISTENING", "Listening hands-free — speak your next instruction anytime.");
    } else {
      recoverMicStream();
    }
  }

  async function executeVoiceTranscript(transcript, inputMode = "continuous_voice", audioDuration = 0.0, abortSignal = null) {
    const clean = (transcript || "").trim();
    if (qs("#pi-voice-transcript")) qs("#pi-voice-transcript").value = clean;
    if (qs("#pi-voice-live-interim")) qs("#pi-voice-live-interim").textContent = `You said: "${clean}"`;
    if (isStopSpeakingPhrase(clean)) {
      stopAllAudioPlayback(true);
      stopAlarmRing({ notifyServer: true });
      await request("/api/v1/personal/voice/stop-speaking", { method: "POST" }).catch(() => null);
      if (qs("#pi-voice-live-interim")) qs("#pi-voice-live-interim").textContent = "Stopped speaking — listening.";
      resumeListeningAfterTurn();
      return;
    }
    const interruptedCtx = vLoop.pendingInterruptedReply || "";
    vLoop.pendingInterruptedReply = "";

    setVoiceState("THINKING", `Understanding: "${clean}"`);
    const speakerName = qs("#pi-voice-speaker-select")?.value || "";
    const voiceName = qs("#pi-voice-voice-select")?.value || "";
    const micName = qs("#pi-voice-mic-select")?.value || "";
    const speakReply = Boolean(qs("#pi-voice-speak-reply")?.checked);

    const res = await request("/api/v1/personal/voice/command", {
      method: "POST",
      signal: abortSignal || undefined,
      body: JSON.stringify({
        transcript: clean,
        speak_reply: speakReply,
        generate_audio: speakReply,
        server_playback: false,
        speaker_name: speakerName,
        voice_name: voiceName,
        mic_device: micName,
        audio_duration: audioDuration,
        input_mode: inputMode,
        conversation_id: vLoop.conversationId,
        defer_ui_speech: false,
        interrupted_reply: interruptedCtx,
      }),
    });
    renderVoiceResult(res);

    const textToSpeak = sanitizeSpeechTextJs(res.reply || "");
    const preGenAudio = res.audio || null;

    if (res.ui_action === "stop_speaking") {
      stopAllAudioPlayback(true);
      await request("/api/v1/personal/voice/stop-speaking", { method: "POST" }).catch(() => null);
    } else if (speakReply && textToSpeak) {
      await playMardaSpeech(textToSpeak, preGenAudio, res.log_id || "");
    }
    const syncHints = res.sync_hints || res.data?.sync_hints || {};
    if (typeof window.mardaRefreshRelatedSections === "function" && Array.isArray(syncHints.refresh_sections) && syncHints.refresh_sections.length > 0) {
      window.mardaRefreshRelatedSections(syncHints.refresh_sections).catch(() => null);
    }
    Promise.all([loadApprovals(), loadVoiceHistory(), renderSnapshotsGallery(), loadConversationHistoryUI()]).catch(() => null);

    if (res.ui_action === "stop_listening") {
      await endVoiceConversation(false, "Session ended by voice command.");
      return;
    }
    resumeListeningAfterTurn();
  }

  async function processCapturedUtterance(floatSamples, sampleRate, durationSec) {
    if (vLoop.inFlightTurn) return;
    vLoop.inFlightTurn = true;
    const controller = new AbortController();
    vLoop.activeAbort = controller;
    setVoiceState("TRANSCRIBING", `Transcribing ${durationSec.toFixed(1)}s speech segment...`);
    try {
      const wavB64 = encodePcm16WavBase64(floatSamples, sampleRate || 48000);
      const trRes = await request("/api/v1/personal/voice/transcribe", {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({
          audio_base64: wavB64,
          execute_command: false,
          ephemeral: true,
        }),
      });
      const tr = trRes.transcription || {};
      const heard = (tr.transcript || "").trim();
      const accepted = tr.accepted !== undefined ? Boolean(tr.accepted) : Boolean(heard);
      if (heard && isStopSpeakingPhrase(heard)) {
        stopAllAudioPlayback(true);
        stopAlarmRing({ notifyServer: true });
        await request("/api/v1/personal/voice/stop-speaking", { method: "POST" }).catch(() => null);
        if (qs("#pi-voice-live-interim")) qs("#pi-voice-live-interim").textContent = "Stopped speaking — listening.";
        resumeListeningAfterTurn();
        return;
      }
      if (!heard || tr.skipped_silence || !accepted) {
        if (tr.needs_clarification && !tr.skipped_silence) {
          const msg = "Sorry, I didn't catch that. Could you repeat?";
          if (qs("#pi-voice-live-interim")) {
            qs("#pi-voice-live-interim").textContent = "Speech unclear — please repeat your instruction.";
          }
          const now = performance.now();
          if (Boolean(qs("#pi-voice-speak-reply")?.checked) && (now - vLoop.lastClarifyAt) > 5000) {
            vLoop.lastClarifyAt = now;
            await playMardaSpeech(msg);
          }
        }
        resumeListeningAfterTurn();
        return;
      }
      if ((performance.now() - vLoop.playbackEndedAt) < 4000 && isLikelySelfEcho(heard, vLoop.lastSpokenText)) {
        resumeListeningAfterTurn();
        return;
      }
      await executeVoiceTranscript(heard, "continuous_voice", durationSec, controller.signal);
    } catch (err) {
      if (err?.name === "AbortError" || vLoop.speechInterrupted) {
        vLoop.inFlightTurn = false;
        vLoop.activeAbort = null;
        return;
      }
      setVoiceState("ERROR", `Voice turn error: ${err?.message || err}`);
      setTimeout(() => {
        if (vLoop.sessionActive && !vLoop.stoppedManually) resumeListeningAfterTurn();
        else vLoop.inFlightTurn = false;
      }, 900);
    }
  }

  function handleBargeInInterruption() {
    if (vLoop.state !== "SPEAKING" && !vLoop.inFlightTurn) return;
    if (vLoop.currentSpokenText) {
      vLoop.pendingInterruptedReply = vLoop.currentSpokenText;
    }
    setVoiceState("INTERRUPTED", "Interruption detected — listening to your new instruction...");
    stopAllAudioPlayback(true);
    request("/api/v1/personal/voice/stop-speaking", { method: "POST" }).catch(() => null);
    if (vLoop.activeAbort) {
      try { vLoop.activeAbort.abort(); } catch { /* ignore */ }
      vLoop.activeAbort = null;
    }
    vLoop.inFlightTurn = false;
    vLoop.speechActive = true;
    vLoop.speechStartAt = performance.now() - 300;
    vLoop.silenceSince = 0;
    vLoop.bargeInSince = 0;
    vLoop.utteranceChunks = vLoop.ringBuffer.map((c) => new Float32Array(c));
    setVoiceState("SPEECH_DETECTED", "Interrupted MARDA — speak your instruction...");
  }

  async function openContinuousAudioPipeline() {
    if (!navigator.mediaDevices?.getUserMedia) {
      setVoiceState("ERROR", "Browser getUserMedia audio API is unavailable.");
      return false;
    }
    stopMicStreamAndMeter();
    const selectedMicId = qs("#pi-voice-mic-select")?.value || "";
    const audioConstraints = {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
      channelCount: 1,
    };
    if (selectedMicId && selectedMicId.startsWith("browser:")) {
      audioConstraints.deviceId = { ideal: selectedMicId.slice(8) };
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: audioConstraints, video: false });
      vLoop.micStream = stream;
      vLoop.recoverAttempts = 0;
      const track = stream.getAudioTracks()[0];
      if (track) {
        track.enabled = !vLoop.muted;
        track.onended = () => {
          if (vLoop.sessionActive && !vLoop.stoppedManually) {
            recoverMicStream();
          }
        };
      }

      const Ctx = window.AudioContext || window.webkitAudioContext;
      const ctx = new Ctx();
      if (ctx.state === "suspended") await ctx.resume().catch(() => null);
      vLoop.audioCtx = ctx;
      vLoop.sampleRate = ctx.sampleRate || 48000;

      const src = ctx.createMediaStreamSource(stream);
      const hp = ctx.createBiquadFilter();
      hp.type = "highpass";
      hp.frequency.value = 110;

      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      const freqBuf = new Uint8Array(analyser.frequencyBinCount);

      const proc = ctx.createScriptProcessor(4096, 1, 1);
      const silentGain = ctx.createGain();
      silentGain.gain.value = 0.0;

      src.connect(hp);
      hp.connect(analyser);
      analyser.connect(proc);
      proc.connect(silentGain);
      silentGain.connect(ctx.destination);

      vLoop.sourceNode = src;
      vLoop.hpFilter = hp;
      vLoop.analyserNode = analyser;
      vLoop.procNode = proc;
      vLoop.gainNode = silentGain;

      const maxRingChunks = Math.max(3, Math.ceil((0.36 * vLoop.sampleRate) / 4096));
      proc.onaudioprocess = (ev) => {
        if (!vLoop.sessionActive || vLoop.stoppedManually) return;
        const input = ev.inputBuffer.getChannelData(0);
        if (vLoop.muted) {
          setMeterUI(0, "Muted");
          return;
        }
        let sumSq = 0;
        for (let i = 0; i < input.length; i += 1) sumSq += input[i] * input[i];
        const rms = Math.sqrt(sumSq / input.length);
        const voiceRatio = computeVoiceBandRatio(analyser, freqBuf, vLoop.sampleRate);
        const pct = Math.min(100, Math.round(rms * 300));
        setMeterUI(pct, vLoop.state === "SPEECH_DETECTED" ? `Speaking (${pct}%)` : `Live Mic (${pct}%)`);

        // Keep continuous short pre-speech ring buffer (~360ms)
        vLoop.ringBuffer.push(new Float32Array(input));
        if (vLoop.ringBuffer.length > maxRingChunks) vLoop.ringBuffer.shift();

        const now = performance.now();

        // Allow human interruption while MARDA is speaking (responsive AEC-aware barge-in)
        if (vLoop.state === "SPEAKING") {
          if ((now - vLoop.playbackStartedAt) > 250 && rms > Math.max(vLoop.noiseFloor * 3.0, 0.024) && voiceRatio > 0.22) {
            if (!vLoop.bargeInSince) vLoop.bargeInSince = now;
            if ((now - vLoop.bargeInSince) >= 160) {
              handleBargeInInterruption();
            }
          } else {
            vLoop.bargeInSince = 0;
          }
          return;
        }

        if (vLoop.inFlightTurn) return;

        // Active speech segmentation state machine
        if (vLoop.state === "LISTENING") {
          if ((now - vLoop.playbackEndedAt) < 350) return; // Post-TTS acoustic tail cooldown
          const startThresh = Math.max(vLoop.noiseFloor * 3.2, 0.018);
          if (rms > startThresh && voiceRatio > 0.25) {
            if (!vLoop.speechCandidateSince) vLoop.speechCandidateSince = now;
            if ((now - vLoop.speechCandidateSince) >= 220) {
              vLoop.speechActive = true;
              vLoop.speechCandidateSince = 0;
              vLoop.speechStartAt = now - 320;
              vLoop.silenceSince = 0;
              vLoop.voicedChunkCount = 2;
              vLoop.utteranceChunks = vLoop.ringBuffer.map((c) => new Float32Array(c));
              setVoiceState("SPEECH_DETECTED", "Speech detected — keep speaking naturally...");
            }
          } else {
            vLoop.speechCandidateSince = 0;
            vLoop.noiseFloor = Math.max(0.002, Math.min(0.020, vLoop.noiseFloor * 0.96 + Math.min(rms, 0.020) * 0.04));
          }
          return;
        }

        if (vLoop.state === "SPEECH_DETECTED" && vLoop.speechActive) {
          vLoop.utteranceChunks.push(new Float32Array(input));
          const keepThresh = Math.max(vLoop.noiseFloor * 2.4, 0.014);
          if (rms > keepThresh && voiceRatio > 0.20) {
            vLoop.silenceSince = 0;
            vLoop.voicedChunkCount += 1;
          } else if (!vLoop.silenceSince) {
            vLoop.silenceSince = now;
          }
          const silentMs = vLoop.silenceSince ? (now - vLoop.silenceSince) : 0;
          const totalMs = now - vLoop.speechStartAt;
          const hangMs = totalMs > 3500 ? 850 : 1150;
          if ((vLoop.silenceSince && silentMs >= hangMs) || totalMs >= 14000) {
            const chunks = vLoop.utteranceChunks;
            const voicedChunks = vLoop.voicedChunkCount;
            resetSegmentBuffers();
            const merged = mergeFloatChunks(chunks);
            const durSec = Math.round((merged.length / vLoop.sampleRate) * 100) / 100;
            if (durSec < 0.40 || voicedChunks < 3) {
              setVoiceState("LISTENING", "Listening hands-free...");
              return;
            }
            processCapturedUtterance(merged, vLoop.sampleRate, durSec);
          }
        }
      };

      await updatePermissionBanner();
      return true;
    } catch (err) {
      setVoiceState("ERROR", err?.message || "Failed to open microphone stream.");
      return false;
    }
  }

  async function recoverMicStream() {
    if (!vLoop.sessionActive || vLoop.stoppedManually) return;
    vLoop.recoverAttempts += 1;
    if (vLoop.recoverAttempts > 2) {
      vLoop.sessionActive = false;
      vLoop.continuous = false;
      stopMicStreamAndMeter();
      setVoiceState("ERROR", "Microphone became unavailable after recovery attempts.");
      return;
    }
    setVoiceState("RECOVERING", `Microphone interrupted — recovering stream (attempt ${vLoop.recoverAttempts}/2)...`);
    stopMicStreamAndMeter();
    await new Promise((r) => setTimeout(r, 800));
    if (!vLoop.sessionActive || vLoop.stoppedManually) return;
    const ok = await openContinuousAudioPipeline();
    if (ok && hasLiveMicTrack()) {
      setVoiceState("LISTENING", "Microphone recovered — listening hands-free.");
    } else {
      await recoverMicStream();
    }
  }

  async function startVoiceConversation() {
    unlockAudioOutput();
    const okPerm = await ensureMicPermissionQuietly();
    if (!okPerm) return;
    vLoop.stoppedManually = false;
    vLoop.muted = false;
    vLoop.sessionActive = true;
    vLoop.continuous = true;
    vLoop.inFlightTurn = false;
    setVoiceState("RECOVERING", "Opening continuous microphone stream...");
    const opened = await openContinuousAudioPipeline();
    if (!opened || !hasLiveMicTrack()) {
      vLoop.sessionActive = false;
      vLoop.continuous = false;
      syncVoiceButtons();
      return;
    }
    setVoiceState("LISTENING", "Continuous voice conversation active — speak naturally anytime.");
    showToast("Continuous voice conversation started.");
  }

  async function endVoiceConversation(stopSpeech = true, reasonText = "Conversation ended. Microphone stopped.") {
    vLoop.stoppedManually = true;
    vLoop.sessionActive = false;
    vLoop.continuous = false;
    vLoop.muted = false;
    vLoop.inFlightTurn = false;
    if (vLoop.activeAbort) {
      try { vLoop.activeAbort.abort(); } catch { /* ignore */ }
      vLoop.activeAbort = null;
    }
    if (stopSpeech) {
      stopAllAudioPlayback(false);
      await request("/api/v1/personal/voice/stop-speaking", { method: "POST" }).catch(() => null);
    }
    stopMicStreamAndMeter();
    await request("/api/v1/personal/voice/stop-recording", { method: "POST" }).catch(() => null);
    setVoiceState("IDLE", reasonText);
    if (qs("#pi-voice-live-interim")) qs("#pi-voice-live-interim").textContent = "";
    showToast("Voice conversation ended.");
  }

  function toggleMuteMicrophone() {
    if (!vLoop.sessionActive) return;
    vLoop.muted = !vLoop.muted;
    if (vLoop.micStream) {
      for (const t of vLoop.micStream.getAudioTracks()) t.enabled = !vLoop.muted;
    }
    if (vLoop.muted) {
      resetSegmentBuffers();
      setMeterUI(0, "Muted");
      setVoiceState("IDLE", "Microphone muted — click Unmute Microphone to resume listening.");
    } else if (hasLiveMicTrack()) {
      setVoiceState("LISTENING", "Microphone unmuted — listening hands-free.");
    } else {
      recoverMicStream();
    }
  }

  // Optional 1-turn Push-to-Talk fallback (only used if user opens Diagnostics -> Push-to-Talk)
  async function startVoiceTurn(isContinuous = false) {
    if (isContinuous) {
      return startVoiceConversation();
    }
    if (vLoop.sessionActive) return;
    unlockAudioOutput();
    const okPerm = await ensureMicPermissionQuietly();
    if (!okPerm) return;
    vLoop.stoppedManually = false;
    vLoop.sessionActive = true;
    vLoop.continuous = false;
    vLoop.muted = false;
    const opened = await openContinuousAudioPipeline();
    if (!opened) {
      vLoop.sessionActive = false;
      syncVoiceButtons();
      return;
    }
    setVoiceState("LISTENING", "Push-to-Talk 1-turn listening — speak once...");
    // Automatically end stream right after single utterance finishes
    const watch = setInterval(() => {
      if (!vLoop.sessionActive) { clearInterval(watch); return; }
      if (vLoop.inFlightTurn) {
        clearInterval(watch);
        vLoop.sessionActive = false;
        stopMicStreamAndMeter();
        syncVoiceButtons();
      }
    }, 150);
  }

  async function refreshAudioSelectors(dev) {
    vLoop.lastHardwareStatus = dev;
    const micSel = qs("#pi-voice-mic-select");
    const spkSel = qs("#pi-voice-speaker-select");
    const voiSel = qs("#pi-voice-voice-select");

    let mediaList = [];
    if (navigator.mediaDevices?.enumerateDevices) {
      mediaList = await navigator.mediaDevices.enumerateDevices().catch(() => []);
    }

    if (micSel) {
      const currentMic = micSel.value;
      micSel.replaceChildren();
      for (const m of dev.microphones || []) {
        const opt = el("option", "", `${m} (Windows)`);
        opt.value = m;
        micSel.append(opt);
      }
      for (const d of mediaList.filter((x) => x.kind === "audioinput")) {
        const opt = el("option", "", `${d.label || "Browser Mic (" + d.deviceId.slice(0, 6) + ")"} [Chrome]`);
        opt.value = `browser:${d.deviceId}`;
        micSel.append(opt);
      }
      if (!micSel.options.length) micSel.append(el("option", "", "No microphone detected"));
      else if (currentMic) micSel.value = currentMic;
    }

    if (spkSel) {
      const curSpk = spkSel.value || dev.selected_speaker || "";
      spkSel.replaceChildren();
      for (const d of mediaList.filter((x) => x.kind === "audiooutput")) {
        const opt = el("option", "", `${d.label || "Chrome Speaker (" + d.deviceId.slice(0, 6) + ")"} [Chrome]`);
        opt.value = `sink:${d.deviceId}`;
        spkSel.append(opt);
      }
      for (const s of dev.speakers || []) {
        const opt = el("option", "", `${s} (Windows SAPI5)`);
        opt.value = s;
        spkSel.append(opt);
      }
      if (!spkSel.options.length) spkSel.append(el("option", "", "No speaker detected"));
      else if (curSpk && [...spkSel.options].some((o) => o.value === curSpk)) spkSel.value = curSpk;
    }

    if (voiSel) {
      const curVoi = voiSel.value || dev.selected_voice || "";
      voiSel.replaceChildren();
      for (const v of dev.voices || []) {
        const opt = el("option", "", v);
        opt.value = v;
        voiSel.append(opt);
      }
      if (!voiSel.options.length) voiSel.append(el("option", "", "Default SAPI5 Voice"));
      else if (curVoi) voiSel.value = curVoi;
    }

    await updatePermissionBanner();
    if (!dev.microphone_available) {
      setVoiceState("ERROR", "No Windows microphone input device detected.");
    } else if (!dev.audio_output_available) {
      setVoiceState("ERROR", "No Windows speaker output device detected.");
    } else if (vLoop.state === "ERROR" && !vLoop.sessionActive) {
      setVoiceState("IDLE", "Audio devices connected — click Start Voice Conversation to talk hands-free.");
    }
  }

  async function loadVoiceSection() {
    const [dev, gemini] = await Promise.all([
      request("/api/v1/personal/voice/devices?refresh=true"),
      request("/api/v1/personal/ai/gemini-status").catch(() => null),
    ]);
    await refreshAudioSelectors(dev);
    const vBox = qs("#pi-voice-status");
    if (vBox) {
      const geminiBadge = gemini?.connected
        ? badge(`Gemini: Connected (${gemini.active_model} · ${gemini.tools_registered || 0} tools)`, "ok")
        : badge(`Gemini: ${gemini?.configured ? "Offline" : "Unconfigured"}${gemini?.error ? " — " + gemini.error : ""}`, gemini?.configured ? "danger" : "warn");
      const badgeRow = el("div", "marda-voice-badges");
      badgeRow.append(
        badge(dev.voice_runtime?.status || "partial", toneForStatus(dev.voice_runtime?.status || "partial")),
        geminiBadge,
      );
      const hwDetails = el("details", "pi-details");
      hwDetails.append(
        el("summary", "", "Hardware & Runtime Details"),
        el("p", "small", dev.voice_runtime?.message || ""),
        el("div", "muted small", `Cameras: ${(dev.cameras || []).join(", ") || "none"} · Microphones: ${(dev.microphones || []).join(", ") || "none"}`),
        el("div", "muted small", `Speakers: ${(dev.speakers || []).join(", ") || "none"} · TTS: ${dev.offline_tts?.engine || "unavailable"} · STT: ${(dev.offline_stt?.recognizers || []).join("; ") || "unavailable"}`),
        el("div", "muted small", `Active Conversation Thread: ${vLoop.conversationId}`),
      );
      vBox.replaceChildren(badgeRow, hwDetails);
    }
    syncVoiceButtons();
    await Promise.all([renderSnapshotsGallery(), loadVoiceHistory(), loadAcceptanceChecklist(), loadConversationHistoryUI()]);
  }

  qs("#pi-conv-refresh-btn")?.addEventListener("click", () => loadConversationHistoryUI());
  qs("#pi-conv-search")?.addEventListener("input", () => loadConversationHistoryUI());
  qs("#pi-conv-delete-all-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Delete ALL stored conversation threads? Knowledge Library and Long-Term Memory remain untouched.")) return;
    await request("/api/v1/personal/voice/conversations?confirm=true", { method: "DELETE" });
    vLoop.conversationId = "voice-" + Date.now().toString(36);
    localStorage.setItem("marda_active_conv_id", vLoop.conversationId);
    await loadVoiceSection();
    showToast("All conversation threads deleted.");
  });

  if (navigator.mediaDevices?.addEventListener) {
    navigator.mediaDevices.addEventListener("devicechange", async () => {
      try {
        const dev = await request("/api/v1/personal/voice/devices?refresh=true");
        await refreshAudioSelectors(dev);
      } catch {
        // ignore outside active session
      }
    });
  }

  for (const selId of ["#pi-voice-mic-select", "#pi-voice-speaker-select", "#pi-voice-voice-select"]) {
    qs(selId)?.addEventListener("change", async () => {
      await request("/api/v1/personal/voice/devices/select", {
        method: "POST",
        body: JSON.stringify({
          mic_name: qs("#pi-voice-mic-select")?.value || null,
          speaker_name: (qs("#pi-voice-speaker-select")?.value || "").replace(/^sink:/, "") || null,
          voice_name: qs("#pi-voice-voice-select")?.value || null,
        }),
      }).catch(() => null);
      if (selId === "#pi-voice-mic-select" && vLoop.sessionActive && !vLoop.stoppedManually) {
        await openContinuousAudioPipeline();
        if (hasLiveMicTrack() && !vLoop.muted) setVoiceState("LISTENING", "Switched microphone — listening hands-free.");
      }
    });
  }

  qs("#pi-voice-new-conv-btn")?.addEventListener("click", async () => {
    vLoop.conversationId = "voice-" + Date.now().toString(36);
    localStorage.setItem("marda_active_conv_id", vLoop.conversationId);
    const out = qs("#pi-voice-result");
    if (out) out.replaceChildren(el("p", "muted small", `Started fresh Gemini conversation thread: ${vLoop.conversationId}`));
    setVoiceState(vLoop.sessionActive && !vLoop.muted ? "LISTENING" : "IDLE", `New Gemini conversation thread (${vLoop.conversationId}).`);
    await loadVoiceSection().catch(() => null);
    showToast("Started fresh Gemini conversation.");
  });

  qs("#pi-voice-start-conv-btn")?.addEventListener("click", () => startVoiceConversation());
  qs("#pi-voice-end-conv-btn")?.addEventListener("click", () => endVoiceConversation(true));
  qs("#pi-voice-mute-btn")?.addEventListener("click", () => toggleMuteMicrophone());
  qs("#pi-voice-ptt-btn")?.addEventListener("click", () => startVoiceTurn(false));

  qs("#pi-voice-interrupt-btn")?.addEventListener("click", async () => {
    stopAllAudioPlayback(true);
    const res = await request("/api/v1/personal/voice/stop-speaking", { method: "POST" }).catch(() => ({ was_speaking: false }));
    if (vLoop.sessionActive && !vLoop.muted && hasLiveMicTrack()) {
      setVoiceState("LISTENING", "Speech interrupted — listening for your instruction...");
    } else {
      setVoiceState("IDLE", "Speech interrupted.");
    }
    showToast(res.was_speaking ? "Speech interrupted." : "Stopped audio playback.");
  });

  qs("#pi-voice-test-mic-btn")?.addEventListener("click", async () => {
    unlockAudioOutput();
    setVoiceState("RECOVERING", "Testing physical microphone capture (2s)...");
    const res = await request("/api/v1/personal/voice/test-microphone", {
      method: "POST",
      body: JSON.stringify({ duration_seconds: 2.0 }),
    });
    setVoiceState(res.ok ? (vLoop.sessionActive ? "LISTENING" : "IDLE") : "ERROR", res.message || res.error || "Microphone check complete.");
    showToast(res.message || res.error);
  });

  qs("#pi-voice-test-speaker-btn")?.addEventListener("click", async () => {
    unlockAudioOutput();
    const speakerName = (qs("#pi-voice-speaker-select")?.value || "").replace(/^sink:/, "");
    const playbackMode = qs("#pi-voice-playback-mode")?.value || "browser_audio";
    setVoiceState("SPEAKING", "Testing speaker audio playback...");
    const res = await request("/api/v1/personal/voice/test-speaker", {
      method: "POST",
      body: JSON.stringify({ speaker_name: speakerName, play_on_server: playbackMode === "server_sapi5" }),
    });
    if (playbackMode !== "server_sapi5" && res.audio?.ok) {
      const playRes = await playMardaSpeech("Yes, MARDA speaker audio playback is working.", res.audio, "");
      if (playRes.played) {
        resumeListeningAfterTurn();
        showToast(`Speaker test played (${res.audio.duration_seconds}s WAV).`);
      } else {
        setVoiceState("ERROR", playRes.error || "Audio element did not play.");
        showToast(`Speaker error: ${playRes.error}`);
      }
    } else {
      resumeListeningAfterTurn();
      showToast(res.spoken ? `Speaker test audible on ${res.speaker}` : `Speaker error: ${res.error}`);
    }
  });

  qs("#pi-voice-local-rec-btn")?.addEventListener("click", async () => {
    unlockAudioOutput();
    setVoiceState("TRANSCRIBING", "Recording 4s directly via Windows microphone...");
    const res = await request("/api/v1/personal/voice/record", {
      method: "POST",
      body: JSON.stringify({
        duration_seconds: 4.0,
        execute_command: true,
        speak_reply: false,
      }),
    });
    const txt = res.transcription?.transcript || "";
    if (qs("#pi-voice-transcript") && txt) qs("#pi-voice-transcript").value = txt;
    if (res.command_result) {
      renderVoiceResult(res.command_result);
      if (Boolean(qs("#pi-voice-speak-reply")?.checked) && res.command_result.reply) {
        await playMardaSpeech(res.command_result.reply, res.command_result.audio || null, res.command_result.log_id || "");
      }
      await Promise.all([loadApprovals(), loadVoiceHistory()]).catch(() => null);
    }
    resumeListeningAfterTurn();
  });

  qs("#pi-voice-cmd-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    unlockAudioOutput();
    await executeVoiceTranscript(qs("#pi-voice-transcript").value, "text_fallback");
  });

  // ======================================================== Settings & Backups
  async function loadAiUsageSection(refreshOllama = false) {
    try {
      const params = new URLSearchParams();
      const df = qs("#pi-ai-date-from")?.value;
      const dt = qs("#pi-ai-date-to")?.value;
      const prov = qs("#pi-ai-provider")?.value;
      const mod = qs("#pi-ai-model")?.value.trim();
      const feat = qs("#pi-ai-feature")?.value;
      if (df) params.set("date_from", df);
      if (dt) params.set("date_to", dt);
      if (prov) params.set("provider", prov);
      if (mod) params.set("model", mod);
      if (feat) params.set("feature", feat);

      const [aiStatus, usage] = await Promise.all([
        request(`/api/v1/personal/ai/status${refreshOllama ? "?refresh=true" : ""}`),
        request(`/api/v1/personal/ai/usage?${params}`),
      ]);

      const stBox = qs("#pi-ai-status-box");
      if (stBox) {
        stBox.replaceChildren();
        const ol = aiStatus.ollama || {};
        const head = el("div", "pi-card-head");
        head.append(
          el("strong", "", `Active provider: ${aiStatus.active_provider || "none"}`),
          badge(ol.available ? "Ollama online" : "Ollama offline", ol.available ? "ok" : "warn"),
        );
        stBox.append(
          head,
          el("div", "small", ol.reason || "Local inference unavailable."),
          el(
            "div",
            "muted small",
            `SQLite FTS5: ${aiStatus.fts5_enabled ? "enabled" : "disabled"} · Local models: ${(ol.models || []).join(", ") || "none detected"}`,
          ),
        );
      }

      const sumBox = qs("#pi-ai-usage-summary");
      if (sumBox) {
        const s = usage.summary || {};
        sumBox.replaceChildren(
          el(
            "div",
            "pi-card-item",
            `Requests: ${s.total_requests ?? 0} (local: ${s.local_requests ?? 0}, cloud: ${s.cloud_requests ?? 0}, deterministic: ${s.deterministic_requests ?? 0}) · Tokens in/out/cached: ${s.input_tokens ?? 0}/${s.output_tokens ?? 0}/${s.cached_input_tokens ?? 0} · Est. cost: $${Number(s.estimated_cost_usd ?? 0).toFixed(6)}`,
          ),
        );
      }

      const uList = qs("#pi-ai-usage-list");
      if (uList) {
        uList.replaceChildren();
        const rows = usage.items || [];
        if (rows.length === 0) {
          uList.append(el("p", "muted small", "No matching AI usage entries recorded yet."));
        }
        for (const r of rows.slice(0, 40)) {
          const card = el("div", "pi-card-item");
          const h = el("div", "pi-card-head");
          h.append(
            el("strong", "", `${r.provider}${r.model ? " · " + r.model : ""} [${r.feature}]`),
            badge(r.status, toneForStatus(r.status === "completed" ? "done" : r.status)),
          );
          card.append(
            h,
            el(
              "div",
              "muted small",
              `${r.created_at} · ${r.tier || "STANDARD"} · in ${r.input_tokens} / out ${r.output_tokens} / cached ${r.cached_input_tokens} (${r.token_source}) · $${Number(r.estimated_cost_usd || 0).toFixed(6)} · ${Math.round(r.latency_ms || 0)} ms`,
            ),
          );
          uList.append(card);
        }
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  qs("#pi-ai-refresh-btn")?.addEventListener("click", () => loadAiUsageSection(true));
  qs("#pi-ai-clear-usage-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Clear all AI token & cost usage history?")) return;
    const res = await request("/api/v1/personal/ai-usage/clear", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} AI usage entry(ies).`);
    await loadAiUsageSection(false);
  });
  qs("#pi-ai-filter-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    loadAiUsageSection(false);
  });

  function fmtBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  async function loadMemoryManager() {
    const listBox = qs("#pi-mem-list");
    if (!listBox) return;
    const q = qs("#pi-mem-search")?.value?.trim() || "";
    const mems = await request(`/api/v1/personal/memory${q ? "?query=" + encodeURIComponent(q) : ""}`).catch(() => []);
    listBox.replaceChildren();
    if (!mems || mems.length === 0) {
      listBox.append(el("p", "muted small", "No curated long-term memories stored yet."));
      return;
    }
    for (const m of mems) {
      const card = el("div", "pi-card-item");
      const head = el("div", "pi-card-head");
      const originLabel = m.origin_type === "ai_inference" ? "AI Inference" : "Confirmed Fact";
      head.append(
        el("strong", "", `[${m.topic}] ${originLabel}`),
        badge(m.origin_type, m.origin_type === "ai_inference" ? "warn" : "ok"),
      );
      const row = el("div", "pi-row");
      const editBtn = el("button", "note-action", "Edit");
      editBtn.type = "button";
      editBtn.addEventListener("click", async () => {
        const next = window.prompt("Edit memory content:", m.content);
        if (!next || !next.trim()) return;
        await request(`/api/v1/personal/memory/${m.id}`, {
          method: "PATCH",
          body: JSON.stringify({ content: next.trim() }),
        });
        await Promise.all([loadMemoryManager(), loadStorageManagement()]);
      });
      const delBtn = el("button", "note-action", "Delete");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        await request(`/api/v1/personal/memory/${m.id}`, { method: "DELETE" });
        await Promise.all([loadMemoryManager(), loadStorageManagement()]);
      });
      row.append(editBtn, delBtn);
      card.append(
        head,
        el("p", "small", m.content),
        el("div", "muted small", `Source: ${m.source_conversation_id || "manual"} · Updated: ${m.updated_at}`),
        row,
      );
      listBox.append(card);
    }
  }

  async function loadStorageManagement() {
    const box = qs("#pi-storage-summary-box");
    if (!box) return;
    const s = await request("/api/v1/personal/storage/summary").catch(() => null);
    box.replaceChildren();
    if (!s) {
      box.append(el("p", "muted small", "Unable to load storage summary."));
      return;
    }
    const items = [
      ["Conversation History", `${s.conversation_history?.conversations || 0} threads (${s.conversation_history?.turns || 0} turns) · ${fmtBytes(s.conversation_history?.estimated_bytes)}`],
      ["Long-Term Memory", `${s.long_term_memory?.count || 0} memories · ${fmtBytes(s.long_term_memory?.estimated_bytes)}`],
      ["Knowledge Library", `${s.knowledge_library?.count || 0} items · ${fmtBytes(s.knowledge_library?.estimated_bytes)}`],
      ["Saved Media & Screenshots", `${s.saved_media?.count || 0} items (${s.saved_media?.disk_files || 0} files) · ${fmtBytes(s.saved_media?.bytes)}`],
      ["Temporary Captures", `${s.temporary_media?.count || 0} items (${s.temporary_media?.disk_files || 0} files) · ${fmtBytes(s.temporary_media?.bytes)} · Retention ${s.retention?.temp_capture_retention_hours || 24}h`],
      ["Voice & TTS Recordings", `${s.voice_recordings?.disk_files || 0} temp files · ${fmtBytes(s.voice_recordings?.bytes)} · Retention ${s.retention?.temp_voice_retention_hours || 2}h`],
      ["Logs & Execution Audit", `${s.logs_and_audit?.audit_records || 0} tool audits, ${s.logs_and_audit?.log_files || 0} logs · ${fmtBytes(s.logs_and_audit?.bytes)}`],
      ["SQLite Database", `${fmtBytes(s.database?.bytes)} (${s.database?.path || ""})`],
      ["Total MARDA Disk Usage", `${fmtBytes(s.total_marda_bytes)}`],
    ];
    for (const [label, detail] of items) {
      const card = el("div", "pi-card-item");
      card.append(el("strong", "", label), el("div", "muted small", detail));
      box.append(card);
    }
  }

  qs("#pi-mem-add-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/personal/memory", {
        method: "POST",
        body: JSON.stringify({
          content: qs("#pi-mem-content").value,
          topic: qs("#pi-mem-topic").value || "general",
          origin_type: qs("#pi-mem-origin").value || "confirmed_user_fact",
        }),
      });
      qs("#pi-mem-content").value = "";
      showToast("Saved long-term memory.");
      await Promise.all([loadMemoryManager(), loadStorageManagement()]);
    } catch (err) {
      showToast(err.message);
    }
  });
  qs("#pi-mem-search")?.addEventListener("input", () => loadMemoryManager());
  qs("#pi-mem-forget-topic-btn")?.addEventListener("click", async () => {
    const topic = qs("#pi-mem-search")?.value?.trim();
    if (!topic) { showToast("Enter a topic or keyword in the search box to forget."); return; }
    const res = await request("/api/v1/personal/memory/forget-topic", {
      method: "POST",
      body: JSON.stringify({ topic }),
    });
    showToast(`Forgot ${res.deleted_count || 0} memory item(s) for '${topic}'.`);
    await Promise.all([loadMemoryManager(), loadStorageManagement()]);
  });
  qs("#pi-mem-clear-all-btn")?.addEventListener("click", async () => {
    if (!window.confirm("Clear ALL curated Long-Term Memory items?")) return;
    await request("/api/v1/personal/memory?confirm=true", { method: "DELETE" });
    showToast("Cleared all long-term memories.");
    await Promise.all([loadMemoryManager(), loadStorageManagement()]);
  });
  qs("#pi-st-refresh-btn")?.addEventListener("click", () => loadStorageManagement());
  for (const [btnId, cat, needConfirm] of [
    ["#pi-st-clear-expired", "expired_temp", false],
    ["#pi-st-clear-temp-cap", "temp_captures", false],
    ["#pi-st-clear-temp-voice", "temp_voice", false],
    ["#pi-st-clear-convs", "conversations", true],
    ["#pi-st-clear-mem", "memories", true],
  ]) {
    qs(btnId)?.addEventListener("click", async () => {
      if (needConfirm && !window.confirm(`Confirm deleting all ${cat}? Saved Media and Knowledge Library will NOT be affected.`)) return;
      const res = await request("/api/v1/personal/storage/cleanup", {
        method: "POST",
        body: JSON.stringify({ category: cat, confirm: needConfirm }),
      });
      showToast(`Storage cleanup (${cat}) finished: ${JSON.stringify(res)}`);
      await Promise.all([loadStorageManagement(), loadMemoryManager(), loadConversationHistoryUI(), renderSnapshotsGallery()]).catch(() => null);
    });
  }

  async function loadSettingsSection() {
    const [cfg, backups] = await Promise.all([
      request("/api/v1/personal/settings"),
      request("/api/v1/personal/system/backups"),
    ]);
    await Promise.all([loadAiUsageSection(false), loadMemoryManager(), loadStorageManagement(), loadStartupCard()]);
    if (qs("#pi-set-tz")) qs("#pi-set-tz").value = cfg.timezone || "UTC";
    if (qs("#pi-set-work-start")) qs("#pi-set-work-start").value = cfg.work_start || "09:00";
    if (qs("#pi-set-work-end")) qs("#pi-set-work-end").value = cfg.work_end || "18:00";
    if (qs("#pi-set-retention")) qs("#pi-set-retention").value = cfg.knowledge_retention_days || "";
    if (qs("#pi-set-temp-cap-hrs")) qs("#pi-set-temp-cap-hrs").value = cfg.temp_capture_retention_hours || "24";
    if (qs("#pi-set-temp-voice-hrs")) qs("#pi-set-temp-voice-hrs").value = cfg.temp_voice_retention_hours || "2";
    if (qs("#pi-set-alarm-enabled")) qs("#pi-set-alarm-enabled").checked = String(cfg.alarm_enabled ?? "true") !== "false";
    if (qs("#pi-set-alarm-sound")) qs("#pi-set-alarm-sound").value = cfg.alarm_sound || "chime";
    if (qs("#pi-set-alarm-lead-min")) qs("#pi-set-alarm-lead-min").value = cfg.alarm_ending_lead_minutes || "5";
    if (qs("#pi-set-alarm-repeat")) qs("#pi-set-alarm-repeat").checked = String(cfg.alarm_ring_repeat ?? "true") !== "false";
    if (qs("#pi-set-alarm-desktop-beep")) qs("#pi-set-alarm-desktop-beep").checked = String(cfg.alarm_desktop_beep ?? "true") !== "false";
    if (qs("#pi-set-alarm-voice")) qs("#pi-set-alarm-voice").checked = String(cfg.alarm_voice_announce ?? "false") === "true";
    syncAlarmStateFromSettings(cfg);

    const bList = qs("#pi-backup-list");
    if (bList) {
      bList.replaceChildren();
      if (backups.length === 0) bList.append(el("p", "muted small", "No backups yet."));
      for (const b of backups) {
        const card = el("div", "pi-card-item");
        card.append(el("strong", "", b.name), el("div", "muted small", fmtBytes(b.size_bytes)));
        const rBtn = el("button", "note-action", "Restore");
        rBtn.type = "button";
        rBtn.addEventListener("click", async () => {
          if (!window.confirm(`Restore database from ${b.name}? A pre-restore safety backup will be created first.`)) return;
          const res = await request("/api/v1/personal/system/restore", {
            method: "POST",
            body: JSON.stringify({ backup_name: b.name }),
          });
          showToast(`Restored from ${res.restored_from}.`);
          await loadSettingsSection();
        });
        card.append(rBtn);
        bList.append(card);
      }
    }
  }

  qs("#pi-settings-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await request("/api/v1/personal/settings", {
        method: "PUT",
        body: JSON.stringify({
          values: {
            timezone: qs("#pi-set-tz").value,
            work_start: qs("#pi-set-work-start").value,
            work_end: qs("#pi-set-work-end").value,
            knowledge_retention_days: qs("#pi-set-retention").value,
            temp_capture_retention_hours: qs("#pi-set-temp-cap-hrs")?.value || "24",
            temp_voice_retention_hours: qs("#pi-set-temp-voice-hrs")?.value || "2",
            alarm_enabled: qs("#pi-set-alarm-enabled")?.checked ? "true" : "false",
            alarm_sound: qs("#pi-set-alarm-sound")?.value || "chime",
            alarm_ending_lead_minutes: String(Math.max(1, Math.min(120, Number(qs("#pi-set-alarm-lead-min")?.value || 5)))),
            alarm_ring_repeat: qs("#pi-set-alarm-repeat")?.checked ? "true" : "false",
            alarm_desktop_beep: qs("#pi-set-alarm-desktop-beep")?.checked ? "true" : "false",
            alarm_voice_announce: qs("#pi-set-alarm-voice")?.checked ? "true" : "false",
          },
        }),
      });
      syncAlarmStateFromSettings({
        alarm_enabled: qs("#pi-set-alarm-enabled")?.checked ? "true" : "false",
        alarm_sound: qs("#pi-set-alarm-sound")?.value || "chime",
        alarm_ending_lead_minutes: qs("#pi-set-alarm-lead-min")?.value || "5",
        alarm_ring_repeat: qs("#pi-set-alarm-repeat")?.checked ? "true" : "false",
        alarm_desktop_beep: qs("#pi-set-alarm-desktop-beep")?.checked ? "true" : "false",
        alarm_voice_announce: qs("#pi-set-alarm-voice")?.checked ? "true" : "false",
      });
      showToast("Settings saved.");
    } catch (err) {
      showToast(err.message);
    }
  });

  qs("#pi-backup-now")?.addEventListener("click", async () => {
    const res = await request("/api/v1/personal/system/backup", { method: "POST", body: JSON.stringify({}) });
    showToast(`Backup created: ${res.name} (${res.integrity})`);
    await loadSettingsSection();
  });

  async function loadStartupCard() {
    const box = qs("#pi-startup-box");
    const btn = qs("#pi-startup-toggle-btn");
    if (!box || !btn) return;
    try {
      const st = await request("/api/v1/personal/system/startup");
      box.replaceChildren();
      box.append(
        el("div", "small", `Start at Windows Login: ${st.enabled ? "ENABLED (Silent System Tray · Ctrl+Alt+M)" : "DISABLED"}`),
        el("div", "small", `Seamless Local Login: ${st.local_auto_login ? "ENABLED (no daily token needed)" : "OFF (bootstrap token required)"}`),
      );
      btn.textContent = st.enabled ? "Disable Start at Windows Login" : "Enable Start at Windows Login";
      btn.dataset.enabled = st.enabled ? "1" : "0";
    } catch (err) {
      box.replaceChildren(el("p", "muted small", `Could not read startup status: ${err.message}`));
    }
  }

  qs("#pi-startup-toggle-btn")?.addEventListener("click", async (e) => {
    const currentlyEnabled = e.currentTarget.dataset.enabled === "1";
    e.currentTarget.disabled = true;
    try {
      const res = await request("/api/v1/personal/system/startup", {
        method: "POST",
        body: JSON.stringify({ enabled: !currentlyEnabled }),
      });
      showToast(res.enabled ? "MARDA will start automatically with Windows." : "Removed MARDA from Windows startup.");
      await loadStartupCard();
    } catch (err) {
      showToast(`Startup toggle error: ${err.message}`);
    } finally {
      e.currentTarget.disabled = false;
    }
  });

  // ============================================= In-Tab AI Copilot & Form Assist
  const TAB_COPILOT_CONFIG = {
    overview: {
      label: "MARDA AI · Overview",
      placeholder: "Ask MARDA AI for today's briefing, schedule overview, overdue tasks, or quick actions...",
      chips: [
        "Show my daily plan for today",
        "Show tasks overdue this week",
        "Summarize my notifications",
      ],
    },
    planner: {
      label: "MARDA AI · Daily Planner",
      placeholder: "Ask AI to plan your day, allocate project focus hours, or reschedule overdue tasks...",
      chips: [
        "Plan my work for today and propose free focus blocks",
        "Plan my work for tomorrow",
        "Show my weekly plan",
        "Show tasks overdue this week",
      ],
    },
    calendar: {
      label: "MARDA AI · Calendar & Scheduling",
      placeholder: "Ask AI to check today's events, find free time, schedule a meeting, or fill the event form below...",
      chips: [
        "List my upcoming calendar events this week",
        "Propose focus blocks for today's free slots",
        "Create a 1-hour project review event tomorrow at 10am",
      ],
    },
    tasks: {
      label: "MARDA AI · Tasks",
      placeholder: "Ask AI to create tasks, list high-priority work, reschedule a task, or draft the form below...",
      chips: [
        "List my pending tasks",
        "Show tasks overdue this week",
        "Create a high priority task to review weekly goals by tomorrow 5pm",
      ],
    },
    reminders: {
      label: "MARDA AI · Reminders",
      placeholder: "Ask AI to schedule a reminder or draft details in the form below...",
      chips: [
        "Remind me tomorrow at 9am to check daily priorities",
        "List my tasks and events for today",
      ],
    },
    projects: {
      label: "MARDA AI · Projects",
      placeholder: "Ask AI to create a project, add milestones, allocate weekly focus hours, or draft the project form...",
      chips: [
        "List all my active projects",
        "Create a project called Q1 Benchmark with 3 milestones",
        "Allocate 3 hours this week to my top project",
      ],
    },
    knowledge: {
      label: "MARDA AI · Knowledge Library",
      placeholder: "Ask AI to search saved knowledge, save an insight, or draft a Knowledge/Note entry...",
      chips: [
        "Search Knowledge Library for recent research",
        "Recall my long-term memories",
      ],
    },
    research: {
      label: "MARDA AI · Research & Trends",
      placeholder: "Ask AI to search Knowledge Library or use 'AI Suggest Query' below to configure a feed...",
      chips: [
        "Search Knowledge Library for AI or wearable sensors",
        "Save a research summary note to Knowledge Library",
      ],
    },
    notifications: {
      label: "MARDA AI · Notifications",
      placeholder: "Ask AI to triage unread alerts, summarize urgent notifications, or turn an alert into a task...",
      chips: [
        "Summarize my unread notifications today",
        "List urgent and high priority notifications",
      ],
    },
    social: {
      label: "MARDA AI · Social Hub & Companies",
      placeholder: "Ask AI about companies, customer reviews, linked emails/social accounts, or draft posts...",
      chips: [
        "List my companies and open customer tickets",
        "Analyze my company reviews, website, and linked social accounts",
        "Summarize urgent unread messages per account",
        "Search my Knowledge Library for post material",
      ],
    },
    automation: {
      label: "MARDA AI · Automation & Routines",
      placeholder: "Ask AI to list routines, run a routine now, or enable/disable an automation...",
      chips: [
        "List my automation routines",
        "Run the Morning Briefing routine now",
      ],
    },
    desktop: {
      label: "MARDA AI · Chrome & Bluetooth",
      placeholder: "Ask AI to open Chrome/Telegram/WhatsApp/Bluetooth, pair a device, or take a screenshot...",
      chips: [
        "Open Bluetooth settings",
        "Check Bluetooth status and paired devices",
        "List currently open desktop windows",
      ],
    },
    voice: {
      label: "MARDA AI · Voice & Devices",
      placeholder: "Ask AI to check mic/speaker/camera devices or speak a test phrase...",
      chips: [
        "Check audio and camera device status",
        "Test speakers",
      ],
    },
    settings: {
      label: "MARDA AI · Settings & Memory",
      placeholder: "Ask AI to inspect memories, forget a topic, or check Bluetooth/device status...",
      chips: [
        "Recall all long-term memories",
        "Check Bluetooth radio status",
      ],
    },
  };

  const FORM_AI_FIELD_MAP = {
    "workspace-task-form": {
      title: "#workspace-task-title",
      description: "#workspace-task-description",
      priority: "#workspace-task-priority",
      due_at: "#workspace-task-due",
      recurrence: "#workspace-task-recurrence",
    },
    "calendar-event-form": {
      title: "#calendar-event-title",
      description: "#calendar-event-description",
      starts_at: "#calendar-event-start",
      ends_at: "#calendar-event-end",
    },
    "reminder-form": {
      title: "#reminder-title",
      description: "#reminder-description",
      scheduled_at: "#reminder-scheduled-at",
      recurrence: "#reminder-recurrence",
    },
    "pi-project-form": {
      name: "#pi-proj-name",
      description: "#pi-proj-desc",
      goals: "#pi-proj-goals",
      priority: "#pi-proj-priority",
      stage: "#pi-proj-stage",
      deadline: "#pi-proj-deadline",
    },
    "pi-kl-form": {
      title: "#pi-kl-title",
      kind: "#pi-kl-kind",
      topic: "#pi-kl-topic",
      content: "#pi-kl-content",
      notes: "#pi-kl-notes",
      tags: "#pi-kl-tags",
    },
    "note-form": {
      title: "#note-title",
      body: "#note-body",
      tags: "#note-tags",
    },
    "pi-research-source-form": {
      kind: "#pi-src-kind",
      label: "#pi-src-label",
      target: "#pi-src-target",
      topic: "#pi-src-topic",
    },
    "social-publish-form": {
      title: "#sh-pub-title",
      content: "#sh-pub-content",
    },
    "social-draft-form": {
      title: "#social-draft-title",
      content: "#social-draft-content",
      hashtags: "#social-draft-hashtags",
    },
    "cd-add-company-form": {
      name: "#cd-new-name",
      website_url: "#cd-new-url",
      industry: "#cd-new-industry",
      brand_color: "#cd-new-color",
      description: "#cd-new-desc",
    },
    "cd-canned-form": {
      short_code: "#cd-canned-code",
      title: "#cd-canned-title",
      content: "#cd-canned-content",
    },
    "cd-sim-intake-form": {
      channel: "#cd-sim-channel",
      rating: "#cd-sim-rating",
      sender_name: "#cd-sim-name",
      sender_email: "#cd-sim-email",
      body: "#cd-sim-body",
    },
  };

  let copilotCollapsed = true;

  function collectActiveFormContext(section) {
    const out = { active_tab: section };
    if (section === "planner") {
      out.selected_date = qs("#pi-plan-date")?.value || "";
      out.alloc_hours = qs("#pi-alloc-hours")?.value || "";
    }
    for (const [formKey, map] of Object.entries(FORM_AI_FIELD_MAP)) {
      const formEl = qs(`#${formKey === "social-publish-form" ? "sh-publish-stage-form" : formKey}`);
      if (!formEl || formEl.closest("main[hidden]")) continue;
      const sample = {};
      for (const [field, sel] of Object.entries(map)) {
        const val = qs(sel)?.value;
        if (val) sample[field] = String(val).slice(0, 180);
      }
      if (Object.keys(sample).length > 0) out[formKey] = sample;
    }
    return out;
  }

  function formatAiValueForInput(inputEl, rawVal) {
    const val = String(rawVal ?? "").trim();
    if (!val || !inputEl) return val;
    if (inputEl.type === "datetime-local") {
      if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(val)) return val;
      const parsed = new Date(val);
      if (!Number.isNaN(parsed.getTime())) {
        const pad = (n) => String(n).padStart(2, "0");
        return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}T${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`;
      }
      const m = val.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/);
      return m ? `${m[1]}T${m[2]}` : val;
    }
    if (inputEl.type === "date") {
      const m = val.match(/^(\d{4}-\d{2}-\d{2})/);
      return m ? m[1] : val;
    }
    if (inputEl.type === "color") {
      return /^#[0-9a-fA-F]{6}$/.test(val) ? val.toLowerCase() : (inputEl.value || "#4f46e5");
    }
    return val;
  }

  function appendInlineMarkdown(parent, text) {
    const str = String(text || "");
    const tokenRe = /(\*\*[^*]+\*\*|\*[^*\n]+\*|`[^`]+`|\[[^\]]+\]\(https?:\/\/[^\s)]+\)|https?:\/\/[^\s<>()]+)/g;
    let lastIdx = 0;
    let match;
    while ((match = tokenRe.exec(str)) !== null) {
      if (match.index > lastIdx) {
        parent.append(document.createTextNode(str.slice(lastIdx, match.index)));
      }
      const tok = match[0];
      if (tok.startsWith("**") && tok.endsWith("**")) {
        const s = document.createElement("strong");
        s.textContent = tok.slice(2, -2);
        parent.append(s);
      } else if (tok.startsWith("*") && tok.endsWith("*")) {
        const em = document.createElement("em");
        em.textContent = tok.slice(1, -1);
        parent.append(em);
      } else if (tok.startsWith("`") && tok.endsWith("`")) {
        const code = document.createElement("code");
        code.className = "marda-md-code";
        code.textContent = tok.slice(1, -1);
        parent.append(code);
      } else if (tok.startsWith("[") && tok.includes("](") && tok.endsWith(")")) {
        const splitAt = tok.indexOf("](");
        const label = tok.slice(1, splitAt);
        const url = tok.slice(splitAt + 2, -1);
        const a = document.createElement("a");
        a.className = "sh-msg-link";
        a.href = url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.textContent = label || url;
        parent.append(a);
      } else if (/^https?:\/\//i.test(tok)) {
        const cleanUrl = tok.replace(/[.,;!?)]+$/, "");
        const trailing = tok.slice(cleanUrl.length);
        const a = document.createElement("a");
        a.className = "sh-msg-link";
        a.href = cleanUrl;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.title = cleanUrl;
        a.textContent = cleanUrl.length > 72 ? `${cleanUrl.slice(0, 60)}…` : cleanUrl;
        parent.append(a);
        if (trailing) parent.append(document.createTextNode(trailing));
      } else {
        parent.append(document.createTextNode(tok));
      }
      lastIdx = match.index + tok.length;
    }
    if (lastIdx < str.length) {
      parent.append(document.createTextNode(str.slice(lastIdx)));
    }
  }

  function renderMardaMarkdown(rawText) {
    const cleaned = String(rawText || "").replace(/\n?\[Executed tools:[\s\S]*$/g, "").trim();
    const wrap = el("div", "marda-md");
    if (!cleaned) {
      wrap.append(el("p", "", "Done."));
      return wrap;
    }
    const lines = cleaned.split(/\r?\n/);
    let listEl = null;
    let listTag = "";
    const flushList = () => {
      if (listEl) {
        wrap.append(listEl);
        listEl = null;
        listTag = "";
      }
    };
    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        flushList();
        continue;
      }
      const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        flushList();
        const h = el("h4", `marda-md-h marda-md-h${hMatch[1].length}`);
        appendInlineMarkdown(h, hMatch[2]);
        wrap.append(h);
        continue;
      }
      const ulMatch = line.match(/^[-*•]\s+(.+)$/);
      if (ulMatch) {
        if (listTag !== "ul") {
          flushList();
          listEl = document.createElement("ul");
          listEl.className = "marda-md-list";
          listTag = "ul";
        }
        const li = document.createElement("li");
        appendInlineMarkdown(li, ulMatch[1]);
        listEl.append(li);
        continue;
      }
      const olMatch = line.match(/^(\d+)\.\s+(.+)$/);
      if (olMatch) {
        if (listTag !== "ol") {
          flushList();
          listEl = document.createElement("ol");
          listEl.className = "marda-md-list";
          listTag = "ol";
        }
        const li = document.createElement("li");
        appendInlineMarkdown(li, olMatch[2]);
        listEl.append(li);
        continue;
      }
      flushList();
      const p = document.createElement("p");
      appendInlineMarkdown(p, line);
      wrap.append(p);
    }
    flushList();
    return wrap;
  }

  window.renderMardaMarkdown = renderMardaMarkdown;

  function buildCopilotTitleSnippet(replyText) {
    const clean = String(replyText || "").replace(/[#*`]/g, "").trim();
    const firstLine = clean.split(/\r?\n/).find((l) => l.trim().length > 4) || "MARDA Follow-up";
    return firstLine.trim().slice(0, 120);
  }

  async function runTabCopilotPrompt(promptText) {
    const text = String(promptText || "").trim();
    const sec = window.mardaActiveSection || "overview";
    const resultBox = qs("#marda-copilot-result");
    const sendBtn = qs("#marda-copilot-send");
    if (!text || !resultBox) return;

    resultBox.hidden = false;
    resultBox.replaceChildren(el("p", "muted small", `Thinking on '${sec}' tab...`));
    if (sendBtn) sendBtn.disabled = true;

    try {
      const res = await request("/api/v1/personal/agent/command", {
        method: "POST",
        body: JSON.stringify({
          message: text,
          conversation_id: `tab-${sec}`,
          active_section: sec,
          page_context: collectActiveFormContext(sec),
        }),
      });
      resultBox.replaceChildren();
      const syncHints = res.sync_hints || res.data?.sync_hints || {};
      const proposals = Array.isArray(res.proposals) ? res.proposals : [];
      const head = el("div", "pi-card-head");
      const statusLabel = proposals.length > 0 ? "Approval Needed" : (res.verified ? "Verified" : "Check Result");
      const okTone = proposals.length > 0 ? "warn" : (res.verified ? "connected" : "danger");
      head.append(el("strong", "small", "MARDA Copilot"), badge(statusLabel, okTone));
      resultBox.append(head);

      const toolResults = Array.isArray(res.data?.tool_results) ? res.data.tool_results : [];
      const toolCalls = Array.isArray(res.data?.tool_calls) ? res.data.tool_calls : [];
      if (toolCalls.length > 0) {
        const pills = el("div", "marda-tool-pills");
        toolCalls.forEach((tc, idx) => {
          const tr = toolResults[idx] || {};
          const icon = tr.verified ? "✓" : (tr.approval_required ? "⏳" : "⚠");
          const cls = tr.verified ? "ok" : (tr.approval_required ? "warn" : "err");
          const pill = el("span", `marda-tool-pill marda-tool-pill-${cls}`, `${icon} ${String(tc.name || "action").replace(/_/g, " ")}`);
          pills.append(pill);
        });
        resultBox.append(pills);
      }

      const cleanReply = String(res.reply || "Done.").replace(/\n?\[Executed tools:[\s\S]*$/g, "").trim();
      resultBox.append(renderMardaMarkdown(cleanReply));

      if (proposals.length > 0) {
        for (const p of proposals) {
          if (!p || !p.id) continue;
          resultBox.append(renderPlannerProposalCard(p));
        }
      }

      // Cross-tab workflow coordination bar (forward / save / publish / jump / copy)
      const fwdBar = el("div", "marda-forward-bar");
      const fwdLabel = el("span", "muted small", "Coordinate:");
      fwdBar.append(fwdLabel);

      const toTaskBtn = el("button", "button button-secondary marda-fwd-btn", "→ Create Task");
      toTaskBtn.type = "button";
      toTaskBtn.addEventListener("click", () => {
        if (typeof window.showMardaSection === "function") window.showMardaSection("tasks");
        const titleEl = qs("#workspace-task-title");
        const descEl = qs("#workspace-task-description");
        if (titleEl) titleEl.value = buildCopilotTitleSnippet(cleanReply);
        if (descEl) descEl.value = cleanReply.slice(0, 3000);
        titleEl?.focus();
        showToast("Task form pre-filled from AI response — review & Save task.");
      });

      const toKnowledgeBtn = el("button", "button button-secondary marda-fwd-btn", "→ Save to Knowledge");
      toKnowledgeBtn.type = "button";
      toKnowledgeBtn.addEventListener("click", async () => {
        toKnowledgeBtn.disabled = true;
        try {
          await request("/api/v1/personal/knowledge", {
            method: "POST",
            body: JSON.stringify({
              title: buildCopilotTitleSnippet(cleanReply),
              kind: "note",
              content: cleanReply,
              summary: cleanReply.slice(0, 400),
              origin: "ai_copilot",
              topic: sec,
              on_duplicate: "merge",
            }),
          });
          showToast("Saved insight into Knowledge Library.");
          if (typeof window.mardaRefreshRelatedSections === "function") {
            await window.mardaRefreshRelatedSections(["knowledge"]);
          }
          toKnowledgeBtn.textContent = "✓ Saved to Knowledge";
        } catch (err) {
          toKnowledgeBtn.disabled = false;
          showToast(err.message);
        }
      });

      const toSocialBtn = el("button", "button button-secondary marda-fwd-btn", "→ Draft Social Post");
      toSocialBtn.type = "button";
      toSocialBtn.addEventListener("click", async () => {
        if (typeof window.showMardaSection === "function") window.showMardaSection("social");
        window.setTimeout(() => {
          document.querySelector('[data-sh-tab="studio"]')?.click();
          const tEl = qs("#social-draft-title");
          const cEl = qs("#social-draft-content");
          if (tEl) tEl.value = buildCopilotTitleSnippet(cleanReply);
          if (cEl) cEl.value = cleanReply.slice(0, 4000);
          tEl?.focus();
          showToast("Social Hub Content Studio pre-filled — stage or publish anytime.");
        }, 120);
      });

      fwdBar.append(toTaskBtn, toKnowledgeBtn, toSocialBtn);

      if (syncHints.focus_date || syncHints.suggested_tab === "calendar" || sec === "planner") {
        const viewDayBtn = el(
          "button",
          "button button-secondary marda-fwd-btn",
          syncHints.focus_date ? `→ View ${syncHints.focus_date}` : "→ Open Calendar",
        );
        viewDayBtn.type = "button";
        viewDayBtn.addEventListener("click", () => {
          const targetTab = syncHints.suggested_tab || (sec === "planner" ? "calendar" : "planner");
          if (typeof window.showMardaSection === "function") window.showMardaSection(targetTab);
        });
        fwdBar.append(viewDayBtn);
      } else if (syncHints.suggested_tab && syncHints.suggested_tab !== sec) {
        const jumpBtn = el("button", "button button-secondary marda-fwd-btn", `→ Open ${syncHints.suggested_tab}`);
        jumpBtn.type = "button";
        jumpBtn.addEventListener("click", () => {
          if (typeof window.showMardaSection === "function") window.showMardaSection(syncHints.suggested_tab);
        });
        fwdBar.append(jumpBtn);
      }

      const copyBtn = el("button", "button button-secondary marda-fwd-btn", "Copy");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", async () => {
        await navigator.clipboard?.writeText(cleanReply).catch(() => null);
        showToast("Copied response.");
      });
      fwdBar.append(copyBtn);
      resultBox.append(fwdBar);

      if (toolResults.length > 0) {
        const det = document.createElement("details");
        det.className = "marda-tool-details";
        const sum = document.createElement("summary");
        sum.textContent = `Inspect execution details (${toolResults.length} action${toolResults.length === 1 ? "" : "s"})`;
        const pre = el("pre", "pi-pre", JSON.stringify(toolResults, null, 2));
        det.append(sum, pre);
        resultBox.append(det);
      }

      // Sync Planner date & affected tabs automatically
      if (syncHints.focus_date && qs("#pi-plan-date")) {
        qs("#pi-plan-date").value = syncHints.focus_date;
        pState.plannerView = "daily";
        document.querySelectorAll("[data-pi-planner-tab]").forEach((b) => {
          b.classList.toggle("active", b.dataset.piPlannerTab === "daily");
        });
      }
      const sectionsToRefresh = Array.isArray(syncHints.refresh_sections) && syncHints.refresh_sections.length > 0
        ? syncHints.refresh_sections
        : [sec];
      if (typeof window.mardaRefreshRelatedSections === "function") {
        await window.mardaRefreshRelatedSections(sectionsToRefresh);
      } else if (typeof window.refreshMardaSection === "function") {
        await window.refreshMardaSection(sec);
      }
      await loadApprovals();
    } catch (err) {
      resultBox.replaceChildren(el("p", "small", `AI request failed: ${err.message}`));
    } finally {
      if (sendBtn) sendBtn.disabled = false;
    }
  }

  window.updateMardaCopilotSection = (section) => {
    const bar = qs("#marda-tab-copilot");
    const toggleBtn = qs("#topbar-ai-copilot-btn");
    if (!bar) return;
    if (section === "assistant") {
      bar.hidden = true;
      if (toggleBtn) toggleBtn.setAttribute("aria-expanded", "false");
      return;
    }
    const cfg = TAB_COPILOT_CONFIG[section] || TAB_COPILOT_CONFIG.overview;
    const badgeEl = qs("#marda-copilot-badge");
    const inputEl = qs("#marda-copilot-input");
    const chipsEl = qs("#marda-copilot-chips");
    if (badgeEl) badgeEl.textContent = cfg.label;
    if (inputEl) inputEl.placeholder = cfg.placeholder;
    if (chipsEl) {
      chipsEl.replaceChildren();
      for (const prompt of cfg.chips || []) {
        const chip = el("button", "button button-secondary marda-copilot-chip", prompt);
        chip.type = "button";
        chip.addEventListener("click", () => runTabCopilotPrompt(prompt));
        chipsEl.append(chip);
      }
    }
    bar.hidden = copilotCollapsed;
    if (toggleBtn) toggleBtn.setAttribute("aria-expanded", String(!copilotCollapsed));
  };

  qs("#marda-copilot-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const inputEl = qs("#marda-copilot-input");
    const text = inputEl?.value || "";
    if (!text.trim()) return;
    inputEl.value = "";
    await runTabCopilotPrompt(text);
  });

  qs("#marda-copilot-close")?.addEventListener("click", () => {
    copilotCollapsed = true;
    const bar = qs("#marda-tab-copilot");
    if (bar) bar.hidden = true;
    qs("#topbar-ai-copilot-btn")?.setAttribute("aria-expanded", "false");
  });

  qs("#topbar-ai-copilot-btn")?.addEventListener("click", () => {
    const sec = window.mardaActiveSection || "overview";
    if (sec === "assistant") {
      showToast("Full AI Assistant is already open on this tab.");
      return;
    }
    copilotCollapsed = !copilotCollapsed;
    window.updateMardaCopilotSection(sec);
    if (!copilotCollapsed) qs("#marda-copilot-input")?.focus();
  });

  document.addEventListener("click", (e) => {
    const trigger = e.target.closest?.("[data-open-copilot]");
    if (!trigger) return;
    const sec = window.mardaActiveSection || "overview";
    copilotCollapsed = false;
    window.updateMardaCopilotSection(sec);
    const bar = qs("#marda-tab-copilot");
    bar?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    qs("#marda-copilot-input")?.focus();
  });

  document.querySelectorAll("[data-ai-write-form]").forEach((triggerBtn) => {
    const targetForm = triggerBtn.dataset.aiWriteForm;
    if (!targetForm || !(targetForm in FORM_AI_FIELD_MAP)) return;

    const panel = el("div", "marda-ai-write-panel");
    panel.hidden = true;
    const promptInput = document.createElement("input");
    promptInput.type = "text";
    promptInput.maxLength = 600;
    promptInput.placeholder = "What should MARDA draft or improve? (e.g. 'Deep work sprint for thesis chapter tomorrow morning')";
    const goBtn = el("button", "button button-primary", "Generate & Fill");
    goBtn.type = "button";
    const closeBtn = el("button", "note-action", "Close");
    closeBtn.type = "button";
    const statusLine = el("div", "muted small", "");
    const ctrlRow = el("div", "pi-row");
    ctrlRow.append(promptInput, goBtn, closeBtn);
    panel.append(ctrlRow, statusLine);

    const anchorParent = triggerBtn.parentElement;
    if (anchorParent) anchorParent.after(panel);

    triggerBtn.addEventListener("click", () => {
      panel.hidden = !panel.hidden;
      if (!panel.hidden) promptInput.focus();
    });
    closeBtn.addEventListener("click", () => {
      panel.hidden = true;
    });

    const executeWrite = async () => {
      const map = FORM_AI_FIELD_MAP[targetForm];
      const currentFields = {};
      for (const [k, sel] of Object.entries(map)) {
        const node = qs(sel);
        if (node && node.value !== undefined && node.value !== null && String(node.value).trim() !== "") {
          currentFields[k] = String(node.value);
        }
      }
      goBtn.disabled = true;
      statusLine.textContent = "Drafting fields with Gemini...";
      try {
        const out = await request("/api/v1/personal/ai/assist-write", {
          method: "POST",
          body: JSON.stringify({
            section: String(window.mardaActiveSection || "overview").trim() || "overview",
            target_form: String(targetForm || "").trim(),
            instruction: String(promptInput.value || "").trim().slice(0, 2000),
            current_fields: currentFields,
          }),
        });
        const fields = out.fields || {};
        let filled = 0;
        for (const [k, v] of Object.entries(fields)) {
          const sel = map[k];
          const node = sel ? qs(sel) : null;
          if (!node || v === undefined || v === null || String(v) === "") continue;
          const formatted = formatAiValueForInput(node, v);
          if (node.tagName === "SELECT") {
            const matchOpt = Array.from(node.options).find((o) => o.value.toLowerCase() === formatted.toLowerCase());
            if (matchOpt) node.value = matchOpt.value;
          } else {
            node.value = formatted;
          }
          node.classList.add("marda-ai-filled");
          window.setTimeout(() => node.classList.remove("marda-ai-filled"), 1600);
          filled += 1;
        }
        statusLine.textContent = out.summary || `Filled ${filled} field(s). Review & click Save.`;
        showToast(out.summary || `AI filled ${filled} field(s) in form.`);
      } catch (err) {
        statusLine.textContent = `Error: ${err.message}`;
        showToast(err.message);
      } finally {
        goBtn.disabled = false;
      }
    };

    goBtn.addEventListener("click", executeWrite);
    promptInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        executeWrite();
      }
    });
  });

  // ===================================== Schedule Alarm & Notification Rings
  const alarmState = {
    enabled: true,
    sound: "chime",
    ending_lead_minutes: 5,
    ring_repeat: true,
    desktop_beep: true,
    voice_announce: false,
    ringing: false,
    activeAlarm: null,
    repeatTimer: null,
    repeatCycles: 0,
    audioCtx: null,
  };

  function syncAlarmStateFromSettings(cfg) {
    if (!cfg || typeof cfg !== "object") return;
    alarmState.enabled = String(cfg.alarm_enabled ?? cfg.enabled ?? "true") !== "false";
    alarmState.sound = String(cfg.alarm_sound ?? cfg.sound ?? "chime").toLowerCase();
    alarmState.ending_lead_minutes = Math.max(1, Math.min(120, Number(cfg.alarm_ending_lead_minutes ?? cfg.ending_lead_minutes ?? 5) || 5));
    alarmState.ring_repeat = String(cfg.alarm_ring_repeat ?? cfg.ring_repeat ?? "true") !== "false";
    alarmState.desktop_beep = String(cfg.alarm_desktop_beep ?? cfg.desktop_beep ?? "true") !== "false";
    alarmState.voice_announce = String(cfg.alarm_voice_announce ?? cfg.voice_announce ?? "false") === "true";
    const topBtn = qs("#topbar-alarm-btn");
    if (topBtn && !alarmState.ringing) {
      topBtn.title = alarmState.enabled
        ? `Schedule alarms active (${alarmState.sound}, ${alarmState.ending_lead_minutes}m lead)`
        : "Schedule alarms paused (click to configure)";
    }
  }

  function unlockAlarmAudioContext() {
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return null;
      if (!alarmState.audioCtx) alarmState.audioCtx = new AudioCtx();
      if (alarmState.audioCtx.state === "suspended") alarmState.audioCtx.resume().catch(() => null);
      return alarmState.audioCtx;
    } catch {
      return null;
    }
  }

  document.addEventListener("pointerdown", unlockAlarmAudioContext, { once: true, passive: true });
  document.addEventListener("keydown", unlockAlarmAudioContext, { once: true, passive: true });

  function playAlarmRingPattern(sound) {
    const key = String(sound || alarmState.sound || "chime").toLowerCase();
    if (key === "silent") return false;
    const ctx = unlockAlarmAudioContext();
    if (!ctx) return false;
    const patterns = {
      chime: [
        [523.25, 0, 0.16, "sine", 0.22],
        [659.25, 0.14, 0.18, "sine", 0.24],
        [783.99, 0.28, 0.24, "triangle", 0.26],
        [1046.5, 0.48, 0.34, "sine", 0.22],
      ],
      bell: [
        [880.0, 0, 0.22, "triangle", 0.28],
        [880.0, 0.28, 0.22, "triangle", 0.28],
        [1174.66, 0.56, 0.38, "sine", 0.24],
      ],
      digital: [
        [987.77, 0, 0.10, "square", 0.12],
        [987.77, 0.15, 0.10, "square", 0.12],
        [1318.51, 0.30, 0.18, "square", 0.13],
        [987.77, 0.56, 0.10, "square", 0.12],
        [1318.51, 0.72, 0.20, "square", 0.13],
      ],
      gentle: [
        [392.0, 0, 0.26, "sine", 0.16],
        [493.88, 0.22, 0.28, "sine", 0.18],
        [587.33, 0.46, 0.36, "sine", 0.18],
      ],
    };
    const notes = patterns[key] || patterns.chime;
    const now = ctx.currentTime;
    for (const [freq, offset, dur, oscType, gainPeak] of notes) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = oscType;
      osc.frequency.setValueAtTime(freq, now + offset);
      gain.gain.setValueAtTime(0.0001, now + offset);
      gain.gain.exponentialRampToValueAtTime(gainPeak, now + offset + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + offset + dur);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + offset);
      osc.stop(now + offset + dur + 0.03);
    }
    return true;
  }

  function stopAlarmRing({ notifyServer = true } = {}) {
    if (alarmState.repeatTimer) {
      window.clearInterval(alarmState.repeatTimer);
      alarmState.repeatTimer = null;
    }
    alarmState.ringing = false;
    alarmState.activeAlarm = null;
    alarmState.repeatCycles = 0;
    const banner = qs("#marda-alarm-banner");
    if (banner) {
      banner.hidden = true;
      banner.replaceChildren();
    }
    const topBtn = qs("#topbar-alarm-btn");
    if (topBtn) {
      topBtn.classList.remove("marda-alarm-ringing");
      topBtn.title = alarmState.enabled
        ? `Schedule alarms active (${alarmState.sound}, ${alarmState.ending_lead_minutes}m lead)`
        : "Schedule alarms paused (click to configure)";
    }
    if (notifyServer) {
      request("/api/v1/personal/alarms/stop", { method: "POST" }).catch(() => null);
    }
  }

  function renderAlarmBanner(alarm) {
    const banner = qs("#marda-alarm-banner");
    if (!banner) return;
    const phase = ["begin", "ending_soon", "due"].includes(alarm.phase) ? alarm.phase : "begin";
    banner.className = `marda-alarm-banner marda-alarm-${phase}`;
    banner.replaceChildren();

    const phaseLabel =
      phase === "ending_soon"
        ? "Ending Soon"
        : phase === "due"
          ? "Time Reached"
          : "Starting Now";

    const head = el("div", "marda-alarm-banner-head");
    head.append(
      el("span", "marda-alarm-pill", `🔔 ${phaseLabel}`),
      el("span", "muted small", String(alarm.item_type || "schedule").replaceAll("_", " ")),
    );
    banner.append(
      head,
      el("strong", "", alarm.title || alarm.item_title || "Scheduled Alarm"),
      el("p", "muted small", alarm.body || "Scheduled time reached."),
    );

    const actions = el("div", "pi-row");
    const dismissBtn = el("button", "button button-primary marda-btn-xs", "Dismiss / Stop Ring");
    dismissBtn.type = "button";
    dismissBtn.addEventListener("click", () => stopAlarmRing({ notifyServer: true }));
    actions.append(dismissBtn);

    for (const snoozeMins of [5, 10]) {
      const snzBtn = el("button", "button button-secondary marda-btn-xs", `Snooze ${snoozeMins}m`);
      snzBtn.type = "button";
      snzBtn.addEventListener("click", async () => {
        const current = alarmState.activeAlarm || alarm;
        stopAlarmRing({ notifyServer: true });
        try {
          await request("/api/v1/personal/alarms/snooze", {
            method: "POST",
            body: JSON.stringify({
              title: current.item_title || current.title || "Snoozed Alarm",
              minutes: snoozeMins,
              item_type: current.item_type || "",
              item_id: current.item_id || "",
            }),
          });
          showToast(`Alarm snoozed for ${snoozeMins} minutes.`);
        } catch (err) {
          showToast(`Snooze failed: ${err.message}`);
        }
      });
      actions.append(snzBtn);
    }

    if (alarm.section && typeof (window.showMardaSection || window.showSection) === "function") {
      const openBtn = el("button", "button button-secondary marda-btn-xs", "Open");
      openBtn.type = "button";
      openBtn.addEventListener("click", () => {
        stopAlarmRing({ notifyServer: true });
        (window.showMardaSection || window.showSection)(alarm.section);
      });
      actions.append(openBtn);
    }

    banner.append(actions);
    banner.hidden = false;
  }

  function startAlarmRing(alarm) {
    if (!alarm) return;
    if (!alarm.is_test && !alarmState.enabled) return;
    if (alarmState.repeatTimer) {
      window.clearInterval(alarmState.repeatTimer);
      alarmState.repeatTimer = null;
    }
    alarmState.ringing = true;
    alarmState.activeAlarm = alarm;
    alarmState.repeatCycles = 0;

    const sound = String(alarm.sound || alarmState.sound || "chime").toLowerCase();
    const shouldRepeat = alarm.ring_repeat !== undefined ? Boolean(alarm.ring_repeat) : alarmState.ring_repeat;
    playAlarmRingPattern(sound);
    if (shouldRepeat && sound !== "silent") {
      alarmState.repeatTimer = window.setInterval(() => {
        if (!alarmState.ringing || alarmState.repeatCycles >= 6) {
          if (alarmState.repeatTimer) {
            window.clearInterval(alarmState.repeatTimer);
            alarmState.repeatTimer = null;
          }
          return;
        }
        alarmState.repeatCycles += 1;
        playAlarmRingPattern(sound);
      }, 4000);
    }

    renderAlarmBanner(alarm);
    const topBtn = qs("#topbar-alarm-btn");
    if (topBtn) {
      topBtn.classList.add("marda-alarm-ringing");
      topBtn.title = "Alarm ringing — click to stop";
    }
    if ("Notification" in window && window.Notification.permission === "granted") {
      try {
        new window.Notification(alarm.title || "MARDA Schedule Alarm", {
          body: alarm.body || "Scheduled time reached.",
          tag: alarm.alarm_id || alarm.item_id || "marda-schedule-alarm",
        });
      } catch {
        // ignore notification errors
      }
    }
  }

  async function loadUpcomingAlarmStrip() {
    const strip = qs("#pi-planner-alarm-strip");
    if (!strip) return;
    strip.replaceChildren();
    try {
      const data = await request("/api/v1/personal/alarms/upcoming?within_minutes=240");
      if (data?.config) syncAlarmStateFromSettings({
        alarm_enabled: String(data.config.enabled),
        alarm_sound: data.config.sound,
        alarm_ending_lead_minutes: String(data.config.ending_lead_minutes),
        alarm_ring_repeat: String(data.config.ring_repeat),
        alarm_desktop_beep: String(data.config.desktop_beep),
        alarm_voice_announce: String(data.config.voice_announce),
      });
      const upcoming = Array.isArray(data?.upcoming) ? data.upcoming : [];
      const info = el("div", "pi-row");
      const statusBadge = alarmState.enabled
        ? badge(`Alarms ON (${alarmState.sound}, ${alarmState.ending_lead_minutes}m lead)`, "ok")
        : badge("Alarms Paused", "warn");
      const nextText = upcoming.length > 0
        ? `Next ring: "${upcoming[0].item_title}" (${upcoming[0].phase.replaceAll("_", " ")}) in ${upcoming[0].in_minutes}m`
        : "No upcoming schedule alarms in the next 4 hours.";
      info.append(statusBadge, el("span", "small", nextText));

      const btns = el("div", "pi-row");
      const testBtn = el("button", "button button-secondary marda-btn-xs", "Test Ring");
      testBtn.type = "button";
      testBtn.addEventListener("click", async () => {
        if ("Notification" in window && window.Notification.permission === "default") {
          window.Notification.requestPermission().catch(() => null);
        }
        try {
          const res = await request("/api/v1/personal/alarms/test", { method: "POST", body: JSON.stringify({}) });
          startAlarmRing(res);
        } catch (err) {
          showToast(err.message);
        }
      });
      const cfgBtn = el("button", "button button-secondary marda-btn-xs", "Alarm Settings");
      cfgBtn.type = "button";
      cfgBtn.addEventListener("click", () => {
        if (typeof (window.showMardaSection || window.showSection) === "function") (window.showMardaSection || window.showSection)("settings");
      });
      btns.append(testBtn, cfgBtn);
      strip.append(info, btns);
    } catch {
      // ignore if unauthenticated
    }
  }

  window.mardaAlarmHandleEvent = (alarm) => {
    startAlarmRing(alarm);
    loadUpcomingAlarmStrip().catch(() => null);
  };

  window.mardaInitAlarmConfig = async () => {
    try {
      const cfg = await request("/api/v1/personal/settings");
      syncAlarmStateFromSettings(cfg);
    } catch {
      // ignore
    }
  };

  qs("#topbar-alarm-btn")?.addEventListener("click", () => {
    if (alarmState.ringing) {
      stopAlarmRing({ notifyServer: true });
      showToast("Alarm ring stopped.");
      return;
    }
    if (typeof (window.showMardaSection || window.showSection) === "function") {
      (window.showMardaSection || window.showSection)("settings");
      qs("#pi-set-alarm-sound")?.focus();
    }
  });

  qs("#pi-alarm-test-btn")?.addEventListener("click", async () => {
    if ("Notification" in window && window.Notification.permission === "default") {
      window.Notification.requestPermission().catch(() => null);
    }
    try {
      const sound = qs("#pi-set-alarm-sound")?.value || alarmState.sound || "chime";
      const res = await request("/api/v1/personal/alarms/test", {
        method: "POST",
        body: JSON.stringify({ sound, phase: "begin" }),
      });
      startAlarmRing(res);
    } catch (err) {
      showToast(`Could not test ring: ${err.message}`);
    }
  });

  qs("#pi-alarm-stop-btn")?.addEventListener("click", () => {
    stopAlarmRing({ notifyServer: true });
    showToast("Alarm ring stopped.");
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && alarmState.ringing) {
      stopAlarmRing({ notifyServer: true });
    }
  });

  // ===================================== Universal Humanized Writing Flow Bar
  function attachMardaWritingFlowBar(textarea, contextLabel = "") {
    if (!textarea || textarea.readOnly || textarea.disabled) return;
    if (textarea.dataset.mardaFlowAttached === "1") return;
    textarea.dataset.mardaFlowAttached = "1";

    const id = textarea.id || "";
    const labelEl = id ? document.querySelector(`label[for="${id}"]`) : null;
    const ctxName = contextLabel || labelEl?.textContent?.trim() || textarea.placeholder || "Writing space";
    const undoStack = [];

    const bar = el("div", "marda-write-flow-bar");
    bar.setAttribute("role", "toolbar");
    bar.setAttribute("aria-label", `AI writing flow tools for ${ctxName}`);

    const drawer = el("div", "marda-ideas-drawer");
    drawer.hidden = true;

    const toneSel = document.createElement("select");
    toneSel.className = "marda-wf-tone";
    toneSel.setAttribute("aria-label", "Writing tone");
    [
      ["natural", "Natural"],
      ["warm", "Warm"],
      ["academic", "Academic"],
      ["conversational", "Conversational"],
      ["professional", "Professional"],
      ["concise", "Concise"],
    ].forEach(([val, lbl]) => {
      const o = document.createElement("option");
      o.value = val;
      o.textContent = lbl;
      toneSel.append(o);
    });

    const undoBtn = el("button", "marda-wf-btn is-undo", "↩ Undo");
    undoBtn.type = "button";
    undoBtn.hidden = true;
    undoBtn.addEventListener("click", () => {
      if (!undoStack.length) return;
      textarea.value = undoStack.pop();
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
      undoBtn.hidden = undoStack.length === 0;
      textarea.focus();
      showToast("Reverted to previous draft.");
    });

    const findTitleSeed = () => {
      const form = textarea.closest("form");
      if (!form) return "";
      const titleInput = form.querySelector(
        'input[id*="title"], input[id*="name"], input[name="title"], input[name="name"]'
      );
      return String(titleInput?.value || "").trim();
    };

    const runAction = async (action, btnEl) => {
      const titleSeed = findTitleSeed();
      const rawText = String(textarea.value || "").trim() || titleSeed;
      if (!rawText) {
        showToast("Type a rough idea, sentence, or title first.");
        textarea.focus();
        return;
      }
      const origLabel = btnEl.textContent;
      bar.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      btnEl.textContent = "Thinking…";
      try {
        const res = await request("/api/v1/personal/ai/writing-flow", {
          method: "POST",
          body: JSON.stringify({
            action,
            text: rawText,
            title: titleSeed,
            context: ctxName,
            tone: toneSel.value || "natural",
          }),
        });
        const out = String(res.result || "").trim();
        if (!out) {
          showToast("AI returned empty text. Try again.");
          return;
        }
        if (action === "ideas") {
          drawer.replaceChildren();
          drawer.append(
            el("div", "marda-wf-drawer-head", "💡 Ideas & Angles (Humanized)"),
            typeof window.renderMardaMarkdown === "function" ? window.renderMardaMarkdown(out) : el("p", "small", out),
          );
          const dActs = el("div", "pi-row");
          const appendBtn = el("button", "button button-primary sh-btn-sm", "+ Append to Writing Box");
          appendBtn.type = "button";
          appendBtn.addEventListener("click", () => {
            undoStack.push(textarea.value);
            textarea.value = textarea.value.trim() ? `${textarea.value.trim()}\n\n${out}` : out;
            textarea.dispatchEvent(new Event("input", { bubbles: true }));
            undoBtn.hidden = false;
            textarea.classList.add("marda-ai-filled");
            window.setTimeout(() => textarea.classList.remove("marda-ai-filled"), 1400);
            drawer.hidden = true;
            showToast("Ideas appended.");
          });
          const replaceBtn = el("button", "note-action", "Replace Text");
          replaceBtn.type = "button";
          replaceBtn.addEventListener("click", () => {
            undoStack.push(textarea.value);
            textarea.value = out;
            textarea.dispatchEvent(new Event("input", { bubbles: true }));
            undoBtn.hidden = false;
            drawer.hidden = true;
            showToast("Replaced with selected ideas.");
          });
          const copyBtn = el("button", "note-action", "📋 Copy");
          copyBtn.type = "button";
          copyBtn.addEventListener("click", async () => {
            await navigator.clipboard?.writeText(out).catch(() => null);
            showToast("Copied ideas.");
          });
          const closeBtn = el("button", "note-action", "✕ Close");
          closeBtn.type = "button";
          closeBtn.addEventListener("click", () => {
            drawer.hidden = true;
          });
          dActs.append(appendBtn, replaceBtn, copyBtn, closeBtn);
          drawer.append(dActs);
          drawer.hidden = false;
        } else if (action === "continue") {
          undoStack.push(textarea.value);
          textarea.value = textarea.value.trim() ? `${textarea.value.trim()}\n\n${out}` : out;
          textarea.dispatchEvent(new Event("input", { bubbles: true }));
          textarea.scrollTop = textarea.scrollHeight;
          undoBtn.hidden = false;
          textarea.classList.add("marda-ai-filled");
          window.setTimeout(() => textarea.classList.remove("marda-ai-filled"), 1400);
          showToast("Continued draft naturally.");
        } else {
          undoStack.push(textarea.value);
          textarea.value = out;
          textarea.dispatchEvent(new Event("input", { bubbles: true }));
          undoBtn.hidden = false;
          textarea.classList.add("marda-ai-filled");
          window.setTimeout(() => textarea.classList.remove("marda-ai-filled"), 1400);
          showToast(`Applied ${action} (${toneSel.value}). Click Undo anytime.`);
        }
      } catch (err) {
        showToast(`AI Writing error: ${err.message}`);
      } finally {
        bar.querySelectorAll("button").forEach((b) => { b.disabled = false; });
        btnEl.textContent = origLabel;
      }
    };

    const specs = [
      ["humanize", "✨ Humanize", "is-humanize"],
      ["continue", "✍️ Continue", "is-continue"],
      ["ideas", "💡 Ideas", "is-ideas"],
      ["expand", "📖 Expand", "is-expand"],
      ["clarify", "✓ Fix Flow", "is-clarify"],
    ];
    for (const [act, lbl, cls] of specs) {
      const btn = el("button", `marda-wf-btn ${cls}`, lbl);
      btn.type = "button";
      btn.addEventListener("click", () => runAction(act, btn));
      bar.append(btn);
    }
    bar.append(toneSel, undoBtn);
    textarea.after(bar, drawer);
  }

  window.attachMardaWritingFlowBar = attachMardaWritingFlowBar;
  document.querySelectorAll("textarea:not([readonly])").forEach((ta) => attachMardaWritingFlowBar(ta));

  // Initialize copilot bar on Overview on boot
  window.updateMardaCopilotSection(window.mardaActiveSection || "overview");

  // ============================================================= Section Router
  window.loadPersonalSection = async (section) => {
    if (section === "overview") await Promise.all([loadOverviewStatus(), loadApprovals()]);
    if (section === "research") await loadResearchSection();
    if (section === "knowledge") await loadKnowledgeLibrary();
    if (section === "projects") await loadProjectsWorkspace();
    if (section === "planner") await loadPlannerSection();
    if (section === "calendar") await loadCalendarSyncCard();
    if (section === "notifications") await loadNotificationsSection();
    if (section === "desktop") await loadDesktopSection();
    if (section === "voice") await loadVoiceSection();
    if (section === "automation") {
      await Promise.all([loadApprovals(), loadRoutines()]);
    }
    if (section === "settings") await loadSettingsSection();
  };
})();
