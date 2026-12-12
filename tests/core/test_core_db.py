"""Unit tests for CoreDB SQLite WAL store, workspaces, module migrations, and KV."""

from __future__ import annotations

import pytest

from cstation.core.db import MAX_KV_BYTES, CoreDB, CoreDBError


def test_core_db_wal_and_default_workspace(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    assert db.schema_version() >= 1
    assert db.quick_check() == "ok"

    with db.transaction() as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert fk == 1

    default_ws = db.get_default_workspace()
    assert default_ws["id"] == "default"
    assert default_ws["name"] == "default"
    assert default_ws["is_default"] == 1


def test_workspace_crud_and_delete_guard(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")

    with pytest.raises(CoreDBError, match="only remaining workspace"):
        db.delete_workspace("default")

    ansis = db.create_workspace("ANSIS", description="ANSIS Prod", make_default=True)
    assert ansis["is_default"] == 1
    assert db.get_default_workspace()["id"] == ansis["id"]

    db.set_default_workspace("default")
    assert db.get_default_workspace()["id"] == "default"
    assert db.delete_workspace("ANSIS") is True
    assert db.get_workspace("ANSIS") is None


def test_module_migrations_and_core_table_guard(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    mig_dir = tmp_path / "mod_migrations"
    mig_dir.mkdir()
    (mig_dir / "001_init.sql").write_text(
        "CREATE TABLE IF NOT EXISTS mod_demo_items (id TEXT PRIMARY KEY, name TEXT NOT NULL);",
        encoding="utf-8",
    )

    applied = db.apply_module_migrations("demo", mig_dir)
    assert applied == [1]
    # Idempotent re-run
    assert db.apply_module_migrations("demo", mig_dir) == []

    # Guardrail rejects ALTER/DROP on core tables
    (mig_dir / "002_bad.sql").write_text(
        "ALTER TABLE workspaces ADD COLUMN evil TEXT;",
        encoding="utf-8",
    )
    with pytest.raises(CoreDBError, match="forbidden DDL on core table 'workspaces'"):
        db.apply_module_migrations("demo", mig_dir)


def test_kv_revisions_and_audit(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    db.kv_set("default", "vps", "node:sg01", {"host": "1.2.3.4", "port": 22})
    assert db.kv_get("default", "vps", "node:sg01") == {"host": "1.2.3.4", "port": 22}
    assert list(db.kv_list("default", "vps", prefix="node:")) == ["node:sg01"]
    assert db.kv_delete("default", "vps", "node:sg01") is True
    assert db.kv_get("default", "vps", "node:sg01") is None

    with pytest.raises(CoreDBError, match="exceeds"):
        db.kv_set("default", "vps", "huge", {"blob": "x" * (MAX_KV_BYTES + 10)})

    rev_id = db.record_revision("default", "vps", "sg01", "create", actor="cli", after={"host": "1.2.3.4"})
    assert rev_id > 0
    revs = db.list_revisions("default", entity_type="vps", entity_id="sg01")
    assert len(revs) == 1
    assert revs[0]["action"] == "create"

    audit_id = db.record_audit("vps plan", workspace_id="default", target="sg01", status="success", duration_ms=42)
    assert audit_id > 0
    audits = db.list_audit(workspace_id="default", command="vps plan")
    assert len(audits) == 1
    assert audits[0]["duration_ms"] == 42
