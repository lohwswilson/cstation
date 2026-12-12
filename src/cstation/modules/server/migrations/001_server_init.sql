-- Server module schema v1: normalized server nodes and time-series metrics

CREATE TABLE IF NOT EXISTS mod_server_nodes (
    id                TEXT PRIMARY KEY,
    workspace_id      TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name              TEXT NOT NULL,
    host              TEXT NOT NULL,
    ssh_user          TEXT NOT NULL DEFAULT 'root',
    ssh_port          INTEGER NOT NULL DEFAULT 22,
    ssh_key_path      TEXT,
    ssh_key_secret_id TEXT,
    provider          TEXT NOT NULL DEFAULT 'static',
    stage             TEXT NOT NULL DEFAULT 'prod',
    region            TEXT NOT NULL DEFAULT 'manual',
    spec_json         TEXT NOT NULL,
    facts_json        TEXT,
    facts_cached_at   TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE(workspace_id, name)
);

CREATE TABLE IF NOT EXISTS mod_server_metrics (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id    TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    server_id       TEXT NOT NULL REFERENCES mod_server_nodes(id) ON DELETE CASCADE,
    server_name     TEXT NOT NULL,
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

CREATE INDEX IF NOT EXISTS idx_mod_server_nodes_ws_name
    ON mod_server_nodes(workspace_id, name);
CREATE INDEX IF NOT EXISTS idx_mod_server_metrics_ws_name_time
    ON mod_server_metrics(workspace_id, server_name, timestamp DESC);
