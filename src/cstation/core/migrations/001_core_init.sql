-- Core schema v1 for CStation SQLite WAL store

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workspaces (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS installed_modules (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    module_id    TEXT NOT NULL,
    enabled      INTEGER NOT NULL DEFAULT 1,
    version      TEXT NOT NULL DEFAULT '1.0.0',
    installed_at TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY(workspace_id, module_id)
);

CREATE TABLE IF NOT EXISTS module_migrations (
    module_id   TEXT NOT NULL,
    version     INTEGER NOT NULL,
    name        TEXT NOT NULL,
    applied_at  TEXT NOT NULL,
    PRIMARY KEY(module_id, version)
);

CREATE TABLE IF NOT EXISTS module_kv (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    module_id    TEXT NOT NULL,
    key          TEXT NOT NULL,
    value_json   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY(workspace_id, module_id, key)
);

CREATE TABLE IF NOT EXISTS secrets (
    id          TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    scope_type  TEXT NOT NULL,
    scope_ref   TEXT NOT NULL DEFAULT '',
    key_name    TEXT NOT NULL,
    nonce       BLOB NOT NULL,
    ciphertext  BLOB NOT NULL,
    key_version INTEGER NOT NULL DEFAULT 1,
    updated_at  TEXT NOT NULL,
    UNIQUE(workspace_id, scope_type, scope_ref, key_name)
);

CREATE TABLE IF NOT EXISTS config_revisions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    entity_type  TEXT NOT NULL,
    entity_id    TEXT NOT NULL,
    action       TEXT NOT NULL,
    actor        TEXT NOT NULL DEFAULT 'cli',
    before_json  TEXT,
    after_json   TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id           TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    command      TEXT NOT NULL,
    target       TEXT,
    status       TEXT NOT NULL,
    exit_code    INTEGER,
    actor        TEXT NOT NULL DEFAULT 'cli',
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    log_text     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    timestamp    TEXT NOT NULL,
    command      TEXT NOT NULL,
    target       TEXT,
    status       TEXT NOT NULL,
    duration_ms  INTEGER DEFAULT 0,
    message      TEXT
);

CREATE TABLE IF NOT EXISTS vps_metrics (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id    TEXT NOT NULL DEFAULT 'default',
    vps_name        TEXT NOT NULL,
    timestamp       TEXT NOT NULL,
    load_avg        TEXT,
    memory_used_mb  INTEGER,
    memory_total_mb INTEGER,
    memory_pct      REAL,
    disk_used_gb    REAL,
    disk_total_gb   REAL,
    disk_pct        REAL,
    docker_running  INTEGER,
    docker_total    INTEGER,
    facts_json      TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_log_workspace_time ON audit_log(workspace_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_vps_metrics_workspace_name_time ON vps_metrics(workspace_id, vps_name, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_config_revisions_entity ON config_revisions(workspace_id, entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_jobs_workspace_started ON jobs(workspace_id, started_at DESC);
