"""
Bounded job scheduler for the datapi hosted control plane.

`datapi serve` historically spawned one unbounded thread per POST
/v1/generate. `JobScheduler` adds the M3 queue semantics on top of the
same in-process model:

- global concurrency cap (``max_global``)
- per-tenant concurrency cap (``max_per_tenant``; ``None`` tenant = the
  unauthenticated scaffold bucket)
- bounded queue depth (``max_queue``) — submit returns False → HTTP 429
- job timeout (``timeout_seconds``): with ``ProcessJobRunner`` the worker
  subprocess is hard-killed on expiry; the in-process thread runner only
  gets cooperative between-stage deadline checks

All primitives are stdlib (``threading``, ``subprocess``, ``json``).
"""

import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional


class JobScheduler:
    def __init__(
        self,
        runner: Callable[..., None],
        jobs_dir: Any,
        registry: Any,
        *,
        max_global: int = 4,
        max_per_tenant: Optional[int] = 2,
        max_queue: int = 100,
        timeout_seconds: Optional[float] = 300,
        per_tenant_limit: Optional[Callable[[Optional[str]], Optional[int]]] = None,
    ):
        self._runner = runner
        self.jobs_dir = jobs_dir
        self.registry = registry
        self.max_global = max_global
        self.max_per_tenant = max_per_tenant
        self.max_queue = max_queue
        self.timeout_seconds = timeout_seconds
        self._per_tenant_limit = per_tenant_limit
        self._global_sem = threading.BoundedSemaphore(max_global)
        self._tenant_sems: Dict[Optional[str], tuple] = {}
        self._tenant_lock = threading.Lock()
        self._pending = 0
        self._pending_lock = threading.Lock()

    def _limit_for(self, tenant_id: Optional[str]) -> Optional[int]:
        """Effective per-tenant cap: plan override wins, then the default."""
        if self._per_tenant_limit is not None:
            override = self._per_tenant_limit(tenant_id)
            if override is not None:
                return override
        return self.max_per_tenant

    def _tenant_sem(self, tenant_id: Optional[str]) -> Optional[threading.BoundedSemaphore]:
        limit = self._limit_for(tenant_id)
        if limit is None:
            return None
        with self._tenant_lock:
            entry = self._tenant_sems.get(tenant_id)
            if entry is None or entry[0] != limit:
                entry = (limit, threading.BoundedSemaphore(limit))
                self._tenant_sems[tenant_id] = entry
            return entry[1]

    @property
    def pending(self) -> int:
        with self._pending_lock:
            return self._pending

    def submit(self, job: Dict[str, Any]) -> bool:
        """Queues a job; returns False when the queue is full."""
        with self._pending_lock:
            if self._pending >= self.max_queue:
                return False
            self._pending += 1
        thread = threading.Thread(target=self._run, args=(job,), daemon=True)
        thread.start()
        return True

    def _run(self, job: Dict[str, Any]) -> None:
        counted = True
        try:
            tenant_sem = self._tenant_sem(job.get("tenant_id"))
            with self._global_sem:
                if tenant_sem is not None:
                    with tenant_sem:
                        self._start(job)
                        counted = False
                        self._invoke(job)
                else:
                    self._start(job)
                    counted = False
                    self._invoke(job)
        finally:
            if counted:
                with self._pending_lock:
                    self._pending -= 1

    def _start(self, job: Dict[str, Any]) -> None:
        with self._pending_lock:
            self._pending -= 1

    def cancel(self, job_id: str) -> bool:
        """Best-effort kill of a running job's worker; False if unsupported."""
        cancel = getattr(self._runner, "cancel", None)
        return bool(cancel(job_id)) if cancel is not None else False

    def _invoke(self, job: Dict[str, Any]) -> None:
        current = self.registry.get(job["job_id"])
        if current is not None and current.get("status") == "cancelled":
            return
        self._runner(job, self.jobs_dir, self.registry, self.timeout_seconds)


class ProcessJobRunner:
    """Runner that executes each job in a ``python -m datapi.jobworker``
    subprocess, giving real per-tenant build-worker isolation.

    Unlike the in-process thread runner, the scheduler's
    ``timeout_seconds`` is a hard limit: on expiry the worker process is
    killed (``proc.kill()``), so a hung or runaway generation cannot
    occupy a worker slot forever. The worker still receives the timeout
    as a cooperative backstop for the orphaned-worker case.

    Matches the ``runner`` callable signature used by ``JobScheduler``:
    ``(job, jobs_dir, registry, timeout_seconds)``.
    """

    def __init__(self, python_executable: Optional[str] = None):
        self._python = python_executable or sys.executable
        self._procs: Dict[str, subprocess.Popen] = {}
        self._procs_lock = threading.Lock()

    def cancel(self, job_id: str) -> bool:
        """Kills the live worker subprocess for ``job_id`` if one exists."""
        with self._procs_lock:
            proc = self._procs.get(job_id)
        if proc is None or proc.poll() is not None:
            return False
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            return False
        return True

    def __call__(
        self,
        job: Dict[str, Any],
        jobs_dir: Any,
        registry: Any,
        timeout_seconds: Optional[float],
    ) -> None:
        job_id = job["job_id"]
        registry.update(job_id, status="running")
        jobs_dir = Path(jobs_dir)
        result_path = jobs_dir / "_results" / f"{job_id}.json"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "job_id": job_id,
            "spec": job.get("spec") or {},
            "tenant_id": job.get("tenant_id"),
            "jobs_dir": str(jobs_dir),
            "result_path": str(result_path),
            "timeout_seconds": timeout_seconds,
        }
        proc = subprocess.Popen(
            [self._python, "-m", "datapi.jobworker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        with self._procs_lock:
            self._procs[job_id] = proc
        try:
            _, stderr = proc.communicate(input=json.dumps(payload), timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            registry.update(
                job_id,
                status="timeout",
                error=f"exceeded {timeout_seconds}s job timeout (worker killed)",
            )
            return
        finally:
            with self._procs_lock:
                self._procs.pop(job_id, None)
        if registry.is_cancelled(job_id):
            registry.update(job_id, status="cancelled")
            return
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            tail = (stderr or "")[-2000:]
            registry.update(
                job_id,
                status="failed",
                error=f"worker exited {proc.returncode} without a result: {tail}",
            )
            return
        if result.get("status") == "succeeded":
            registry.update(
                job_id,
                status="succeeded",
                output_dir=result.get("output_dir"),
                files=result.get("files") or [],
            )
        else:
            registry.update(
                job_id,
                status=result.get("status") or "failed",
                error=result.get("error"),
            )
