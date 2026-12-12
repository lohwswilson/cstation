"""Unit tests for JobRunner (locking, streaming, persistence) and CoreRuntime."""

from __future__ import annotations

import threading

import pytest

from cstation.core.db import CoreDB
from cstation.core.jobs import JobRunner, TargetLockedError
from cstation.core.modules import ModuleRegistry
from cstation.core.runtime import CoreRuntime, get_active_workspace, set_active_workspace
from cstation.core.vault import ENV_MASTER_KEY, EnvKeyProvider, SecretsVault, generate_master_key


def test_job_runner_success_failure_and_streaming(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    runner = JobRunner(db)
    streamed: list[str] = []

    def ok_task(emit):
        emit("step 1")
        emit("step 2")
        return 0

    rec = runner.run_job("default", "vps plan", ok_task, target="sg01", actor="desktop", on_log=streamed.append)
    assert rec.status == "succeeded"
    assert rec.exit_code == 0
    assert streamed == ["step 1", "step 2"]

    stored = runner.get_job(rec.id)
    assert stored is not None
    assert stored["log_text"] == "step 1\nstep 2"
    assert stored["actor"] == "desktop"

    def bad_task(emit):
        emit("starting")
        raise RuntimeError("boom")

    rec_fail = runner.run_job("default", "vps apply", bad_task, target="sg01")
    assert rec_fail.status == "failed"
    assert rec_fail.exit_code == 1
    assert "ERROR: boom" in rec_fail.log_text

    jobs = runner.list_jobs("default")
    assert len(jobs) == 2


def test_job_runner_per_target_mutex_lock(tmp_path):
    db = CoreDB(tmp_path / "cstation.db")
    runner = JobRunner(db)

    entered = threading.Event()
    release = threading.Event()

    def slow_task(emit):
        entered.set()
        release.wait(timeout=5)
        return 0

    t = threading.Thread(target=lambda: runner.run_job("default", "vps apply", slow_task, target="sg01"))
    t.start()
    assert entered.wait(timeout=2)

    try:
        with pytest.raises(TargetLockedError, match="already running"):
            runner.run_job("default", "docker apply", lambda emit: 0, target="sg01")
    finally:
        release.set()
        t.join(timeout=5)


def test_core_runtime_loads_external_module_and_extensions(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_MASTER_KEY, generate_master_key())
    db = CoreDB(tmp_path / "cstation.db")
    vault = SecretsVault(db, key_provider=EnvKeyProvider())
    ext_dir = tmp_path / "ext_mods"
    reg = ModuleRegistry(db=db, external_dir=ext_dir, include_entry_points=False)

    mod_dir = reg.scaffold_module(ext_dir, "demo_ext", name="Demo Ext", depends=["server"])
    # Enhance scaffolded module.py to register a doctor extension hook
    (mod_dir / "module.py").write_text(
        "from __future__ import annotations\n"
        "from pathlib import Path\n"
        "class DemoExtModule:\n"
        "    def __init__(self, manifest):\n"
        "        self.manifest = manifest\n"
        "    def get_migrations_dir(self):\n"
        "        return Path(__file__).parent / 'migrations'\n"
        "    def register_extensions(self, registry):\n"
        "        registry.register('doctor_checks', 'demo_ext_ping', lambda ctx: 'ok', module_id=self.manifest.id)\n",
        encoding="utf-8",
    )

    set_active_workspace(None)
    assert get_active_workspace() is None

    rt = CoreRuntime(db=db, vault=vault, registry=reg)
    activated = rt.activate_workspace_modules(["demo_ext"])
    assert activated == ["server", "demo_ext"]
    assert "demo_ext_ping" in rt.extensions.get("doctor_checks")

    ctx = rt.module_context()
    assert ctx.workspace_id == "default"
    assert ctx.jobs is rt.jobs
