"""Tests for the bounded job queue, timeouts, and durable job registry."""

import tempfile
import threading
import time
import unittest
from pathlib import Path

from datapi.jobqueue import JobScheduler, ProcessJobRunner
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


class TestProcessJobRunner(unittest.TestCase):
    """Subprocess isolation: real kill on timeout, result via result.json."""

    def _wait(self, reg, job_id, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = reg.get(job_id)
            if job["status"] in ("succeeded", "failed", "timeout"):
                return job
            time.sleep(0.05)
        return reg.get(job_id)

    def test_process_job_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            csv = Path(td) / "widgets.csv"
            csv.write_text("id,name,price\n1,Widget,9.99\n2,Gadget,19.99\n")
            reg = JobRegistry()
            runner = ProcessJobRunner()
            job = reg.create({"data": str(csv), "name": "widget"}, tenant_id="acme")
            runner(job, Path(td), reg, 60)
            done = self._wait(reg, job["job_id"])
            self.assertEqual(done["status"], "succeeded")
            self.assertIn("app/main.py", done["files"])
            self.assertTrue((Path(done["output_dir"]) / "app/main.py").exists())
            # Output landed in the tenant-scoped dir, not _default.
            self.assertIn("acme", done["output_dir"])

    def test_process_job_hard_timeout_kills_worker(self):
        with tempfile.TemporaryDirectory() as td:
            csv = Path(td) / "widgets.csv"
            csv.write_text("id,name\n1,x\n")
            reg = JobRegistry()
            runner = ProcessJobRunner()
            job = reg.create({"data": str(csv)}, tenant_id=None)
            # 1ms deadline: parent communicate() times out (or the worker's
            # own backstop deadline fires) — either way status is 'timeout'.
            runner(job, Path(td), reg, 0.001)
            done = self._wait(reg, job["job_id"])
            self.assertEqual(done["status"], "timeout")

    def test_process_job_failure_reported(self):
        with tempfile.TemporaryDirectory() as td:
            reg = JobRegistry()
            runner = ProcessJobRunner()
            job = reg.create({"data": "/nonexistent/nope.csv"})
            runner(job, Path(td), reg, 60)
            done = self._wait(reg, job["job_id"])
            self.assertEqual(done["status"], "failed")
            self.assertTrue(done["error"])


class TestJobCancellation(unittest.TestCase):
    def test_queued_job_skipped_after_cancel(self):
        release = threading.Event()
        invoked = []

        blocker_id = [None]

        def runner(job, jobs_dir, registry, timeout):
            invoked.append(job["job_id"])
            if job["job_id"] == blocker_id[0]:
                release.wait(5)

        with tempfile.TemporaryDirectory() as td:
            reg = JobRegistry()
            sched = JobScheduler(runner, Path(td), reg, max_global=1, max_per_tenant=None, max_queue=10)
            blocker = reg.create({"data": "/tmp/x.csv"})
            blocker_id[0] = blocker["job_id"]
            target = reg.create({"data": "/tmp/x.csv"})
            self.assertTrue(sched.submit(blocker))
            time.sleep(0.05)  # blocker occupies the single slot
            self.assertTrue(sched.submit(target))
            reg.request_cancel(target["job_id"])
            release.set()
            deadline = time.time() + 5
            while sched.pending > 0 and time.time() < deadline:
                time.sleep(0.02)
            self.assertNotIn(target["job_id"], invoked)
            self.assertEqual(reg.get(target["job_id"])["status"], "cancelled")

    def test_process_runner_cancel_kills_worker(self):
        with tempfile.TemporaryDirectory() as td:
            # Large enough input that generation takes measurable time.
            csv = Path(td) / "big.csv"
            csv.write_text("id,name\n" + "".join(f"{i},row{i}\n" for i in range(300000)))
            reg = JobRegistry()
            runner = ProcessJobRunner()
            job = reg.create({"data": str(csv)})
            th = threading.Thread(target=runner, args=(job, Path(td), reg, 120), daemon=True)
            th.start()
            # Wait until the worker subprocess is registered, then cancel.
            deadline = time.time() + 10
            while time.time() < deadline and job["job_id"] not in runner._procs:
                time.sleep(0.02)
            self.assertIn(job["job_id"], runner._procs)
            reg.request_cancel(job["job_id"])
            self.assertTrue(runner.cancel(job["job_id"]))
            th.join(15)
            self.assertEqual(reg.get(job["job_id"])["status"], "cancelled")

    def test_process_runner_cancel_without_proc(self):
        runner = ProcessJobRunner()
        self.assertFalse(runner.cancel("nonexistent"))


class TestJobSchedulerShutdown(unittest.TestCase):
    def test_shutdown_fails_live_jobs_and_stops_accepting(self):
        release = threading.Event()

        def runner(job, jobs_dir, registry, timeout):
            release.wait(10)

        with tempfile.TemporaryDirectory() as td:
            reg = JobRegistry()
            sched = JobScheduler(
                runner, Path(td), reg,
                max_global=1, max_per_tenant=None, max_queue=10,
            )
            job = reg.create({"data": "/tmp/x.csv"})
            self.assertTrue(sched.submit(job))
            deadline = time.time() + 5
            while sched.running == 0 and time.time() < deadline:
                time.sleep(0.02)
            sched.shutdown(grace_seconds=0.2)
            release.set()
            self.assertFalse(sched.submit(_job(job_id="late")))
            done = reg.get(job["job_id"])
            self.assertEqual(done["status"], "failed")
            self.assertEqual(done["error"], "server shutdown")

    def test_shutdown_lets_fast_jobs_finish_within_grace(self):
        def runner(job, jobs_dir, registry, timeout):
            registry.update(job["job_id"], status="succeeded")

        with tempfile.TemporaryDirectory() as td:
            reg = JobRegistry()
            sched = JobScheduler(
                runner, Path(td), reg,
                max_global=1, max_per_tenant=None, max_queue=10,
            )
            job = reg.create({"data": "/tmp/x.csv"})
            self.assertTrue(sched.submit(job))
            sched.shutdown(grace_seconds=5)
            self.assertEqual(reg.get(job["job_id"])["status"], "succeeded")

    def test_process_runner_shutdown_kills_workers(self):
        with tempfile.TemporaryDirectory() as td:
            csv = Path(td) / "big.csv"
            csv.write_text("id,name\n" + "".join(f"{i},row{i}\n" for i in range(300000)))
            reg = JobRegistry()
            runner = ProcessJobRunner()
            sched = JobScheduler(
                runner, Path(td), reg,
                max_global=1, max_per_tenant=None, max_queue=10, timeout_seconds=120,
            )
            job = reg.create({"data": str(csv)})
            self.assertTrue(sched.submit(job))
            deadline = time.time() + 10
            while job["job_id"] not in runner._procs and time.time() < deadline:
                time.sleep(0.02)
            sched.shutdown(grace_seconds=0.2)
            done = reg.get(job["job_id"])
            self.assertIn(done["status"], ("failed", "cancelled"))
            # The runner thread reaps the killed proc and pops _procs
            # asynchronously after shutdown returns.
            deadline = time.time() + 5
            while runner._procs and time.time() < deadline:
                time.sleep(0.05)
            self.assertFalse(runner._procs)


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
