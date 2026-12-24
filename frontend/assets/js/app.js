const loginView = document.querySelector("#login-view");
const appView = document.querySelector("#app-view");
const loginForm = document.querySelector("#login-form");
const loginError = document.querySelector("#login-error");
const tokenInput = document.querySelector("#bootstrap-token");
const toast = document.querySelector("#toast");
const noteForm = document.querySelector("#note-form");
const noteList = document.querySelector("#note-list");
const noteSearch = document.querySelector("#note-search");
const noteCancelEdit = document.querySelector("#cancel-note-edit");
const workspaceTaskForm = document.querySelector("#workspace-task-form");
const workspaceTaskList = document.querySelector("#workspace-task-list");
const workspaceTaskSearch = document.querySelector("#workspace-task-search");
const workspaceTaskCancelEdit = document.querySelector("#cancel-workspace-task-edit");
const workspaceProjectForm = document.querySelector("#workspace-project-form");
const workspaceProjectList = document.querySelector("#workspace-project-list");
const workspaceCategoryForm = document.querySelector("#workspace-category-form");
const workspaceCategoryList = document.querySelector("#workspace-category-list");
const calendarEventForm = document.querySelector("#calendar-event-form");
const calendarEventList = document.querySelector("#calendar-event-list");
const calendarEventCancelEdit = document.querySelector("#cancel-calendar-event-edit");
const reminderForm = document.querySelector("#reminder-form");
const reminderList = document.querySelector("#reminder-list");
const reminderCancelEdit = document.querySelector("#cancel-reminder-edit");
const workspaceTaskProject = document.querySelector("#workspace-task-project");
const workspaceTaskCategorySelect = document.querySelector("#workspace-task-categories");
const workspaceTaskParent = document.querySelector("#workspace-task-parent");
const workspaceTaskDependencies = document.querySelector("#workspace-task-dependencies");
const globalSearch = document.querySelector("#global-search");
const globalSearchResults = document.querySelector("#global-search-results");
const sidebarToggle = document.querySelector("#sidebar-toggle");
const themeToggle = document.querySelector("#theme-toggle");
let eventSocket;
let editingNoteId;
let noteSearchTimer;
let editingWorkspaceTaskId;
let workspaceProjects = [];
let workspaceCategories = [];
let allWorkspaceTasks = [];
let editingWorkspaceProjectId;
let editingWorkspaceCategoryId;
let editingCalendarEventId;
let editingReminderId;
let workspaceTaskSearchTimer;
let globalSearchTimer;
let globalSearchSequence = 0;

async function request(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    headers: {
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
    ...options,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    if (
      response.status === 401 &&
      path !== "/api/v1/session" &&
      (!body.detail || body.detail === "A local MARDA session is required.")
    ) {
      showLogin("Local session expired. Sign in with the active terminal token.");
    }
    throw new Error(body.detail || `Request failed (${response.status}).`);
  }
  return response.status === 204 ? null : response.json();
}

function showLogin(message = "") {
  loginView.hidden = false;
  appView.hidden = true;
  loginError.textContent = message;
  loginError.hidden = !message;
  tokenInput.value = "";
  tokenInput.focus();
  if (eventSocket) {
    eventSocket.close();
    eventSocket = undefined;
  }
}

function updateSignedInUser(ownerName) {
  const clean = String(ownerName || "").trim() || "Owner";
  const initial = clean.charAt(0).toUpperCase();
  const nameEl = document.querySelector("#sidebar-user-name");
  if (nameEl) nameEl.textContent = clean;
  const sideAv = document.querySelector("#sidebar-user-avatar");
  if (sideAv) sideAv.textContent = initial;
  const topAv = document.querySelector("#topbar-user-avatar");
  if (topAv) {
    topAv.textContent = initial;
    topAv.setAttribute("aria-label", clean);
    topAv.title = clean;
  }
}

function showDashboard() {
  loginView.hidden = true;
  appView.hidden = false;
  if (typeof renderWorkflowStrip === "function") {
    renderWorkflowStrip(window.mardaActiveSection || "overview");
  }
  if (typeof refreshHomeFlowSummary === "function") {
    refreshHomeFlowSummary();
  }
  if (typeof window.mardaInitCommandNotch === "function") {
    window.mardaInitCommandNotch();
  }
}

function showSection(section) {
  let targetSection = section;
  let socialTabTarget = null;
  if (section === "inbox") {
    targetSection = "social";
    socialTabTarget = "inbox";
  } else if (section === "accounts") {
    targetSection = "social";
    socialTabTarget = "accounts";
  } else if (section === "social_studio") {
    targetSection = "social";
    socialTabTarget = "studio";
  } else if (section === "social") {
    socialTabTarget = "overview";
  }
  const sections = {
    overview: ["Overview", "#overview-content"],
    assistant: ["AI Assistant", "#assistant-content"],
    social: ["Social Hub", "#social-content"],
    research: ["Research & Trends", "#research-content"],
    knowledge: ["Knowledge Library", "#knowledge-content"],
    projects: ["Projects", "#projects-content"],
    tasks: ["Tasks", "#tasks-content"],
    calendar: ["Calendar", "#calendar-content"],
    planner: ["Daily Planner", "#planner-content"],
    reminders: ["Reminders", "#reminders-content"],
    notifications: ["Notifications", "#notifications-content"],
    desktop: ["Chrome & Desktop", "#desktop-content"],
    security: ["Security & Activity", "#security-content"],
    voice: ["Voice & Devices", "#voice-content"],
    automation: ["Automation", "#automation-content"],
    settings: ["Settings", "#settings-content"],
  };
  if (!(targetSection in sections)) return;
  window.mardaActiveSection = targetSection;
  appView.dataset.activeSection = section;
  document.body.dataset.activeSection = section;
  for (const [name, [, selector]] of Object.entries(sections)) {
    const el = document.querySelector(selector);
    if (el) el.hidden = name !== targetSection;
  }
  const pageTitle = section === "inbox"
    ? "Unified Inbox"
    : (section === "accounts"
      ? "Connected Accounts"
      : (section === "social_studio"
        ? "Content & Growth"
        : (section === "social" ? "Inbox & Desk" : sections[targetSection][0])));
  document.querySelector("#page-title").textContent = pageTitle;
  const activeHub = HUB_NAV_MAP[section] || targetSection;
  document.querySelectorAll(".nav-item").forEach((item) => {
    const active = item.dataset.section === activeHub;
    item.classList.toggle("active", active);
    item.setAttribute("aria-current", active ? "page" : "false");
  });
  awaitRefreshSection(targetSection, socialTabTarget);
  renderWorkflowStrip(section);
  if (typeof window.updateMardaCopilotSection === "function") {
    window.updateMardaCopilotSection(targetSection);
  }
}

const HUB_NAV_MAP = {
  overview: "overview",
  assistant: "overview",
  voice: "voice",
  social: "social",
  social_studio: "social_studio",
  inbox: "social",
  accounts: "social",
  tasks: "tasks",
  projects: "tasks",
  planner: "planner",
  calendar: "planner",
  reminders: "reminders",
  notifications: "reminders",
  knowledge: "knowledge",
  research: "knowledge",
  desktop: "desktop",
  security: "desktop",
  automation: "desktop",
  settings: "desktop",
};

const WORKFLOW_CHAINS = [
  {
    name: "Projects & Tasks",
    next: { id: "planner", label: "Planner & Calendar" },
    steps: [
      { id: "tasks", label: "Tasks" },
      { id: "projects", label: "Projects & Milestones" },
    ],
  },
  {
    name: "Planner & Calendar",
    next: { id: "reminders", label: "Alerts & Reminders" },
    steps: [
      { id: "planner", label: "Daily & Weekly Planner" },
      { id: "calendar", label: "Calendar & Events" },
    ],
  },
  {
    name: "Alerts & Reminders",
    next: { id: "knowledge", label: "Knowledge & Research" },
    steps: [
      { id: "reminders", label: "Reminders & Alarms" },
      { id: "notifications", label: "Notifications & Feed" },
    ],
  },
  {
    name: "Knowledge & Research",
    next: { id: "desktop", label: "Desktop & System" },
    steps: [
      { id: "knowledge", label: "Knowledge Library" },
      { id: "research", label: "Research & Trends" },
    ],
  },
  {
    name: "Desktop & System",
    next: { id: "overview", label: "Overview" },
    steps: [
      { id: "desktop", label: "Chrome & Desktop" },
      { id: "security", label: "🛡️ Security & Activity" },
      { id: "automation", label: "Automation & Approvals" },
      { id: "settings", label: "Settings & Backup" },
    ],
  },
];

function renderWorkflowStrip(activeSection) {
  const strip = document.querySelector("#marda-flow-strip");
  if (!strip) return;
  const chain = WORKFLOW_CHAINS.find((c) => c.steps.some((s) => s.id === activeSection));
  if (!chain) {
    strip.hidden = true;
    strip.replaceChildren();
    return;
  }
  strip.hidden = false;
  strip.replaceChildren();

  const left = document.createElement("div");
  left.className = "marda-hub-left";

  const label = document.createElement("span");
  label.className = "marda-flow-label";
  label.textContent = chain.name;
  left.appendChild(label);

  const tabsWrap = document.createElement("div");
  tabsWrap.className = "marda-hub-tabs";
  tabsWrap.setAttribute("role", "tablist");
  chain.steps.forEach((step) => {
    const isActive = step.id === activeSection;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `marda-hub-tab${isActive ? " active" : ""}`;
    btn.setAttribute("role", "tab");
    btn.setAttribute("aria-selected", isActive ? "true" : "false");
    btn.textContent = step.label;
    btn.addEventListener("click", () => showSection(step.id));
    tabsWrap.appendChild(btn);
  });
  left.appendChild(tabsWrap);
  strip.appendChild(left);

  const nextStep = chain.next || { id: "overview", label: "Overview" };
  const nextBtn = document.createElement("button");
  nextBtn.type = "button";
  nextBtn.className = "marda-flow-next";
  nextBtn.textContent = `Next: ${nextStep.label} →`;
  nextBtn.addEventListener("click", () => showSection(nextStep.id));
  strip.appendChild(nextBtn);
}

window.addEventListener("keydown", (e) => {
  if (e.altKey && (e.key === "a" || e.key === "A")) {
    e.preventDefault();
    document.querySelector("#topbar-ai-copilot-btn")?.click();
  }
});

document.querySelectorAll("[data-go-section]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const target = btn.getAttribute("data-go-section");
    if (target) showSection(target);
  });
});

async function refreshHomeFlowSummary() {
  const [shRes, sysRes] = await Promise.allSettled([
    request("/api/v1/social-hub/dashboard"),
    request("/api/v1/personal/system/status"),
  ]);
  if (shRes.status === "fulfilled" && shRes.value) {
    const d = shRes.value;
    const unread = Number(d.total_unread_inbox || 0);
    const homeAcc = document.querySelector("#home-flow-accounts");
    if (homeAcc) homeAcc.textContent = `${d.connected_accounts || 0} connected`;
    const homeUnread = document.querySelector("#home-flow-unread");
    if (homeUnread) homeUnread.textContent = unread > 0 ? `${unread} unread` : "All caught up";
    const navBadge = document.querySelector("#nav-unread-badge");
    if (navBadge) {
      navBadge.textContent = unread > 99 ? "99+" : String(unread);
      navBadge.hidden = unread <= 0;
    }
  }
  if (sysRes.status === "fulfilled" && sysRes.value) {
    const sys = sysRes.value;
    const overdue = Number(sys.overdue_tasks || 0);
    const projects = Number(sys.projects_active || 0);
    const approvals = Number(sys.pending_approvals || 0);
    const homePlan = document.querySelector("#home-flow-plan");
    if (homePlan) {
      homePlan.textContent = overdue > 0
        ? `${overdue} overdue · ${projects} project(s)`
        : `${projects} active project(s)`;
    }
    const homeSys = document.querySelector("#home-flow-system");
    if (homeSys) {
      homeSys.textContent = approvals > 0
        ? `${approvals} approval(s) pending`
        : "Ready · Voice & Notch";
    }
  }
}

function awaitRefreshSection(targetSection, socialTabTarget = null) {
  if (targetSection === "overview") refreshHomeFlowSummary();
  if (targetSection === "knowledge") loadNotes();
  if (targetSection === "tasks") {
    loadWorkspaceProjects();
    loadWorkspaceCategories();
    loadWorkspaceTasks();
  }
  if (targetSection === "calendar") loadCalendarEvents();
  if (targetSection === "reminders") loadReminders();
  if (targetSection === "social" && typeof window.loadSocialHub === "function") {
    window.loadSocialHub(socialTabTarget);
  }
  if (targetSection === "security" && typeof window.refreshMardaSecurityGuard === "function") {
    window.refreshMardaSecurityGuard();
  }
  if (typeof window.loadPersonalSection === "function") {
    window.loadPersonalSection(targetSection);
  }
  if (typeof window.mardaRefreshNotchWidgets === "function") {
    window.mardaRefreshNotchWidgets(targetSection);
  }
}
window.refreshMardaSection = async (sec) => {
  const target = sec || window.mardaActiveSection || "overview";
  awaitRefreshSection(target);
};
window.mardaRefreshRelatedSections = async (sections = []) => {
  const seen = new Set();
  const list = Array.isArray(sections) ? sections : [sections];
  for (const raw of list) {
    const s = String(raw || "").trim();
    if (!s || seen.has(s)) continue;
    seen.add(s);
    awaitRefreshSection(s);
  }
  const active = window.mardaActiveSection || "overview";
  if (!seen.has(active)) awaitRefreshSection(active);
};
window.showMardaSection = showSection;

function showToast(message) {
  toast.textContent = message;
  toast.hidden = false;
  window.setTimeout(() => {
    toast.hidden = true;
  }, 4000);
}

function resetNoteForm() {
  editingNoteId = undefined;
  noteForm.reset();
  document.querySelector("#note-form-heading").textContent = "Create a note";
  document.querySelector("#save-note").textContent = "Save note";
  noteCancelEdit.hidden = true;
}

function renderNotes(notes) {
  noteList.replaceChildren();
  if (notes.length === 0) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = noteSearch.value.trim()
      ? "No notes match this search."
      : "No notes yet. Create one to start your local library.";
    noteList.append(empty);
    return;
  }

  for (const note of notes) {
    const card = document.createElement("article");
    card.className = "note-card";
    const heading = document.createElement("h3");
    heading.textContent = note.title;
    const body = document.createElement("p");
    body.className = "note-card-body";
    body.textContent = note.body || "No note text.";
    const meta = document.createElement("div");
    meta.className = "note-tags";
    for (const tag of note.tags) {
      const chip = document.createElement("span");
      chip.className = "note-tag";
      chip.textContent = tag;
      meta.append(chip);
    }

    const actions = document.createElement("div");
    actions.className = "note-actions";
    const aiDrawer = document.createElement("div");
    aiDrawer.className = "marda-ideas-drawer";
    aiDrawer.hidden = true;

    const runNoteAi = async (mode, btnEl) => {
      const seed = String(note.body || note.title || "").trim();
      if (!seed) return showToast("Add text to this note first.");
      const orig = btnEl.textContent;
      btnEl.disabled = true;
      btnEl.textContent = "Thinking…";
      try {
        const res = await request("/api/v1/personal/ai/writing-flow", {
          method: "POST",
          body: JSON.stringify({
            action: mode,
            text: seed,
            title: note.title || "",
            context: "Quick Note",
            tone: "natural",
          }),
        });
        const out = String(res.result || "").trim();
        if (!out) return;
        aiDrawer.replaceChildren();
        const hdr = document.createElement("div");
        hdr.className = "marda-wf-drawer-head";
        hdr.textContent = mode === "ideas" ? "💡 Fresh Ideas for This Note" : "✨ Humanized Rewrite";
        aiDrawer.append(
          hdr,
          typeof window.renderMardaMarkdown === "function"
            ? window.renderMardaMarkdown(out)
            : Object.assign(document.createElement("p"), { textContent: out }),
        );
        const pRow = document.createElement("div");
        pRow.className = "pi-row";
        const saveBtn = document.createElement("button");
        saveBtn.type = "button";
        saveBtn.className = "button button-primary sh-btn-sm";
        saveBtn.textContent = mode === "ideas" ? "+ Append Ideas to Note" : "✓ Save Rewrite to Note";
        saveBtn.addEventListener("click", async () => {
          saveBtn.disabled = true;
          const nextBody = mode === "ideas" ? `${String(note.body || "").trim()}\n\n${out}`.trim() : out;
          await request(`/api/v1/notes/${note.id}`, {
            method: "PATCH",
            body: JSON.stringify({ title: note.title, body: nextBody, tags: note.tags || [] }),
          });
          showToast(mode === "ideas" ? "Ideas appended to note." : "Humanized note saved.");
          await loadNotes();
        });
        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "note-action";
        copyBtn.textContent = "📋 Copy";
        copyBtn.addEventListener("click", async () => {
          await navigator.clipboard?.writeText(out).catch(() => null);
          showToast("Copied.");
        });
        const closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "note-action";
        closeBtn.textContent = "✕ Close";
        closeBtn.addEventListener("click", () => {
          aiDrawer.hidden = true;
        });
        pRow.append(saveBtn, copyBtn, closeBtn);
        aiDrawer.append(pRow);
        aiDrawer.hidden = false;
      } catch (err) {
        showToast(`AI Assist error: ${err.message}`);
      } finally {
        btnEl.disabled = false;
        btnEl.textContent = orig;
      }
    };

    const humBtn = document.createElement("button");
    humBtn.type = "button";
    humBtn.className = "marda-wf-btn is-humanize";
    humBtn.textContent = "✨ Humanize";
    humBtn.addEventListener("click", () => runNoteAi("humanize", humBtn));

    const ideaBtn = document.createElement("button");
    ideaBtn.type = "button";
    ideaBtn.className = "marda-wf-btn is-ideas";
    ideaBtn.textContent = "💡 Ideas";
    ideaBtn.addEventListener("click", () => runNoteAi("ideas", ideaBtn));

    actions.append(humBtn, ideaBtn);

    for (const [action, label] of [["edit", "Edit"], ["delete", "Delete"]]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "note-action";
      button.dataset.action = action;
      button.dataset.noteId = note.id;
      button.textContent = label;
      actions.append(button);
    }
    card.append(heading, body, meta, actions, aiDrawer);
    noteList.append(card);
  }
}

async function loadNotes() {
  const parameters = new URLSearchParams();
  const query = noteSearch.value.trim();
  if (query) parameters.set("query", query);
  try {
    const encodedParameters = parameters.toString();
    const suffix = encodedParameters ? `?${encodedParameters}` : "";
    const notes = await request(`/api/v1/notes${suffix}`);
    renderNotes(notes);
  } catch (error) {
    showToast(`Could not load notes: ${error.message}`);
  }
}

async function openNoteForEdit(noteId) {
  const note = await request(`/api/v1/notes/${noteId}`);
  editingNoteId = note.id;
  document.querySelector("#note-title").value = note.title;
  document.querySelector("#note-body").value = note.body;
  document.querySelector("#note-tags").value = note.tags.join(", ");
  document.querySelector("#note-form-heading").textContent = "Edit note";
  document.querySelector("#save-note").textContent = "Update note";
  noteCancelEdit.hidden = false;
  document.querySelector("#note-title").focus();
}

function resetWorkspaceTaskForm() {
  editingWorkspaceTaskId = undefined;
  workspaceTaskForm.reset();
  document.querySelector("#workspace-task-priority").value = "normal";
  document.querySelector("#workspace-task-progress").value = "0";
  document.querySelector("#workspace-task-recurrence").value = "";
  document.querySelector("#workspace-task-timezone").value =
    Intl.DateTimeFormat().resolvedOptions().timeZone;
  document.querySelector("#workspace-task-timezone-note").hidden = true;
  workspaceTaskProject.value = "";
  for (const option of workspaceTaskCategorySelect.options) option.selected = false;
  workspaceTaskParent.value = "";
  for (const option of workspaceTaskDependencies.options) option.selected = false;
  document.querySelector("#task-form-heading").textContent = "Create a task";
  document.querySelector("#save-workspace-task").textContent = "Save task";
  workspaceTaskCancelEdit.hidden = true;
}

function selectedValues(select) {
  return [...select.selectedOptions].map((option) => option.value).filter(Boolean);
}

function resetWorkspaceProjectForm() {
  editingWorkspaceProjectId = undefined;
  workspaceProjectForm.reset();
  document.querySelector("#save-workspace-project").textContent = "Create project";
  document.querySelector("#cancel-workspace-project-edit").hidden = true;
}

function resetWorkspaceCategoryForm() {
  editingWorkspaceCategoryId = undefined;
  workspaceCategoryForm.reset();
  document.querySelector("#save-workspace-category").textContent = "Create category";
  document.querySelector("#cancel-workspace-category-edit").hidden = true;
}

function updateTaskTimezoneNote() {
  const recurrence = document.querySelector("#workspace-task-recurrence").value;
  const note = document.querySelector("#workspace-task-timezone-note");
  const timezone = document.querySelector("#workspace-task-timezone").value;
  note.hidden = !recurrence;
  note.textContent = recurrence
    ? `Repeats in ${timezone}; due times are displayed in your browser's local timezone.`
    : "";
}

function fillOptions(select, items, placeholder, selectedValues = []) {
  const selected = new Set(selectedValues);
  select.replaceChildren();
  if (placeholder) {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = placeholder;
    select.append(option);
  }
  for (const item of items) {
    const option = document.createElement("option");
    option.value = item.id;
    option.textContent = item.title || item.name;
    option.selected = selected.has(item.id);
    select.append(option);
  }
}

async function loadWorkspaceProjects() {
  try {
    workspaceProjects = await request(
      "/api/v1/workspace-projects?include_archived=true",
    );
    fillOptions(
      workspaceTaskProject,
      workspaceProjects.filter((project) => project.status === "active"),
      "No project",
      [workspaceTaskProject.value],
    );
    workspaceProjectList.replaceChildren();
    if (workspaceProjects.length === 0) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "No projects yet.";
      workspaceProjectList.append(empty);
      return;
    }
    for (const project of workspaceProjects) {
      const row = document.createElement("div");
      row.className = "management-row";
      const label = document.createElement("span");
      label.textContent = `${project.name} · ${project.status}`;
      const action = document.createElement("button");
      action.type = "button";
      action.className = "note-action";
      action.dataset.projectAction = project.status === "active" ? "archive" : "restore";
      action.dataset.projectId = project.id;
      action.textContent = project.status === "active" ? "Archive" : "Restore";
      const edit = document.createElement("button");
      edit.type = "button";
      edit.className = "note-action";
      edit.dataset.projectAction = "edit";
      edit.dataset.projectId = project.id;
      edit.textContent = "Edit";
      const actions = document.createElement("span");
      actions.className = "management-actions";
      actions.append(edit, action);
      row.append(label, actions);
      workspaceProjectList.append(row);
    }
  } catch (error) {
    showToast(`Could not load projects: ${error.message}`);
  }
}

async function loadWorkspaceCategories() {
  try {
    workspaceCategories = await request("/api/v1/workspace-task-categories");
    fillOptions(
      workspaceTaskCategorySelect,
      workspaceCategories,
      "",
      selectedValues(workspaceTaskCategorySelect),
    );
    workspaceCategoryList.replaceChildren();
    if (workspaceCategories.length === 0) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "No categories yet.";
      workspaceCategoryList.append(empty);
      return;
    }
    for (const category of workspaceCategories) {
      const row = document.createElement("div");
      row.className = "management-row";
      const label = document.createElement("span");
      label.textContent = category.name;
      const action = document.createElement("button");
      action.type = "button";
      action.className = "note-action";
      action.dataset.categoryAction = "delete";
      action.dataset.categoryId = category.id;
      action.textContent = "Delete";
      const edit = document.createElement("button");
      edit.type = "button";
      edit.className = "note-action";
      edit.dataset.categoryAction = "edit";
      edit.dataset.categoryId = category.id;
      edit.textContent = "Edit";
      const actions = document.createElement("span");
      actions.className = "management-actions";
      actions.append(edit, action);
      row.append(label, actions);
      workspaceCategoryList.append(row);
    }
  } catch (error) {
    showToast(`Could not load categories: ${error.message}`);
  }
}

function formatLocalDateTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  date.setMinutes(date.getMinutes() - date.getTimezoneOffset());
  return date.toISOString().slice(0, 16);
}

function renderWorkspaceTasks(tasks) {
  workspaceTaskList.replaceChildren();
  fillOptions(
    workspaceTaskParent,
    allWorkspaceTasks.filter((task) => task.id !== editingWorkspaceTaskId),
    "No parent",
    [workspaceTaskParent.value],
  );
  fillOptions(
    workspaceTaskDependencies,
    allWorkspaceTasks.filter((task) => task.id !== editingWorkspaceTaskId),
    "",
    selectedValues(workspaceTaskDependencies),
  );
  if (tasks.length === 0) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = workspaceTaskSearch.value.trim()
      ? "No tasks match this search."
      : "No personal tasks yet. Create one to get started.";
    workspaceTaskList.append(empty);
    return;
  }

  for (const task of tasks) {
    const card = document.createElement("article");
    card.className = "note-card";
    const heading = document.createElement("h3");
    heading.textContent = task.title;
    const description = document.createElement("p");
    description.className = "note-card-body";
    description.textContent = task.description || "No description.";
    const metadata = document.createElement("div");
    metadata.className = "task-metadata";
    for (const label of [task.status.replaceAll("_", " "), `${task.priority} priority`]) {
      const chip = document.createElement("span");
      chip.className = "note-tag";
      chip.textContent = label;
      metadata.append(chip);
    }
    if (task.project_name) {
      const chip = document.createElement("span");
      chip.className = "note-tag";
      chip.textContent = task.project_name;
      metadata.append(chip);
    }
    if (task.parent_task_id) {
      const parent = allWorkspaceTasks.find((item) => item.id === task.parent_task_id);
      if (parent) {
        const chip = document.createElement("span");
        chip.className = "note-tag";
        chip.textContent = `Subtask of ${parent.title}`;
        metadata.append(chip);
      }
    }
    if (task.depends_on_task_ids.length) {
      const dependencyNames = task.depends_on_task_ids
        .map((id) => allWorkspaceTasks.find((item) => item.id === id)?.title)
        .filter(Boolean);
      if (dependencyNames.length) {
        const chip = document.createElement("span");
        chip.className = "note-tag";
        chip.textContent = `Blocked by ${dependencyNames.join(", ")}`;
        metadata.append(chip);
      }
    }
    if (task.recurrence_rule) {
      const chip = document.createElement("span");
      chip.className = "note-tag";
      chip.textContent = `${task.recurrence_rule} recurrence`;
      metadata.append(chip);
    }
    if (task.recurrence_parent_id) {
      const chip = document.createElement("span");
      chip.className = "note-tag";
      chip.textContent = "Recurring occurrence";
      metadata.append(chip);
    }
    for (const category of task.categories) {
      const chip = document.createElement("span");
      chip.className = "note-tag";
      chip.textContent = category.name;
      metadata.append(chip);
    }
    const progress = document.createElement("span");
    progress.className = "note-tag";
    progress.textContent = `${task.progress}% complete`;
    metadata.append(progress);
    if (task.due_at) {
      const due = document.createElement("span");
      due.className = "note-tag";
      due.textContent = `Due ${new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      }).format(new Date(task.due_at))}`;
      metadata.append(due);
    }

    const actions = document.createElement("div");
    actions.className = "note-actions";
    const statusAction = task.status === "open"
      ? ["status", "Start"]
      : task.status === "in_progress"
        ? ["status", "Complete"]
        : ["status", "Reopen"];
    for (const [action, label] of [["edit", "Edit"], statusAction, ["delete", "Delete"]]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "note-action";
      button.dataset.taskAction = action;
      button.dataset.taskId = task.id;
      button.textContent = label;
      actions.append(button);
    }
    const history = document.createElement("details");
    history.className = "task-history";
    history.dataset.taskHistory = task.id;
    const summary = document.createElement("summary");
    summary.textContent = "History";
    const historyList = document.createElement("ol");
    historyList.className = "task-history-list";
    history.append(summary, historyList);
    card.append(heading, description, metadata, actions, history);
    workspaceTaskList.append(card);
  }
}

async function loadWorkspaceTasks() {
  const parameters = new URLSearchParams();
  const query = workspaceTaskSearch.value.trim();
  if (query) parameters.set("query", query);
  const suffix = parameters.size ? `?${parameters.toString()}` : "";
  try {
    const [allTasks, tasks] = await Promise.all([
      request("/api/v1/workspace-tasks?limit=200"),
      request(`/api/v1/workspace-tasks${suffix}`),
    ]);
    allWorkspaceTasks = allTasks;
    fillOptions(
      workspaceTaskParent,
      allTasks.filter((task) => task.id !== editingWorkspaceTaskId),
      "No parent",
      [workspaceTaskParent.value],
    );
    fillOptions(
      workspaceTaskDependencies,
      allTasks.filter((task) => task.id !== editingWorkspaceTaskId),
      "",
      selectedValues(workspaceTaskDependencies),
    );
    renderWorkspaceTasks(tasks);
  } catch (error) {
    showToast(`Could not load tasks: ${error.message}`);
  }
}

async function openWorkspaceTaskForEdit(taskId) {
  const task = await request(`/api/v1/workspace-tasks/${taskId}`);
  editingWorkspaceTaskId = task.id;
  document.querySelector("#workspace-task-title").value = task.title;
  document.querySelector("#workspace-task-description").value = task.description;
  document.querySelector("#workspace-task-priority").value = task.priority;
  await Promise.all([loadWorkspaceProjects(), loadWorkspaceCategories()]);
  workspaceTaskProject.value = task.project_id || "";
  for (const option of workspaceTaskCategorySelect.options) {
    option.selected = task.categories.some((category) => category.id === option.value);
  }
  document.querySelector("#workspace-task-progress").value = String(task.progress);
  const recurrence = document.querySelector("#workspace-task-recurrence");
  recurrence.value = task.recurrence_rule || "";
  document.querySelector("#workspace-task-timezone").value =
    task.recurrence_timezone || Intl.DateTimeFormat().resolvedOptions().timeZone;
  updateTaskTimezoneNote();
  await loadWorkspaceTasks();
  workspaceTaskParent.value = task.parent_task_id || "";
  for (const option of workspaceTaskDependencies.options) {
    option.selected = task.depends_on_task_ids.includes(option.value);
  }
  document.querySelector("#workspace-task-due").value =
    formatLocalDateTime(task.due_at);
  document.querySelector("#task-form-heading").textContent = "Edit task";
  document.querySelector("#save-workspace-task").textContent = "Update task";
  workspaceTaskCancelEdit.hidden = false;
  document.querySelector("#workspace-task-title").focus();
}

function resetCalendarEventForm() {
  editingCalendarEventId = undefined;
  calendarEventForm.reset();
  document.querySelector("#calendar-event-timezone").value =
    Intl.DateTimeFormat().resolvedOptions().timeZone;
  document.querySelector("#calendar-event-form-heading").textContent =
    "Create an event";
  document.querySelector("#save-calendar-event").textContent = "Save event";
  calendarEventCancelEdit.hidden = true;
}

function formatEventDateTime(value, timezone) {
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: timezone,
  }).format(new Date(value));
}

function renderCalendarEvents(events) {
  calendarEventList.replaceChildren();
  if (events.length === 0) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No events scheduled in the next 30 days.";
    calendarEventList.append(empty);
    return;
  }
  for (const event of events) {
    const card = document.createElement("article");
    card.className = "note-card";
    const title = document.createElement("h3");
    title.textContent = event.title;
    const description = document.createElement("p");
    description.className = "note-card-body";
    description.textContent = event.description || "No description.";
    const metadata = document.createElement("div");
    metadata.className = "task-metadata";
    const dateTime = document.createElement("span");
    dateTime.className = "note-tag";
    dateTime.textContent =
      `${formatEventDateTime(event.starts_at, event.timezone)} – ` +
      formatEventDateTime(event.ends_at, event.timezone);
    const zone = document.createElement("span");
    zone.className = "note-tag";
    zone.textContent = event.timezone;
    metadata.append(dateTime, zone);
    const actions = document.createElement("div");
    actions.className = "note-actions";
    for (const [action, label] of [["edit", "Edit"], ["delete", "Delete"]]) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "note-action";
      button.dataset.calendarAction = action;
      button.dataset.eventId = event.id;
      button.textContent = label;
      actions.append(button);
    }
    card.append(title, description, metadata, actions);
    calendarEventList.append(card);
  }
}

async function loadCalendarEvents() {
  const start = new Date();
  start.setHours(0, 0, 0, 0);
  const end = new Date(start);
  end.setDate(end.getDate() + 31);
  const query = new URLSearchParams({
    start: start.toISOString(),
    end: end.toISOString(),
  });
  try {
    const events = await request(`/api/v1/calendar-events?${query}`);
    renderCalendarEvents(events);
  } catch (error) {
    showToast(`Could not load calendar events: ${error.message}`);
  }
}

async function openCalendarEventForEdit(eventId) {
  const event = await request(`/api/v1/calendar-events/${eventId}`);
  editingCalendarEventId = event.id;
  document.querySelector("#calendar-event-title").value = event.title;
  document.querySelector("#calendar-event-description").value =
    event.description;
  document.querySelector("#calendar-event-start").value =
    formatLocalDateTime(event.starts_at);
  document.querySelector("#calendar-event-end").value =
    formatLocalDateTime(event.ends_at);
  document.querySelector("#calendar-event-timezone").value = event.timezone;
  document.querySelector("#calendar-event-form-heading").textContent =
    "Edit event";
  document.querySelector("#save-calendar-event").textContent = "Update event";
  calendarEventCancelEdit.hidden = false;
  document.querySelector("#calendar-event-title").focus();
}

function resetReminderForm() {
  editingReminderId = undefined;
  reminderForm.reset();
  document.querySelector("#reminder-timezone").value =
    Intl.DateTimeFormat().resolvedOptions().timeZone;
  document.querySelector("#reminder-form-heading").textContent =
    "Create a reminder";
  document.querySelector("#save-reminder").textContent = "Save reminder";
  reminderCancelEdit.hidden = true;
}

function setReminderOptions(select, items, emptyLabel) {
  select.replaceChildren(new Option(emptyLabel, ""));
  for (const item of items) {
    select.add(new Option(item.title, item.id));
  }
}

async function loadReminderOptions() {
  const start = new Date();
  start.setFullYear(start.getFullYear() - 1);
  const end = new Date();
  end.setFullYear(end.getFullYear() + 5);
  const eventsQuery = new URLSearchParams({
    start: start.toISOString(),
    end: end.toISOString(),
    limit: "200",
  });
  const [tasks, events] = await Promise.all([
    request("/api/v1/workspace-tasks?limit=200"),
    request(`/api/v1/calendar-events?${eventsQuery}`),
  ]);
  setReminderOptions(
    document.querySelector("#reminder-task"),
    tasks,
    "No task",
  );
  setReminderOptions(
    document.querySelector("#reminder-event"),
    events,
    "No event",
  );
}

function renderReminders(reminders) {
  reminderList.replaceChildren();
  if (reminders.length === 0) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No reminders yet. Create one to plan a follow-up.";
    reminderList.append(empty);
    return;
  }
  for (const reminder of reminders) {
    const card = document.createElement("article");
    card.className = "note-card";
    const title = document.createElement("h3");
    title.textContent = reminder.title;
    const description = document.createElement("p");
    description.className = "note-card-body";
    description.textContent = reminder.description || "No details.";
    const metadata = document.createElement("div");
    metadata.className = "task-metadata";
    const dateTime = document.createElement("span");
    dateTime.className = "note-tag";
    dateTime.textContent = formatEventDateTime(
      reminder.scheduled_at,
      reminder.timezone,
    );
    const status = document.createElement("span");
    status.className = "note-tag";
    status.textContent =
      reminder.status === "completed" && reminder.last_fired_at
        ? `Delivered ${formatEventDateTime(reminder.last_fired_at, reminder.timezone)}`
        : reminder.status;
    metadata.append(dateTime, status);
    if (reminder.status === "scheduled" && reminder.last_fired_at) {
      const lastDelivered = document.createElement("span");
      lastDelivered.className = "note-tag";
      lastDelivered.textContent =
        `Last delivered ${formatEventDateTime(reminder.last_fired_at, reminder.timezone)}`;
      metadata.append(lastDelivered);
    }
    if (reminder.recurrence_rule) {
      const recurrence = document.createElement("span");
      recurrence.className = "note-tag";
      recurrence.textContent = `Repeats ${reminder.recurrence_rule}`;
      metadata.append(recurrence);
    }
    if (reminder.task_title || reminder.event_title) {
      const link = document.createElement("span");
      link.className = "note-tag";
      link.textContent = `Linked to ${reminder.task_title || reminder.event_title}`;
      metadata.append(link);
    }
    const actions = document.createElement("div");
    actions.className = "note-actions";
    const actionSet =
      reminder.status === "scheduled"
        ? [
            ["edit", "Edit"],
            ["snooze", "Snooze 15m"],
            ["dismiss", "Dismiss"],
            ["delete", "Delete"],
            ["history", "History"],
          ]
        : [
            ["delete", "Delete"],
            ["history", "History"],
          ];
    for (const [action, label] of actionSet) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "note-action";
      button.dataset.reminderAction = action;
      button.dataset.reminderId = reminder.id;
      button.textContent = label;
      actions.append(button);
    }
    card.append(title, description, metadata, actions);
    reminderList.append(card);
  }
}

async function loadReminders() {
  try {
    const [reminders] = await Promise.all([
      request("/api/v1/reminders?include_inactive=true&limit=200"),
      loadReminderOptions(),
    ]);
    renderReminders(reminders);
  } catch (error) {
    showToast(`Could not load reminders: ${error.message}`);
  }
}

async function openReminderForEdit(reminderId) {
  const reminder = await request(`/api/v1/reminders/${reminderId}`);
  editingReminderId = reminder.id;
  document.querySelector("#reminder-title").value = reminder.title;
  document.querySelector("#reminder-description").value = reminder.description;
  document.querySelector("#reminder-scheduled-at").value =
    formatLocalDateTime(reminder.scheduled_at);
  document.querySelector("#reminder-timezone").value = reminder.timezone;
  document.querySelector("#reminder-recurrence").value =
    reminder.recurrence_rule || "";
  document.querySelector("#reminder-task").value = reminder.task_id || "";
  document.querySelector("#reminder-event").value = reminder.event_id || "";
  document.querySelector("#reminder-form-heading").textContent = "Edit reminder";
  document.querySelector("#save-reminder").textContent = "Update reminder";
  reminderCancelEdit.hidden = false;
  document.querySelector("#reminder-title").focus();
}

function hideGlobalSearch() {
  globalSearchResults.hidden = true;
}

function renderGlobalSearchResults(notes, tasks) {
  globalSearchResults.replaceChildren();
  const results = [
    ...notes.map((note) => ({
      type: "note",
      id: note.id,
      title: note.title,
      preview: note.body,
    })),
    ...tasks.map((task) => ({
      type: "task",
      id: task.id,
      title: task.title,
      preview: task.description,
    })),
  ];

  if (results.length === 0) {
    const empty = document.createElement("p");
    empty.className = "global-search-empty";
    empty.textContent = "No local notes or personal tasks match. Other services are not searched.";
    globalSearchResults.append(empty);
    globalSearchResults.hidden = false;
    return;
  }

  for (const result of results) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "global-search-result";
    button.dataset.resultType = result.type;
    button.dataset.resultId = result.id;
    const kind = document.createElement("span");
    kind.className = "search-result-kind";
    kind.textContent = result.type === "note" ? "NOTE" : "TASK";
    const copy = document.createElement("span");
    copy.className = "search-result-copy";
    const title = document.createElement("strong");
    title.textContent = result.title;
    const preview = document.createElement("span");
    preview.textContent = result.preview || "No description.";
    copy.append(title, preview);
    button.append(kind, copy);
    globalSearchResults.append(button);
  }

  const limit = document.createElement("p");
  limit.className = "global-search-footnote";
  limit.textContent = "Showing up to 8 results per workspace.";
  globalSearchResults.append(limit);
  globalSearchResults.hidden = false;
}

async function searchLocalWorkspaces() {
  const query = globalSearch.value.trim();
  const sequence = ++globalSearchSequence;
  if (!query) {
    hideGlobalSearch();
    return;
  }

  const parameters = new URLSearchParams({ query, limit: "8" });
  globalSearchResults.replaceChildren();
  const searching = document.createElement("p");
  searching.className = "global-search-empty";
  searching.textContent = "Searching local notes and tasks…";
  globalSearchResults.append(searching);
  globalSearchResults.hidden = false;
  try {
    const suffix = parameters.toString();
    const [notes, tasks] = await Promise.all([
      request(`/api/v1/notes?${suffix}`),
      request(`/api/v1/workspace-tasks?${suffix}`),
    ]);
    if (sequence !== globalSearchSequence) return;
    renderGlobalSearchResults(notes, tasks);
  } catch (error) {
    if (sequence !== globalSearchSequence) return;
    globalSearchResults.replaceChildren();
    const failure = document.createElement("p");
    failure.className = "global-search-empty";
    failure.textContent = `Search failed: ${error.message}`;
    globalSearchResults.append(failure);
    globalSearchResults.hidden = false;
  }
}

function renderCapabilities(capabilities) {
  const list = document.querySelector("#capability-list");
  list.replaceChildren();

  for (const [name, capability] of Object.entries(capabilities)) {
    const row = document.createElement("div");
    row.className = "capability-row";

    const dot = document.createElement("span");
    dot.className = `status-dot ${capability.status === "available" ? "" : "status-offline"}`;

    const copy = document.createElement("div");
    copy.className = "capability-copy";
    const label = document.createElement("div");
    label.className = "capability-name";
    label.textContent = name.replaceAll("_", " ");
    const description = document.createElement("div");
    description.className = "capability-description";
    description.textContent = capability.description;
    copy.append(label, description);

    const status = document.createElement("span");
    status.className = `capability-status ${capability.status}`;
    status.textContent = capability.status;
    row.append(dot, copy, status);
    list.append(row);
  }
}

async function loadDashboard() {
  const [health, capabilities] = await Promise.all([
    request("/api/v1/health"),
    request("/api/v1/capabilities"),
  ]);
  document.querySelector("#api-status").textContent =
    health.status === "ready" ? "Connected" : "Unavailable";
  document.querySelector("#sqlite-status").textContent =
    health.database === "ready" ? "Connected" : "Unavailable";
  const connEl = document.querySelector("#connection-label");
  if (connEl) {
    connEl.textContent = health.status === "ready" ? "Backend connected" : "Backend unavailable";
  }
  document.querySelector("#last-updated").textContent =
    `Updated ${new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(new Date())}`;
  const aiStatusEl = document.querySelector("#ai-status");
  if (aiStatusEl && capabilities.chat) {
    aiStatusEl.textContent = capabilities.chat.status === "available" ? "Connected" : capabilities.chat.status;
    document.querySelector("#ai-status-foot").textContent = capabilities.chat.description;
  }
  const subtitleEl = document.querySelector("#overview-subtitle");
  if (subtitleEl && capabilities.chat) {
    subtitleEl.textContent =
      capabilities.chat.status === "available"
        ? "Your unified workspace is connected to SQLite and Google Gemini alongside local planning, research, and approval-gated automation."
        : "Your local workspace is connected to SQLite. No external AI provider is configured, so local planning and retrieval run offline.";
  }
  const voiceStatusEl = document.querySelector("#voice-status");
  if (voiceStatusEl && capabilities.voice) {
    voiceStatusEl.textContent = capabilities.voice.status;
    document.querySelector("#voice-status-foot").textContent = capabilities.voice.description;
  }
  renderCapabilities(capabilities);
  if (typeof window.loadPersonalSection === "function") {
    window.loadPersonalSection("overview");
  }
  if (typeof window.mardaInitAlarmConfig === "function") {
    window.mardaInitAlarmConfig();
  }
  connectEvents();
}

function connectEvents() {
  if (eventSocket) eventSocket.close();
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  eventSocket = new WebSocket(`${protocol}//${window.location.host}/api/v1/events`);
  const label = document.querySelector("#websocket-status");
  eventSocket.addEventListener("open", () => {
    label.textContent = "Live updates connected";
    eventSocket.send("ping");
  });
  eventSocket.addEventListener("message", (event) => {
    const data = JSON.parse(event.data);
    if (data.type === "service.status" || data.type === "pong") {
      label.textContent = "Live updates connected";
    } else if (data.type === "reminder.due") {
      showToast(`Reminder: ${data.data.title}`);
      if (!document.querySelector("#reminders-content").hidden) loadReminders();
      if (typeof window.mardaAlarmHandleEvent === "function") {
        window.mardaAlarmHandleEvent({
          item_type: "reminder",
          item_id: data.data?.id || "",
          item_title: data.data?.title || "Scheduled Reminder",
          phase: "due",
          title: `Reminder: ${data.data?.title || "Scheduled Reminder"}`,
          body: data.data?.description || "",
          section: "reminders",
        });
      }
    } else if (data.type === "schedule.alarm") {
      const alarm = data.data || {};
      if (typeof window.mardaAlarmHandleEvent === "function") {
        window.mardaAlarmHandleEvent(alarm);
      }
      if (typeof window.mardaRefreshRelatedSections === "function" && alarm.section && !alarm.is_test) {
        window.mardaRefreshRelatedSections([alarm.section, "notifications", "overview"]);
      }
    } else if (data.type === "notification.created") {
      showToast(`Alert (${data.data.priority}): ${data.data.title}`);
      if (!document.querySelector("#notifications-content").hidden && typeof window.loadPersonalSection === "function") {
        window.loadPersonalSection("notifications");
      }
    } else if (
      data.type === "task.reconciliation_required" &&
      !document.querySelector("#reminders-content").hidden
    ) {
      loadReminders();
    } else if (data.type === "voice.state" && typeof window.mardaVoiceHandleEvent === "function") {
      window.mardaVoiceHandleEvent(data.data || {});
    } else if (data.type === "camera.command" && typeof window.mardaCameraHandleCommand === "function") {
      window.mardaCameraHandleCommand(data.data || {});
    } else if (data.type === "security.alert") {
      const al = data.data || {};
      showToast(`🛡️ Security Alert: ${al.title || "Suspicious activity detected"}`);
      if (typeof window.refreshMardaSecurityGuard === "function") {
        window.refreshMardaSecurityGuard();
      }
    } else if (typeof window.mardaSocialHandleEvent === "function") {
      window.mardaSocialHandleEvent(data);
    }
  });
  eventSocket.addEventListener("close", () => {
    label.textContent = "Live updates disconnected";
  });
}

loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  loginError.hidden = true;
  const bootstrapToken = tokenInput.value;
  tokenInput.value = "";
  try {
    const session = await request("/api/v1/session", {
      method: "POST",
      body: JSON.stringify({ bootstrap_token: bootstrapToken }),
    });
    updateSignedInUser(session?.owner_name);
    showDashboard();
    await loadDashboard();
  } catch (error) {
    showLogin(error.message);
  }
});

document.querySelector("#sign-out").addEventListener("click", async () => {
  try {
    await request("/api/v1/session", { method: "DELETE" });
    showLogin();
  } catch (error) {
    showToast(error.message);
  }
});

document.querySelector("#quick-unlock-btn")?.addEventListener("click", async () => {
  try {
    const session = await request("/api/v1/session/local-unlock", { method: "POST" });
    updateSignedInUser(session?.owner_name);
    showDashboard();
    await loadDashboard();
  } catch (error) {
    showLogin(error.message);
  }
});

document.querySelectorAll(".nav-item").forEach((item) => {
  item.addEventListener("click", () => showSection(item.dataset.section));
});

function setTheme(theme) {
  const isLight = theme === "light";
  document.documentElement.dataset.theme = isLight ? "light" : "dark";
  themeToggle.setAttribute("aria-pressed", String(isLight));
  themeToggle.setAttribute(
    "aria-label",
    isLight ? "Switch to dark theme" : "Switch to light theme",
  );
  themeToggle.title = isLight ? "Switch to dark theme" : "Switch to light theme";
}

function setSidebarCollapsed(collapsed) {
  document.body.classList.toggle("sidebar-collapsed", collapsed);
  sidebarToggle.setAttribute("aria-expanded", String(!collapsed));
  sidebarToggle.setAttribute(
    "aria-label",
    collapsed ? "Expand navigation" : "Collapse navigation",
  );
  sidebarToggle.title = collapsed ? "Expand navigation" : "Collapse navigation";
}

setTheme(localStorage.getItem("marda-theme"));
setSidebarCollapsed(localStorage.getItem("marda-sidebar-collapsed") === "true");

themeToggle.addEventListener("click", () => {
  const nextTheme = document.documentElement.dataset.theme === "light"
    ? "dark"
    : "light";
  setTheme(nextTheme);
  localStorage.setItem("marda-theme", nextTheme);
});

sidebarToggle.addEventListener("click", () => {
  const collapsed = !document.body.classList.contains("sidebar-collapsed");
  setSidebarCollapsed(collapsed);
  localStorage.setItem("marda-sidebar-collapsed", String(collapsed));
});

document.querySelectorAll("[data-quick-action]").forEach((button) => {
  button.addEventListener("click", () => {
    if (button.dataset.quickAction === "note") {
      showSection("knowledge");
      resetNoteForm();
      document.querySelector("#note-title").focus();
    } else if (button.dataset.quickAction === "task") {
      showSection("tasks");
      resetWorkspaceTaskForm();
      document.querySelector("#workspace-task-title").focus();
    } else if (button.dataset.quickAction === "search") {
      globalSearch.focus();
    }
  });
});

noteForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = {
    title: document.querySelector("#note-title").value,
    body: document.querySelector("#note-body").value,
    tags: document.querySelector("#note-tags").value
      .split(",")
      .map((tag) => tag.trim())
      .filter(Boolean),
  };
  const submitButton = document.querySelector("#save-note");
  submitButton.disabled = true;
  try {
    await request(
      editingNoteId
        ? `/api/v1/notes/${editingNoteId}`
        : "/api/v1/notes",
      {
        method: editingNoteId ? "PATCH" : "POST",
        body: JSON.stringify(payload),
      },
    );
    resetNoteForm();
    await loadNotes();
    showToast("Note saved locally.");
  } catch (error) {
    showToast(`Could not save note: ${error.message}`);
  } finally {
    submitButton.disabled = false;
  }
});

noteCancelEdit.addEventListener("click", resetNoteForm);

noteSearch.addEventListener("input", () => {
  window.clearTimeout(noteSearchTimer);
  noteSearchTimer = window.setTimeout(loadNotes, 250);
});

noteList.addEventListener("click", async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest("button[data-action]");
  if (!button) return;
  const { action, noteId } = button.dataset;
  if (!noteId) return;

  if (action === "edit") {
    try {
      await openNoteForEdit(noteId);
    } catch (error) {
      showToast(`Could not open note: ${error.message}`);
    }
    return;
  }

  try {
    const note = await request(`/api/v1/notes/${noteId}`);
    if (!window.confirm(`Delete "${note.title}"? This cannot be undone.`)) return;
    await request(`/api/v1/notes/${noteId}?confirmed=true`, {
      method: "DELETE",
    });
    if (editingNoteId === noteId) resetNoteForm();
    await loadNotes();
    showToast("Note deleted.");
  } catch (error) {
    showToast(`Could not delete note: ${error.message}`);
  }
});

workspaceTaskForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const dueValue = document.querySelector("#workspace-task-due").value;
  const payload = {
    title: document.querySelector("#workspace-task-title").value,
    description: document.querySelector("#workspace-task-description").value,
    priority: document.querySelector("#workspace-task-priority").value,
    due_at: dueValue ? new Date(dueValue).toISOString() : null,
    project_id: workspaceTaskProject.value || null,
    parent_task_id: workspaceTaskParent.value || null,
    category_ids: selectedValues(workspaceTaskCategorySelect),
    progress: Number(document.querySelector("#workspace-task-progress").value),
    recurrence_rule:
      document.querySelector("#workspace-task-recurrence").value || null,
    recurrence_timezone:
      document.querySelector("#workspace-task-recurrence").value
        ? document.querySelector("#workspace-task-timezone").value
        : null,
  };
  const dependencies = selectedValues(workspaceTaskDependencies);
  const submitButton = document.querySelector("#save-workspace-task");
  submitButton.disabled = true;
  try {
    const savedTask = await request(
      editingWorkspaceTaskId
        ? `/api/v1/workspace-tasks/${editingWorkspaceTaskId}`
        : "/api/v1/workspace-tasks",
      {
        method: editingWorkspaceTaskId ? "PATCH" : "POST",
        body: JSON.stringify(payload),
      },
    );
    try {
      await request(`/api/v1/workspace-tasks/${savedTask.id}/dependencies`, {
        method: "PUT",
        body: JSON.stringify({ depends_on_task_ids: dependencies }),
      });
    } catch (error) {
      await loadWorkspaceTasks();
      showToast(`Task saved, but dependencies were not updated: ${error.message}`);
      return;
    }
    resetWorkspaceTaskForm();
    await loadWorkspaceProjects();
    await loadWorkspaceCategories();
    await loadWorkspaceTasks();
    showToast("Task saved locally.");
  } catch (error) {
    showToast(`Could not save task: ${error.message}`);
  } finally {
    submitButton.disabled = false;
  }
});

workspaceTaskCancelEdit.addEventListener("click", resetWorkspaceTaskForm);
document.querySelector("#workspace-task-recurrence").addEventListener(
  "change",
  updateTaskTimezoneNote,
);

workspaceTaskSearch.addEventListener("input", () => {
  window.clearTimeout(workspaceTaskSearchTimer);
  workspaceTaskSearchTimer = window.setTimeout(loadWorkspaceTasks, 250);
});

document.querySelector("#workspace-tasks-clear-done-btn")?.addEventListener("click", async () => {
  if (!window.confirm("Delete all completed tasks? Open and in-progress tasks will be kept.")) return;
  try {
    const res = await request("/api/v1/workspace-tasks/clear-completed", { method: "POST" });
    showToast(`Cleared ${res?.cleared || 0} completed task(s).`);
    await loadWorkspaceTasks();
  } catch (err) {
    showToast(`Could not clear tasks: ${err.message}`);
  }
});

workspaceTaskList.addEventListener("click", async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest("button[data-task-action]");
  if (!button) return;
  const { taskAction, taskId } = button.dataset;
  if (!taskId) return;

  try {
    if (taskAction === "edit") {
      await openWorkspaceTaskForEdit(taskId);
      return;
    }
    const task = await request(`/api/v1/workspace-tasks/${taskId}`);
    if (taskAction === "status") {
      const status = task.status === "open"
        ? "in_progress"
        : task.status === "in_progress"
          ? "completed"
          : "open";
      await request(`/api/v1/workspace-tasks/${taskId}`, {
        method: "PATCH",
        body: JSON.stringify({ status }),
      });
      await loadWorkspaceTasks();
      showToast(`Task marked ${status.replaceAll("_", " ")}.`);
      return;
    }

    if (!window.confirm(`Delete "${task.title}"? This cannot be undone.`)) return;
    await request(`/api/v1/workspace-tasks/${taskId}?confirmed=true`, {
      method: "DELETE",
    });
    if (editingWorkspaceTaskId === taskId) resetWorkspaceTaskForm();
    await loadWorkspaceTasks();
    showToast("Task deleted.");
  } catch (error) {
    showToast(`Could not update task: ${error.message}`);
  }
});

workspaceTaskList.addEventListener("toggle", async (event) => {
  if (!(event.target instanceof HTMLDetailsElement) || !event.target.open) return;
  if (event.target.dataset.historyLoaded === "true") return;
  const taskId = event.target.dataset.taskHistory;
  const historyList = event.target.querySelector(".task-history-list");
  if (!taskId || !historyList) return;
  event.target.dataset.historyLoaded = "true";
  try {
    const history = await request(`/api/v1/workspace-tasks/${taskId}/history`);
    historyList.replaceChildren();
    if (history.length === 0) {
      const empty = document.createElement("li");
      empty.textContent = "No history yet.";
      historyList.append(empty);
      return;
    }
    for (const entry of history) {
      const item = document.createElement("li");
      const fields = entry.changed_fields.join(", ");
      item.textContent = `${entry.action}: ${fields} · ${entry.created_at} UTC`;
      historyList.append(item);
    }
  } catch (error) {
    event.target.dataset.historyLoaded = "false";
    showToast(`Could not load task history: ${error.message}`);
  }
}, true);

workspaceProjectForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await request(
      editingWorkspaceProjectId
        ? `/api/v1/workspace-projects/${editingWorkspaceProjectId}`
        : "/api/v1/workspace-projects",
      {
      method: editingWorkspaceProjectId ? "PATCH" : "POST",
      body: JSON.stringify({
        name: document.querySelector("#workspace-project-name").value,
        description: document.querySelector("#workspace-project-description").value,
      }),
      },
    );
    resetWorkspaceProjectForm();
    await loadWorkspaceProjects();
    await loadWorkspaceTasks();
    showToast("Project saved locally.");
  } catch (error) {
    showToast(`Could not save project: ${error.message}`);
  }
});

workspaceProjectList.addEventListener("click", async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest("button[data-project-action]");
  if (!button) return;
  const { projectAction, projectId } = button.dataset;
  if (!projectAction || !projectId) return;
  try {
    const project = workspaceProjects.find((item) => item.id === projectId);
    if (projectAction === "edit" && project) {
      editingWorkspaceProjectId = projectId;
      document.querySelector("#workspace-project-name").value = project.name;
      document.querySelector("#workspace-project-description").value =
        project.description;
      document.querySelector("#save-workspace-project").textContent =
        "Update project";
      document.querySelector("#cancel-workspace-project-edit").hidden = false;
      return;
    }
    if (projectAction === "archive") {
      if (!window.confirm(
        `Archive "${project?.name || "project"}"? Its tasks will be kept.`,
      )) return;
      await request(`/api/v1/workspace-projects/${projectId}`, {
        method: "DELETE",
      });
    } else if (projectAction === "restore") {
      await request(`/api/v1/workspace-projects/${projectId}`, {
        method: "PATCH",
        body: JSON.stringify({ status: "active" }),
      });
    }
    await loadWorkspaceProjects();
    await loadWorkspaceTasks();
  } catch (error) {
    showToast(`Could not update project: ${error.message}`);
  }
});

workspaceCategoryForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await request(
      editingWorkspaceCategoryId
        ? `/api/v1/workspace-task-categories/${editingWorkspaceCategoryId}`
        : "/api/v1/workspace-task-categories",
      {
      method: editingWorkspaceCategoryId ? "PATCH" : "POST",
      body: JSON.stringify({
        name: document.querySelector("#workspace-category-name").value,
      }),
      },
    );
    resetWorkspaceCategoryForm();
    await loadWorkspaceCategories();
    await loadWorkspaceTasks();
    showToast("Category saved locally.");
  } catch (error) {
    showToast(`Could not save category: ${error.message}`);
  }
});

workspaceCategoryList.addEventListener("click", async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest("button[data-category-action]");
  if (!button) return;
  const { categoryId, categoryAction } = button.dataset;
  if (!categoryId) return;
  const category = workspaceCategories.find((item) => item.id === categoryId);
  if (categoryAction === "edit" && category) {
    editingWorkspaceCategoryId = categoryId;
    document.querySelector("#workspace-category-name").value = category.name;
    document.querySelector("#save-workspace-category").textContent =
      "Update category";
    document.querySelector("#cancel-workspace-category-edit").hidden = false;
    return;
  }
  if (!window.confirm(
    `Delete category "${category?.name || ""}"? It will be removed from tasks.`,
  )) return;
  try {
    await request(
      `/api/v1/workspace-task-categories/${categoryId}?confirmed=true`,
      { method: "DELETE" },
    );
    await loadWorkspaceCategories();
    await loadWorkspaceTasks();
    showToast("Category deleted.");
  } catch (error) {
    showToast(`Could not delete category: ${error.message}`);
  }
});

calendarEventForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const start = document.querySelector("#calendar-event-start").value;
  const end = document.querySelector("#calendar-event-end").value;
  const payload = {
    title: document.querySelector("#calendar-event-title").value,
    description: document.querySelector("#calendar-event-description").value,
    starts_at: start ? new Date(start).toISOString() : null,
    ends_at: end ? new Date(end).toISOString() : null,
    timezone: document.querySelector("#calendar-event-timezone").value,
  };
  try {
    await request(
      editingCalendarEventId
        ? `/api/v1/calendar-events/${editingCalendarEventId}`
        : "/api/v1/calendar-events",
      {
        method: editingCalendarEventId ? "PATCH" : "POST",
        body: JSON.stringify(payload),
      },
    );
    resetCalendarEventForm();
    await loadCalendarEvents();
    showToast("Calendar event saved locally.");
  } catch (error) {
    showToast(`Could not save calendar event: ${error.message}`);
  }
});

calendarEventList.addEventListener("click", async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest("button[data-calendar-action]");
  if (!button) return;
  const { calendarAction, eventId } = button.dataset;
  if (!calendarAction || !eventId) return;
  if (calendarAction === "edit") {
    try {
      await openCalendarEventForEdit(eventId);
    } catch (error) {
      showToast(`Could not open calendar event: ${error.message}`);
    }
    return;
  }
  const title = button.closest(".note-card")?.querySelector("h3")?.textContent;
  if (!window.confirm(`Delete "${title || "event"}"? This cannot be undone.`)) {
    return;
  }
  try {
    await request(`/api/v1/calendar-events/${eventId}?confirmed=true`, {
      method: "DELETE",
    });
    await loadCalendarEvents();
    showToast("Calendar event deleted.");
  } catch (error) {
    showToast(`Could not delete calendar event: ${error.message}`);
  }
});

document.querySelector("#reminder-task").addEventListener("change", (event) => {
  if (event.target.value) document.querySelector("#reminder-event").value = "";
});

document.querySelector("#reminder-event").addEventListener("change", (event) => {
  if (event.target.value) document.querySelector("#reminder-task").value = "";
});

reminderForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const scheduledAt = document.querySelector("#reminder-scheduled-at").value;
  const payload = {
    title: document.querySelector("#reminder-title").value,
    description: document.querySelector("#reminder-description").value,
    scheduled_at: scheduledAt ? new Date(scheduledAt).toISOString() : null,
    timezone: document.querySelector("#reminder-timezone").value,
    recurrence_rule:
      document.querySelector("#reminder-recurrence").value || null,
    task_id: document.querySelector("#reminder-task").value || null,
    event_id: document.querySelector("#reminder-event").value || null,
  };
  try {
    await request(
      editingReminderId
        ? `/api/v1/reminders/${editingReminderId}`
        : "/api/v1/reminders",
      {
        method: editingReminderId ? "PATCH" : "POST",
        body: JSON.stringify(payload),
      },
    );
    resetReminderForm();
    await loadReminders();
    showToast("Reminder saved locally.");
  } catch (error) {
    showToast(`Could not save reminder: ${error.message}`);
  }
});

reminderList.addEventListener("click", async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest("button[data-reminder-action]");
  if (!button) return;
  const { reminderAction, reminderId } = button.dataset;
  if (!reminderAction || !reminderId) return;
  if (reminderAction === "edit") {
    try {
      await loadReminderOptions();
      await openReminderForEdit(reminderId);
    } catch (error) {
      showToast(`Could not open reminder: ${error.message}`);
    }
    return;
  }
  try {
    if (reminderAction === "snooze") {
      await request(`/api/v1/reminders/${reminderId}/snooze`, {
        method: "POST",
        body: JSON.stringify({
          until: new Date(Date.now() + 15 * 60 * 1000).toISOString(),
        }),
      });
      showToast("Reminder snoozed for 15 minutes.");
    } else if (reminderAction === "dismiss") {
      await request(`/api/v1/reminders/${reminderId}/dismiss`, {
        method: "POST",
      });
      showToast("Reminder dismissed.");
    } else if (reminderAction === "delete") {
      const title =
        button.closest(".note-card")?.querySelector("h3")?.textContent ||
        "reminder";
      if (!window.confirm(`Delete "${title}"? This cannot be undone.`)) return;
      await request(`/api/v1/reminders/${reminderId}?confirmed=true`, {
        method: "DELETE",
      });
      showToast("Reminder deleted.");
    } else if (reminderAction === "history") {
      const history = await request(
        `/api/v1/reminders/${reminderId}/history`,
      );
      const card = button.closest(".note-card");
      const historyView = document.createElement("p");
      historyView.className = "note-card-body";
      historyView.textContent = history.length
        ? history
            .map(
              (entry) =>
                `${entry.action} · ${formatEventDateTime(entry.created_at, Intl.DateTimeFormat().resolvedOptions().timeZone)}`,
            )
            .join(" | ")
        : "No history is available.";
      card.append(historyView);
      button.disabled = true;
      return;
    }
    await loadReminders();
  } catch (error) {
    showToast(`Could not update reminder: ${error.message}`);
  }
});

document.querySelector("#cancel-workspace-project-edit").addEventListener(
  "click",
  resetWorkspaceProjectForm,
);
document.querySelector("#cancel-workspace-category-edit").addEventListener(
  "click",
  resetWorkspaceCategoryForm,
);
calendarEventCancelEdit.addEventListener("click", resetCalendarEventForm);
reminderCancelEdit.addEventListener("click", resetReminderForm);

globalSearch.addEventListener("input", () => {
  window.clearTimeout(globalSearchTimer);
  globalSearchTimer = window.setTimeout(searchLocalWorkspaces, 250);
});

globalSearch.addEventListener("keydown", (event) => {
  if (event.key === "Escape") hideGlobalSearch();
});

document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    globalSearch.focus();
    globalSearch.select();
  }
});

globalSearchResults.addEventListener("click", async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest("button[data-result-type]");
  if (!button) return;
  const { resultType, resultId } = button.dataset;
  if (!resultType || !resultId) return;

  globalSearch.value = "";
  hideGlobalSearch();
  if (resultType === "note") {
    showSection("knowledge");
    try {
      await openNoteForEdit(resultId);
    } catch (error) {
      showToast(`Could not open note: ${error.message}`);
    }
  } else if (resultType === "task") {
    showSection("tasks");
    try {
      await openWorkspaceTaskForEdit(resultId);
    } catch (error) {
      showToast(`Could not open task: ${error.message}`);
    }
  }
});

document.addEventListener("click", (event) => {
  if (!(event.target instanceof Node)) return;
  if (!globalSearchResults.contains(event.target) && event.target !== globalSearch) {
    hideGlobalSearch();
  }
});

async function initialize() {
  resetWorkspaceTaskForm();
  resetCalendarEventForm();
  resetReminderForm();
  try {
    const session = await request("/api/v1/session");
    if (!session.authenticated) {
      showLogin();
      return;
    }
    updateSignedInUser(session.owner_name);
    showDashboard();
    await loadDashboard();
  } catch {
    showLogin("Could not reach MARDA. Check that the local service is running.");
  }
}

initialize();
