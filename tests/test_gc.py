"""Tests for datapi.serve.gc_artifacts retention sweeping."""

import os
import tempfile
import time
import unittest
from pathlib import Path

from datapi.serve import JobRegistry, gc_artifacts


class TestGcArtifacts(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.jobs_dir = Path(self._tmpdir.name)
        self.registry = JobRegistry()
        self.now = time.time()
        self.old = self.now - 40 * 86400

    def tearDown(self):
        self._tmpdir.cleanup()

    def _age(self, path: Path, ts: float) -> None:
        os.utime(path, (ts, ts))

    def _job_dir(self, tenant: str, name: str, ts: float) -> Path:
        d = self.jobs_dir / tenant / name
        d.mkdir(parents=True)
        (d / "artifact.txt").write_text("x" * 100)
        self._age(d, ts)
        return d

    def _registry_job(self, status: str, output_dir=None) -> str:
        job = self.registry.create({"data": "/tmp/x.csv"}, tenant_id="acme")
        self.registry.update(job["job_id"], status=status, output_dir=output_dir)
        return job["job_id"]

    def test_removes_only_expired_terminal_artifacts(self):
        old_dir = self._job_dir("acme", "jobold0001", self.old)
        new_dir = self._job_dir("acme", "jobnew0001", self.now)
        self._registry_job("succeeded", str(old_dir))
        self._registry_job("succeeded", str(new_dir))

        stats = gc_artifacts(self.jobs_dir, self.registry, 30 * 86400, now=self.now)
        self.assertFalse(old_dir.exists())
        self.assertTrue(new_dir.exists())
        self.assertEqual(stats["dirs_removed"], 1)
        self.assertGreater(stats["bytes_freed"], 0)

    def test_live_jobs_never_collected(self):
        live_id = self._registry_job("running")
        live_dir = self._job_dir("acme", live_id, self.old)
        stats = gc_artifacts(self.jobs_dir, self.registry, 30 * 86400, now=self.now)
        self.assertTrue(live_dir.exists())
        self.assertEqual(stats["dirs_removed"], 0)

    def test_uploads_and_results_age_out(self):
        uploads = self.jobs_dir / "acme" / "_uploads" / "up1"
        uploads.mkdir(parents=True)
        (uploads / "f.csv").write_text("a,b\n")
        self._age(uploads, self.old)
        results = self.jobs_dir / "_results"
        results.mkdir()
        old_result = results / "old.json"
        old_result.write_text("{}")
        self._age(old_result, self.old)
        new_result = results / "new.json"
        new_result.write_text("{}")

        stats = gc_artifacts(self.jobs_dir, self.registry, 30 * 86400, now=self.now)
        self.assertFalse(uploads.exists())
        self.assertFalse(old_result.exists())
        self.assertTrue(new_result.exists())
        self.assertEqual(stats["files_removed"], 1)

    def test_orphan_dirs_collected_by_mtime(self):
        orphan = self._job_dir("_default", "orphanjob1", self.old)
        gc_artifacts(self.jobs_dir, self.registry, 30 * 86400, now=self.now)
        self.assertFalse(orphan.exists())

    def test_missing_jobs_dir_is_noop(self):
        stats = gc_artifacts(self.jobs_dir / "nope", self.registry, 1, now=self.now)
        self.assertEqual(stats["dirs_removed"], 0)


if __name__ == "__main__":
    unittest.main()
