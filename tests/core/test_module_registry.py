"""Unit tests for ModuleRegistry discovery, topological dependencies, and scaffolding."""

from __future__ import annotations

import json

import pytest

from cstation.core.db import CoreDB
from cstation.core.modules import (
    ModuleDependencyError,
    ModuleNotFoundError,
    ModuleRegistry,
)


def test_discover_official_manifests_and_topological_order(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    reg = ModuleRegistry(db=db, external_dir=tmp_path / "ext", include_entry_points=False)

    manifests = reg.discover()
    assert {"server", "container", "odoo", "hindsight", "dns", "image", "github"}.issubset(
        set(manifests.keys())
    )
    assert "ansible" not in manifests

    order = reg.resolve_load_order(["odoo"])
    assert order.index("server") < order.index("container") < order.index("odoo")


def test_enable_auto_deps_and_disable_reverse_guard(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    reg = ModuleRegistry(db=db, external_dir=tmp_path / "ext", include_entry_points=False)

    # Cannot disable 'container' while 'odoo' or 'hindsight' is enabled
    with pytest.raises(ModuleDependencyError, match="required by active module"):
        reg.disable_module("default", "container")

    # Disable dependents first, then container succeeds
    reg.disable_module("default", "odoo")
    reg.disable_module("default", "hindsight")
    reg.disable_module("default", "container")

    items = {m["id"]: m for m in reg.list_modules("default")}
    assert items["container"]["enabled"] is False
    assert items["odoo"]["enabled"] is False

    # Re-enabling 'odoo' auto-enables 'container' in dependency order
    enabled = reg.enable_module("default", "odoo")
    assert enabled == ["container", "odoo"]
    items_after = {m["id"]: m for m in reg.list_modules("default")}
    assert items_after["container"]["enabled"] is True
    assert items_after["odoo"]["enabled"] is True


def test_cycle_and_missing_module_errors(tmp_path):
    builtin = tmp_path / "mods"
    for mid, dep in (("alpha", "beta"), ("beta", "alpha")):
        d = builtin / mid
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(
            json.dumps({"id": mid, "name": mid, "depends": [dep]}),
            encoding="utf-8",
        )

    reg = ModuleRegistry(builtin_dir=builtin, external_dir=tmp_path / "empty", include_entry_points=False)
    with pytest.raises(ModuleDependencyError, match="Circular module dependency"):
        reg.resolve_load_order(["alpha"])

    with pytest.raises(ModuleNotFoundError):
        reg.get_manifest("does_not_exist")


def test_scaffold_external_module_and_run_migration(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    ext_dir = tmp_path / "ext_modules"
    reg = ModuleRegistry(db=db, external_dir=ext_dir, include_entry_points=False)

    created = reg.scaffold_module(ext_dir, "tailscale", name="Tailscale Mesh", depends=["server"])
    assert (created / "manifest.json").is_file()
    assert (created / "migrations" / "001_init.sql").is_file()
    assert (created / "module.py").is_file()

    discovered = reg.discover(refresh=True)
    assert "tailscale" in discovered
    assert discovered["tailscale"].source == "local"

    reg.enable_module("default", "tailscale")
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mod_tailscale_items'"
        ).fetchone()
        assert row is not None
