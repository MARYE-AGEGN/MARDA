CREATE TABLE IF NOT EXISTS workspace_projects (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 200),
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'archived')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_workspace_projects_owner_status
    ON workspace_projects (owner_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS workspace_task_categories (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 80),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_workspace_task_categories_owner_name
    ON workspace_task_categories (owner_id, name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_workspace_task_categories_owner
    ON workspace_task_categories (owner_id, name);

ALTER TABLE workspace_tasks
    ADD COLUMN project_id TEXT REFERENCES workspace_projects(id) ON DELETE SET NULL;
ALTER TABLE workspace_tasks
    ADD COLUMN parent_task_id TEXT REFERENCES workspace_tasks(id) ON DELETE SET NULL;
ALTER TABLE workspace_tasks
    ADD COLUMN progress INTEGER NOT NULL DEFAULT 0
        CHECK (progress BETWEEN 0 AND 100);
CREATE INDEX IF NOT EXISTS idx_workspace_tasks_owner_project
    ON workspace_tasks (owner_id, project_id, due_at);
CREATE INDEX IF NOT EXISTS idx_workspace_tasks_parent
    ON workspace_tasks (owner_id, parent_task_id);

CREATE TABLE IF NOT EXISTS workspace_task_category_assignments (
    task_id TEXT NOT NULL REFERENCES workspace_tasks(id) ON DELETE CASCADE,
    category_id TEXT NOT NULL
        REFERENCES workspace_task_categories(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (task_id, category_id)
);
CREATE INDEX IF NOT EXISTS idx_workspace_task_categories_category
    ON workspace_task_category_assignments (category_id, task_id);

CREATE TABLE IF NOT EXISTS workspace_task_dependencies (
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES workspace_tasks(id) ON DELETE CASCADE,
    depends_on_task_id TEXT NOT NULL
        REFERENCES workspace_tasks(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (task_id, depends_on_task_id),
    CHECK (task_id != depends_on_task_id)
);
CREATE INDEX IF NOT EXISTS idx_workspace_task_dependencies_prerequisite
    ON workspace_task_dependencies (depends_on_task_id, task_id);

CREATE TABLE IF NOT EXISTS workspace_task_history (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('created', 'updated', 'deleted')),
    changed_fields TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(changed_fields)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_workspace_task_history_owner_task
    ON workspace_task_history (owner_id, task_id, sequence);
