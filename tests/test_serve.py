"""Tests for the datapi serve local hosted-platform scaffold."""

import http.client
import io
import json
import tempfile
import threading
import time
import unittest
import zipfile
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

    def _request_raw(self, method, path, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, headers=headers)
        res = conn.getresponse()
        body = res.read()
        conn.close()
        return res.status, res.getheader("Content-Type"), body

    def test_download_artifacts_zip(self):
        csv_path = self._write_csv("dl.csv")
        _, body = self._request(
            "POST", "/v1/generate", {"data": csv_path, "name": "dlapi"}
        )
        job = self._wait_for(body["job_id"])
        self.assertEqual(job["status"], "succeeded")

        status, ctype, blob = self._request_raw("GET", f"/v1/jobs/{body['job_id']}/download")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "application/zip")
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            names = zf.namelist()
            self.assertIn("app/main.py", names)
            self.assertIn("openapi.json", names)
            self.assertIn("app/__init__.py", names)

    def test_download_unknown_job_404(self):
        status, _, _ = self._request_raw("GET", "/v1/jobs/nope/download")
        self.assertEqual(status, 404)

    def test_download_without_artifacts_409(self):
        job = self.registry.create({"data": "/tmp/x.csv"})
        status, _, _ = self._request_raw("GET", f"/v1/jobs/{job['job_id']}/download")
        self.assertEqual(status, 409)

    def test_cancel_queued_job(self):
        job = self.registry.create({"data": "/tmp/x.csv"})
        status, body = self._request("POST", f"/v1/jobs/{job['job_id']}/cancel")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "cancelled")
        self.assertFalse(body["worker_killed"])
        # Second cancel is rejected — job is already terminal.
        status, _ = self._request("POST", f"/v1/jobs/{job['job_id']}/cancel")
        self.assertEqual(status, 409)

    def test_cancel_unknown_job_404(self):
        status, _ = self._request("POST", "/v1/jobs/nope/cancel")
        self.assertEqual(status, 404)

    def test_cancel_succeeded_job_409(self):
        csv_path = self._write_csv("cancel.csv")
        _, body = self._request(
            "POST", "/v1/generate", {"data": csv_path, "name": "cancelapi"}
        )
        job = self._wait_for(body["job_id"])
        self.assertEqual(job["status"], "succeeded")
        status, _ = self._request("POST", f"/v1/jobs/{body['job_id']}/cancel")
        self.assertEqual(status, 409)

    def test_cancel_rejects_foreign_origin(self):
        job = self.registry.create({"data": "/tmp/x.csv"})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST", f"/v1/jobs/{job['job_id']}/cancel",
            headers={"Origin": "https://evil.example.com"},
        )
        res = conn.getresponse()
        self.assertEqual(res.status, 403)
        conn.close()

    @staticmethod
    def _multipart(fields, files, boundary="----pytestboundary"):
        out = b""
        for name, value in fields:
            out += (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
                + str(value).encode()
                + b"\r\n"
            )
        for name, filename, data in files:
            out += (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
                + data
                + b"\r\n"
            )
        out += f"--{boundary}--\r\n".encode()
        return out, f"multipart/form-data; boundary={boundary}"

    def _post_multipart(self, fields, files):
        body, ctype = self._multipart(fields, files)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/v1/generate", body=body, headers={"Content-Type": ctype})
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def _wait_for(self, job_id):
        for _ in range(100):
            _, job = self._request("GET", f"/v1/jobs/{job_id}")
            if job["status"] in ("succeeded", "failed"):
                return job
            time.sleep(0.05)
        return job

    def test_generate_multipart_single_file(self):
        csv = Path(self._tmpdir.name) / "up_widgets.csv"
        csv.write_text("id,name,price\n1,Widget,9.99\n")
        status, body = self._post_multipart(
            [("name", "upwidget")],
            [("data", "widgets.csv", csv.read_bytes())],
        )
        self.assertEqual(status, 202)
        job = self._wait_for(body["job_id"])
        self.assertEqual(job["status"], "succeeded")
        # Upload landed under the tenant-scoped _uploads dir.
        uploads = list((self.jobs_dir / "_default" / "_uploads").rglob("widgets.csv"))
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0].read_text(), csv.read_text())

    def test_generate_multipart_multi_file_uses_directory(self):
        a = Path(self._tmpdir.name) / "m_a.csv"
        b = Path(self._tmpdir.name) / "m_b.csv"
        a.write_text("id,name\n1,Alpha\n")
        b.write_text("id,title\n1,Beta\n")
        status, body = self._post_multipart(
            [],
            [
                ("data", "a.csv", a.read_bytes()),
                ("data", "b.csv", b.read_bytes()),
            ],
        )
        self.assertEqual(status, 202)
        job = self._wait_for(body["job_id"])
        self.assertEqual(job["status"], "succeeded")

    def test_multipart_filename_traversal_sanitized(self):
        status, body = self._post_multipart(
            [],
            [("data", "../../etc/evil.csv", b"id\n1\n")],
        )
        self.assertEqual(status, 202)
        job = self._wait_for(body["job_id"])
        self.assertEqual(job["status"], "succeeded")
        uploads = list((self.jobs_dir / "_default" / "_uploads").rglob("evil.csv"))
        self.assertEqual(len(uploads), 1)
        # Nothing escaped the upload dir.
        self.assertTrue(str(uploads[0].resolve()).startswith(str(self.jobs_dir.resolve())))

    def test_multipart_requires_data(self):
        status, body = self._post_multipart([("name", "x")], [])
        self.assertEqual(status, 422)
        self.assertIn("data", body["detail"])

    def test_multipart_rejects_non_data_file_field(self):
        status, body = self._post_multipart(
            [], [("extra", "x.txt", b"hi")]
        )
        self.assertEqual(status, 422)
        self.assertIn("unsupported file field", body["detail"])

    def test_multipart_bad_boundary_rejected(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST", "/v1/generate",
            body=b"--nope\r\n\r\n--nope--\r\n",
            headers={"Content-Type": "multipart/form-data; boundary=real"},
        )
        res = conn.getresponse()
        self.assertEqual(res.status, 422)  # no 'data' field found
        conn.close()


class TestServeUploadLimit(unittest.TestCase):
    """--max-upload-mb equivalent: oversized multipart bodies get 413."""

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.jobs_dir = Path(cls._tmpdir.name) / "jobs"
        cls.jobs_dir.mkdir()
        cls.registry = JobRegistry()
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(cls.jobs_dir, cls.registry, max_upload_bytes=256),
        )
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def test_oversize_multipart_rejected(self):
        boundary = "b"
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"data\"; "
            f"filename=\"big.csv\"\r\n\r\n".encode()
            + b"x" * 1000
            + f"\r\n--{boundary}--\r\n".encode()
        )
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST", "/v1/generate", body=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        res = conn.getresponse()
        self.assertEqual(res.status, 413)
        conn.close()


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

    def test_multipart_upload_lands_in_tenant_dir(self):
        boundary = "bnd"
        csv_data = b"id,name\n1,TenantWidget\n"
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"data\"; "
            f"filename=\"tw.csv\"\r\n\r\n".encode()
            + csv_data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(
            "POST", "/v1/generate", body=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Authorization": "Bearer dapi_acme_secret",
            },
        )
        res = conn.getresponse()
        json.loads(res.read())
        conn.close()
        self.assertEqual(res.status, 202)
        uploads = list((self.jobs_dir / "acme" / "_uploads").rglob("tw.csv"))
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0].read_bytes(), csv_data)

    def test_download_tenant_scoped(self):
        csv_path = self._write_csv("dl_tenant.csv")
        status, body = self._request(
            "POST", "/v1/generate", {"data": csv_path, "name": "twdl"},
            token="dapi_acme_secret",
        )
        self.assertEqual(status, 202)
        job = self._wait_job(body["job_id"])
        self.assertEqual(job["status"], "succeeded")

        def _dl(token):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request(
                "GET", f"/v1/jobs/{body['job_id']}/download",
                headers={"Authorization": f"Bearer {token}"},
            )
            res = conn.getresponse()
            blob = res.read()
            conn.close()
            return res.status, blob

        status, blob = _dl("dapi_acme_secret")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            self.assertIn("app/main.py", zf.namelist())
        status, _ = _dl("dapi_globex_secret")
        self.assertEqual(status, 404)
        status, _ = _dl("wrong")
        self.assertEqual(status, 401)

    def test_cancel_tenant_scoped(self):
        job = self.registry.create({"data": "/tmp/x.csv"}, tenant_id="acme")

        def _cancel(token):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            conn.request("POST", f"/v1/jobs/{job['job_id']}/cancel", headers=headers)
            res = conn.getresponse()
            json.loads(res.read())
            conn.close()
            return res.status

        self.assertEqual(_cancel("dapi_globex_secret"), 404)
        self.assertEqual(_cancel(None), 401)
        self.assertEqual(_cancel("dapi_acme_secret"), 200)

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
