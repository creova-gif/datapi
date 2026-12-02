"""Tests for the bounded job queue, timeouts, and durable job registry."""

import tempfile
import threading
import time
import unittest
from pathlib import Path

from datapi.jobqueue import JobScheduler
from datapi.serve import JobRegistry, run_generation


def _job(tenant=None, job_id="j1"):
    return {
        "job_id": job_id,
        "status": "queued",
        "spec": {"data": "/tmp/x.csv"},
        "tenant_id": tenant,
        "output_dir": None,
        "files": [],
        "error": None,
    }


class TestJobRegistryPersistence(unittest.TestCase):
    def test_jobs_survive_registry_restart(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "jobs.db"
            reg = JobRegistry(db_path=db)
            job = reg.create({"data": "/tmp/a.csv"}, tenant_id="acme")
            reg.update(job["job_id"], status="succeeded", output_dir="/tmp/out", files=["app/main.py"])

            reg2 = JobRegistry(db_path=db)
            loaded = reg2.get(job["job_id"])
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["status"], "succeeded")
            self.assertEqual(loaded["tenant_id"], "acme")
            self.assertEqual(loaded["files"], ["app/main.py"])
            self.assertEqual(loaded["spec"], {"data": "/tmp/a.csv"})

    def test_registry_without_db_is_memory_only(self):
        reg = JobRegistry()
        job = reg.create({"data": "/tmp/a.csv"})
        self.assertEqual(reg.get(job["job_id"])["status"], "queued")


class TestJobScheduler(unittest.TestCase):
    def _scheduler(self, runner, **kw):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        reg = JobRegistry()
        defaults = dict(max_global=2, max_per_tenant=1, max_queue=10, timeout_seconds=30)
        defaults.update(kw)
        return JobScheduler(runner, Path(td.name), reg, **defaults), reg

    def test_per_tenant_concurrency_limit(self):
        active = {"t1": 0, "t2": 0}
        peak = {"t1": 0, "t2": 0}
        lock = threading.Lock()

        def runner(job, jobs_dir, registry, timeout):
            t = job["tenant_id"]
            with lock:
                active[t] += 1
                peak[t] = max(peak[t], active[t])
            time.sleep(0.05)
            with lock:
                active[t] -= 1

        sched, _ = self._scheduler(runner)
        jobs = [_job("t1", f"a{i}") for i in range(3)] + [_job("t2", f"b{i}") for i in range(2)]
        for j in jobs:
            self.assertTrue(sched.submit(j))
        deadline = time.time() + 5
        while sched.pending > 0 and time.time() < deadline:
            time.sleep(0.02)
        self.assertLessEqual(peak["t1"], 1)
        self.assertLessEqual(peak["t2"], 1)

    def test_global_concurrency_cap(self):
        active = 0
        peak = 0
        lock = threading.Lock()

        def runner(job, jobs_dir, registry, timeout):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1

        sched, _ = self._scheduler(runner, max_per_tenant=None, max_global=2)
        for i in range(5):
            self.assertTrue(sched.submit(_job(f"t{i}", f"g{i}")))
        deadline = time.time() + 5
        while sched.pending > 0 and time.time() < deadline:
            time.sleep(0.02)
        self.assertLessEqual(peak, 2)

    def test_per_tenant_limit_override(self):
        active = {"vip": 0, "std": 0}
        peak = {"vip": 0, "std": 0}
        lock = threading.Lock()

        def runner(job, jobs_dir, registry, timeout):
            t = job["tenant_id"]
            with lock:
                active[t] += 1
                peak[t] = max(peak[t], active[t])
            time.sleep(0.05)
            with lock:
                active[t] -= 1

        limits = {"vip": 1}
        sched, _ = self._scheduler(
            runner, max_per_tenant=2,
            per_tenant_limit=lambda t: limits.get(t),
        )
        jobs = [_job("vip", f"v{i}") for i in range(3)] + [_job("std", f"s{i}") for i in range(3)]
        for j in jobs:
            self.assertTrue(sched.submit(j))
        deadline = time.time() + 5
        while sched.pending > 0 and time.time() < deadline:
            time.sleep(0.02)
        self.assertLessEqual(peak["vip"], 1)
        self.assertLessEqual(peak["std"], 2)

    def test_queue_full_rejected(self):
        release = threading.Event()

        def runner(job, jobs_dir, registry, timeout):
            release.wait(5)

        sched, _ = self._scheduler(runner, max_global=1, max_per_tenant=None, max_queue=2)
        self.assertTrue(sched.submit(_job("t", "q1")))
        time.sleep(0.05)  # let q1 occupy the single slot
        self.assertTrue(sched.submit(_job("t", "q2")))
        self.assertTrue(sched.submit(_job("t", "q3")))
        self.assertFalse(sched.submit(_job("t", "q4")))
        release.set()
        deadline = time.time() + 5
        while sched.pending > 0 and time.time() < deadline:
            time.sleep(0.02)


class TestJobTimeout(unittest.TestCase):
    def test_cooperative_timeout_marks_job(self):
        with tempfile.TemporaryDirectory() as td:
            csv = Path(td) / "d.csv"
            csv.write_text("id,name\n1,x\n")
            reg = JobRegistry()
            job = reg.create({"data": str(csv)})
            run_generation(job, Path(td), reg, timeout_seconds=0)
            self.assertEqual(reg.get(job["job_id"])["status"], "timeout")


if __name__ == "__main__":
    unittest.main()
