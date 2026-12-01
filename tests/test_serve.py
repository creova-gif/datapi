"""Tests for the datapi serve local hosted-platform scaffold."""

import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from datapi.serve import JobRegistry, TenantAuth, make_handler
from http.server import ThreadingHTTPServer


class TestServeScaffold(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.jobs_dir = Path(cls._tmpdir.name) / "jobs"
        cls.jobs_dir.mkdir()
        cls.registry = JobRegistry()
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(cls.jobs_dir, cls.registry)
        )
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def _request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if payload else {}
        conn.request(method, path, body=payload, headers=headers)
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def _write_csv(self, name="widgets.csv"):
        p = Path(self._tmpdir.name) / name
        p.write_text("id,name,price\n1,Widget,9.99\n2,Gadget,19.99\n")
        return str(p)

    def test_healthz(self):
        status, body = self._request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "healthy")

    def test_generate_job_succeeds(self):
        csv_path = self._write_csv()
        status, body = self._request(
            "POST", "/v1/generate", {"data": csv_path, "name": "widget"}
        )
        self.assertEqual(status, 202)
        job_id = body["job_id"]

        for _ in range(100):
            status, job = self._request("GET", f"/v1/jobs/{job_id}")
            if job["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.05)

        self.assertEqual(job["status"], "succeeded")
        self.assertIn("app/main.py", job["files"])
        self.assertIn("openapi.json", job["files"])
        self.assertTrue((Path(job["output_dir"]) / "app/main.py").exists())

    def test_generate_missing_data_path(self):
        status, body = self._request(
            "POST", "/v1/generate", {"data": "/nonexistent/nothing.csv"}
        )
        self.assertEqual(status, 422)
        self.assertIn("does not exist", body["detail"])

    def test_generate_missing_data_field(self):
        status, _ = self._request("POST", "/v1/generate", {"name": "x"})
        self.assertEqual(status, 422)

    def test_generate_invalid_json(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/v1/generate", body=b"{not json", headers={"Content-Type": "application/json"})
        res = conn.getresponse()
        self.assertEqual(res.status, 400)
        conn.close()

    def test_generate_requires_json_content_type(self):
        # Without the application/json requirement a browser could submit
        # cross-origin form posts to this unauthenticated endpoint.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        body = json.dumps({"data": self._write_csv("ct.csv")}).encode()
        conn.request("POST", "/v1/generate", body=body,
                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        res = conn.getresponse()
        self.assertEqual(res.status, 415)
        conn.close()

    def test_generate_rejects_foreign_origin(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        body = json.dumps({"data": self._write_csv("origin.csv")}).encode()
        conn.request("POST", "/v1/generate", body=body,
                     headers={"Content-Type": "application/json",
                              "Origin": "https://evil.example.com"})
        res = conn.getresponse()
        self.assertEqual(res.status, 403)
        conn.close()

    def test_generate_mock_cap(self):
        status, body = self._request(
            "POST", "/v1/generate",
            {"data": self._write_csv("mock.csv"), "mock": 1000000},
        )
        self.assertEqual(status, 422)
        self.assertIn("mock", body["detail"])

    def test_job_404(self):
        status, _ = self._request("GET", "/v1/jobs/doesnotexist")
        self.assertEqual(status, 404)

    def test_jobs_list(self):
        status, body = self._request("GET", "/v1/jobs")
        self.assertEqual(status, 200)
        self.assertIsInstance(body["jobs"], list)

    def test_unknown_route_404(self):
        status, _ = self._request("GET", "/nope")
        self.assertEqual(status, 404)


class TestServeTenancy(unittest.TestCase):
    """Multi-tenant control plane: API-key auth + per-tenant isolation."""

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.jobs_dir = Path(cls._tmpdir.name) / "jobs"
        cls.jobs_dir.mkdir()
        cls.registry = JobRegistry()
        tenants = {
            "tenants": {
                "acme": {"name": "Acme", "keys": ["dapi_acme_secret", "sha256:" + "ab" * 32]},
                "globex": {"name": "Globex", "keys": ["dapi_globex_secret"]},
            }
        }
        cls.auth = TenantAuth(tenants["tenants"])
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(cls.jobs_dir, cls.registry, cls.auth)
        )
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def _request(self, method, path, body=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if payload else {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, body=payload, headers=headers)
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def _write_csv(self, name="tenant_widgets.csv"):
        p = Path(self._tmpdir.name) / name
        p.write_text("id,name\n1,Widget\n")
        return str(p)

    def _wait_job(self, job_id):
        for _ in range(100):
            _, job = self._request("GET", f"/v1/jobs/{job_id}", token="dapi_acme_secret")
            if job["status"] in ("succeeded", "failed"):
                return job
            time.sleep(0.05)
        return job

    def test_healthz_public(self):
        status, body = self._request("GET", "/healthz")
        self.assertEqual(status, 200)

    def test_generate_requires_key(self):
        status, _ = self._request("POST", "/v1/generate", {"data": self._write_csv()})
        self.assertEqual(status, 401)

    def test_generate_rejects_bad_key(self):
        status, _ = self._request(
            "POST", "/v1/generate", {"data": self._write_csv("bad.csv")}, token="wrong"
        )
        self.assertEqual(status, 401)

    def test_jobs_list_requires_key(self):
        status, _ = self._request("GET", "/v1/jobs")
        self.assertEqual(status, 401)

    def test_tenant_job_lifecycle_and_isolation(self):
        csv_path = self._write_csv()
        status, body = self._request(
            "POST", "/v1/generate", {"data": csv_path, "name": "widget"},
            token="dapi_acme_secret",
        )
        self.assertEqual(status, 202)
        job_id = body["job_id"]
        job = self._wait_job(job_id)
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["tenant_id"], "acme")
        self.assertIn("acme", job["output_dir"])

        # Same tenant sees the job; other tenant gets 404 and empty list.
        status, seen = self._request("GET", f"/v1/jobs/{job_id}", token="dapi_acme_secret")
        self.assertEqual(status, 200)
        status, _ = self._request("GET", f"/v1/jobs/{job_id}", token="dapi_globex_secret")
        self.assertEqual(status, 404)
        status, globex_jobs = self._request("GET", "/v1/jobs", token="dapi_globex_secret")
        self.assertEqual(globex_jobs["jobs"], [])

    def test_prehashed_key_accepted(self):
        import hashlib

        raw_key = "tenant-prehash-key"
        digest = "sha256:" + hashlib.sha256(raw_key.encode()).hexdigest()
        auth = TenantAuth({"t": {"keys": [digest]}})
        self.assertEqual(auth.authenticate(f"Bearer {raw_key}"), "t")
        self.assertIsNone(auth.authenticate("Bearer nope"))
        self.assertIsNone(auth.authenticate(None))
        self.assertIsNone(auth.authenticate("Basic abc"))


if __name__ == "__main__":
    unittest.main()
