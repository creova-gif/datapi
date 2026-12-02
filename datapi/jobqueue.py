"""
Bounded job scheduler for the datapi hosted control plane.

`datapi serve` historically spawned one unbounded thread per POST
/v1/generate. `JobScheduler` adds the M3 queue semantics on top of the
same in-process model:

- global concurrency cap (``max_global``)
- per-tenant concurrency cap (``max_per_tenant``; ``None`` tenant = the
  unauthenticated scaffold bucket)
- bounded queue depth (``max_queue``) — submit returns False → HTTP 429
- cooperative job timeout (``timeout_seconds``) checked between pipeline
  stages; stdlib Python cannot kill a running thread, so a timeout marks
  the job failed rather than terminating in-flight work

All primitives are stdlib (``threading``, ``collections.deque``).
"""

import threading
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

    def _invoke(self, job: Dict[str, Any]) -> None:
        self._runner(job, self.jobs_dir, self.registry, self.timeout_seconds)
