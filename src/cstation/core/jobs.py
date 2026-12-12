"""Async-ready job runner with per-target mutex locking and SQLite persistence."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .db import CoreDB


class JobError(RuntimeError):
    """Base error for JobRunner failures."""


class TargetLockedError(JobError):
    """Raised when an operation is already running on the same target."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class JobRecord:
    """Structured result of a tracked job execution."""

    id: str
    workspace_id: str
    command: str
    target: Optional[str]
    status: str
    exit_code: int
    actor: str
    started_at: str
    finished_at: str
    log_text: str


class JobRunner:
    """Executes operations with per-target locks, streaming callbacks, and SQLite job persistence."""

    def __init__(self, db: CoreDB) -> None:
        self.db = db
        self._meta_lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def _get_lock(self, key: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def run_job(
        self,
        workspace_id: str,
        command: str,
        fn: Callable[[Callable[[str], None]], Any],
        *,
        target: Optional[str] = None,
        actor: str = "cli",
        on_log: Optional[Callable[[str], None]] = None,
        lock_key: Optional[str] = None,
        raise_on_error: bool = False,
    ) -> JobRecord:
        """Run `fn(emit)` under an optional per-target lock and persist logs & status."""
        effective_lock_key = lock_key if lock_key is not None else (f"{workspace_id}:{target}" if target else None)
        lock: Optional[threading.Lock] = None
        if effective_lock_key:
            lock = self._get_lock(effective_lock_key)
            if not lock.acquire(blocking=False):
                raise TargetLockedError(
                    f"Another operation is already running on '{target or effective_lock_key}'."
                )

        job_id = str(uuid.uuid4())
        started_at = _utc_now()
        lines: list[str] = []

        def emit(line: str) -> None:
            text = str(line)
            lines.append(text)
            if on_log is not None:
                on_log(text)

        try:
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO jobs (id, workspace_id, command, target, status, exit_code, actor, started_at, log_text)
                    VALUES (?, ?, ?, ?, 'running', NULL, ?, ?, '')
                    """,
                    (job_id, workspace_id, command, target, actor, started_at),
                )

            exit_code = 0
            status = "succeeded"
            try:
                result = fn(emit)
                if isinstance(result, int) and not isinstance(result, bool):
                    exit_code = result
                    status = "succeeded" if exit_code == 0 else "failed"
                elif result is False:
                    exit_code = 1
                    status = "failed"
            except Exception as exc:
                emit(f"ERROR: {exc}")
                exit_code = 1
                status = "failed"
                if raise_on_error:
                    finished_at = _utc_now()
                    log_text = "\n".join(lines)
                    self._finalize_job(job_id, workspace_id, command, target, status, exit_code, finished_at, log_text)
                    raise

            finished_at = _utc_now()
            log_text = "\n".join(lines)
            self._finalize_job(job_id, workspace_id, command, target, status, exit_code, finished_at, log_text)
            return JobRecord(
                id=job_id,
                workspace_id=workspace_id,
                command=command,
                target=target,
                status=status,
                exit_code=exit_code,
                actor=actor,
                started_at=started_at,
                finished_at=finished_at,
                log_text=log_text,
            )
        finally:
            if lock is not None:
                lock.release()

    def _finalize_job(
        self,
        job_id: str,
        workspace_id: str,
        command: str,
        target: Optional[str],
        status: str,
        exit_code: int,
        finished_at: str,
        log_text: str,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, exit_code = ?, finished_at = ?, log_text = ?
                WHERE id = ?
                """,
                (status, exit_code, finished_at, log_text, job_id),
            )
        self.db.record_audit(
            command,
            workspace_id=workspace_id,
            target=target,
            status="success" if status == "succeeded" else "error",
            message=f"job={job_id} exit_code={exit_code}",
        )

    def list_jobs(self, workspace_id: str = "default", *, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT id, workspace_id, command, target, status, exit_code, actor, started_at, finished_at
                FROM jobs
                WHERE workspace_id = ?
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (workspace_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_job(self, job_id: str) -> Optional[dict[str, Any]]:
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT id, workspace_id, command, target, status, exit_code, actor, started_at, finished_at, log_text
                FROM jobs
                WHERE id = ?
                """,
                (job_id,),
            ).fetchone()
            return dict(row) if row else None
