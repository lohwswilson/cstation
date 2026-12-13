-- Container module schema v1: normalized container units with pluggable runtime support

CREATE TABLE IF NOT EXISTS mod_container_units (
    id               TEXT PRIMARY KEY,
    workspace_id     TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    server_id        TEXT REFERENCES mod_server_nodes(id) ON DELETE CASCADE,
    server_name      TEXT NOT NULL,
    name             TEXT NOT NULL,
    fragment_name    TEXT NOT NULL,
    kind             TEXT NOT NULL DEFAULT 'Container',
    service_type     TEXT NOT NULL DEFAULT 'image',
    runtime          TEXT NOT NULL DEFAULT 'docker',
    image            TEXT,
    enabled          INTEGER NOT NULL DEFAULT 1,
    state            TEXT NOT NULL DEFAULT 'present',
    sort_order       INTEGER NOT NULL DEFAULT 0,
    spec_json        TEXT NOT NULL,
    last_status_json TEXT,
    last_checked_at  TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE(workspace_id, server_name, name)
);

CREATE INDEX IF NOT EXISTS idx_mod_container_units_ws_server
    ON mod_container_units(workspace_id, server_name, sort_order, fragment_name);
CREATE INDEX IF NOT EXISTS idx_mod_container_units_server_id
    ON mod_container_units(server_id);
