"""Tests for the datapi serve local hosted-platform scaffold."""

import hashlib
import hmac
import http.client
import io
import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

from datapi.infer import infer_from_file
from datapi.serve import JobRegistry, TenantAuth, _wrap_tls, make_handler
from datapi.subscriptions import SubscriptionStore, schema_to_dict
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


class TestServeAdmin(unittest.TestCase):
    """Admin API: tenant + API-key management behind a separate admin key."""

    ADMIN = "adm_super_secret"

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.jobs_dir = Path(cls._tmpdir.name) / "jobs"
        cls.jobs_dir.mkdir()
        cls.tenants_path = Path(cls._tmpdir.name) / "tenants.json"
        cls.tenants_path.write_text(
            json.dumps({"tenants": {"acme": {"keys": ["dapi_acme_secret"]}}})
        )
        cls.registry = JobRegistry()
        cls.auth = TenantAuth.load(cls.tenants_path)
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(
                cls.jobs_dir, cls.registry, cls.auth,
                admin_key=cls.ADMIN, artifact_ttl_seconds=3600,
            ),
        )
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def _request(self, method, path, body=None, token=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = json.dumps(body).encode() if body is not None else None
        hdrs = {"Content-Type": "application/json"} if payload else {}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=payload, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        try:
            return res.status, json.loads(raw)
        except json.JSONDecodeError:
            return res.status, {}

    def test_admin_requires_admin_key(self):
        status, _ = self._request("GET", "/v1/admin/tenants")
        self.assertEqual(status, 401)
        status, _ = self._request("GET", "/v1/admin/tenants", token="dapi_acme_secret")
        self.assertEqual(status, 401)
        status, _ = self._request("GET", "/v1/admin/tenants", token="wrong")
        self.assertEqual(status, 401)

    def test_admin_endpoints_hidden_without_admin_key(self):
        registry = JobRegistry()
        auth = TenantAuth.load(self.tenants_path)
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.jobs_dir, registry, auth)
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/v1/admin/tenants", headers={"Authorization": f"Bearer {self.ADMIN}"})
            res = conn.getresponse()
            res.read()
            conn.close()
            self.assertEqual(res.status, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_list_tenants(self):
        status, body = self._request("GET", "/v1/admin/tenants", token=self.ADMIN)
        self.assertEqual(status, 200)
        ids = [t["id"] for t in body["tenants"]]
        self.assertIn("acme", ids)
        acme = next(t for t in body["tenants"] if t["id"] == "acme")
        self.assertEqual(acme["keys"], 1)
        self.assertNotIn("dapi_acme_secret", json.dumps(body))

    def test_upsert_tenant_persists(self):
        status, body = self._request(
            "PUT",
            "/v1/admin/tenants/newco",
            {"name": "NewCo", "limits": {"jobs_per_day": 5}},
            token=self.ADMIN,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["tenant"]["limits"], {"jobs_per_day": 5})
        reloaded = TenantAuth.load(self.tenants_path)
        self.assertEqual(reloaded.limits("newco"), {"jobs_per_day": 5})

    def test_upsert_tenant_rejects_bad_limits(self):
        status, _ = self._request(
            "PUT",
            "/v1/admin/tenants/badco",
            {"limits": {"jobs_per_day": 0}},
            token=self.ADMIN,
        )
        self.assertEqual(status, 422)
        status, _ = self._request(
            "PUT",
            "/v1/admin/tenants/bad.id",
            {},
            token=self.ADMIN,
        )
        self.assertEqual(status, 422)

    def test_issue_and_revoke_key(self):
        status, body = self._request(
            "POST", "/v1/admin/tenants/acme/keys", {"label": "ci"}, token=self.ADMIN
        )
        self.assertEqual(status, 201)
        issued = body
        self.assertTrue(issued["key"].startswith("dapi_"))
        self.assertEqual(issued["tenant_id"], "acme")
        # Plaintext never lands in the config file.
        raw = self.tenants_path.read_text()
        self.assertNotIn(issued["key"], raw)
        self.assertIn("sha256:", raw)
        # Issued key authenticates.
        self.assertEqual(self.auth.authenticate(f"Bearer {issued['key']}"), "acme")
        # Revoke by key_id prefix.
        status, body = self._request(
            "DELETE",
            f"/v1/admin/tenants/acme/keys/{issued['key_id']}",
            token=self.ADMIN,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["revoked"], 1)
        self.assertIsNone(self.auth.authenticate(f"Bearer {issued['key']}"))
        # Second revoke finds nothing.
        status, _ = self._request(
            "DELETE",
            f"/v1/admin/tenants/acme/keys/{issued['key_id']}",
            token=self.ADMIN,
        )
        self.assertEqual(status, 404)

    def test_issue_key_unknown_tenant(self):
        status, _ = self._request(
            "POST", "/v1/admin/tenants/ghost/keys", {}, token=self.ADMIN
        )
        self.assertEqual(status, 404)

    def test_admin_rejects_foreign_origin(self):
        status, _ = self._request(
            "DELETE",
            "/v1/admin/tenants/acme/keys/" + "a" * 12,
            token=self.ADMIN,
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)

    def test_admin_non_admin_paths_404(self):
        status, _ = self._request("PUT", "/v1/whatever", {}, token=self.ADMIN)
        self.assertEqual(status, 404)
        status, _ = self._request("DELETE", "/v1/jobs/x", token=self.ADMIN)
        self.assertEqual(status, 404)

    def test_admin_gc_endpoint(self):
        status, body = self._request("POST", "/v1/admin/gc", token=self.ADMIN)
        self.assertEqual(status, 200)
        self.assertIn("dirs_removed", body)
        status, _ = self._request("POST", "/v1/admin/gc")
        self.assertEqual(status, 401)

    def test_admin_audit_log(self):
        # An admin mutation and a rejected request both land in audit.log.
        self._request("PUT", "/v1/admin/tenants/auditco", {"name": "A"}, token=self.ADMIN)
        self._request("GET", "/v1/admin/tenants")  # 401, still audited
        audit_path = self.jobs_dir / "audit.log"
        entries = [
            json.loads(line)
            for line in audit_path.read_text().splitlines()
        ]
        self.assertTrue(entries)
        last_two = entries[-2:]
        self.assertEqual(last_two[0]["method"], "PUT")
        self.assertIn("/v1/admin/tenants/auditco", last_two[0]["path"])
        self.assertEqual(last_two[0]["status"], 200)
        self.assertEqual(last_two[1]["status"], 401)
        for entry in entries:
            self.assertIn("ts", entry)
            self.assertIn("ip", entry)

    def test_admin_audit_endpoint_tail(self):
        status, body = self._request("GET", "/v1/admin/audit?tail=3", token=self.ADMIN)
        self.assertEqual(status, 200)
        self.assertLessEqual(len(body["audit"]), 3)
        # The audit read itself is audited — but not returned in its own tail.
        status, body = self._request("GET", "/v1/admin/audit", token=self.ADMIN)
        self.assertEqual(status, 200)
        self.assertTrue(body["audit"])
        self.assertEqual(body["audit"][-1]["path"], "/v1/admin/audit?tail=3")

    def test_non_admin_paths_not_audited(self):
        before = (self.jobs_dir / "audit.log").read_text().count("\n")
        self._request("GET", "/v1/jobs", token="dapi_acme_secret")
        after = (self.jobs_dir / "audit.log").read_text().count("\n")
        self.assertEqual(before, after)

    def test_multiple_admin_keys_rotate(self):
        # Simulates a rotation window: old + new keys both accepted.
        registry = JobRegistry()
        auth = TenantAuth.load(self.tenants_path)
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(
                self.jobs_dir, registry, auth,
                admin_key=["adm_old", "adm_new"],
            ),
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            for token, expected in (("adm_old", 200), ("adm_new", 200), ("adm_gone", 401)):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/v1/admin/tenants", headers={"Authorization": f"Bearer {token}"})
                res = conn.getresponse()
                res.read()
                conn.close()
                self.assertEqual(res.status, expected)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_comma_separated_admin_keys(self):
        registry = JobRegistry()
        auth = TenantAuth.load(self.tenants_path)
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(
                self.jobs_dir, registry, auth,
                admin_key="adm_one, adm_two ,, ",
            ),
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            for token in ("adm_one", "adm_two"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/v1/admin/tenants", headers={"Authorization": f"Bearer {token}"})
                res = conn.getresponse()
                res.read()
                conn.close()
                self.assertEqual(res.status, 200)
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestServeWebhooks(unittest.TestCase):
    """GitHub drift webhooks: HMAC-verified push -> drift-detection job."""

    SECRET = "whsec_test"

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        root = Path(cls._tmpdir.name)
        cls.jobs_dir = root / "jobs"
        cls.jobs_dir.mkdir()

        # Baseline schema from the "old" dataset; drift source is "new".
        old_csv = root / "widgets_old.csv"
        old_csv.write_text("id,name,note\n1,Widget,hello\n")
        baseline = root / "widgets_baseline.json"
        baseline.write_text(json.dumps(schema_to_dict(infer_from_file(old_csv))))
        cls.baseline_path = baseline
        cls.new_csv = root / "widgets_new.csv"
        cls.new_csv.write_text("id,name\n1,Widget\n")  # 'note' removed -> BREAKING

        consumer = root / "consumer"
        consumer.mkdir()
        (consumer / "client.py").write_text('value = row["note"]\n')
        cls.consumer_dir = consumer

        tenants_path = root / "tenants.json"
        tenants_path.write_text(
            json.dumps({"tenants": {"acme": {"keys": ["dapi_acme_secret"]}}})
        )
        cls.auth = TenantAuth.load(tenants_path)

        subs_path = root / "subs.json"
        subs_path.write_text(
            json.dumps(
                {
                    "subscriptions": [
                        {
                            "id": "acme-widgets",
                            "tenant_id": "acme",
                            "repo": "acme/widgets-api",
                            "name": "widget",
                            "baseline": str(baseline),
                            "data": str(cls.new_csv),
                            "consumer_dir": str(consumer),
                        }
                    ]
                }
            )
        )
        cls.subs = SubscriptionStore.load(subs_path)
        cls.registry = JobRegistry()
        cls.httpd = ThreadingHTTPServer(
            (
                "127.0.0.1",
                0,
            ),
            make_handler(
                cls.jobs_dir,
                cls.registry,
                cls.auth,
                subscriptions=cls.subs,
                webhook_secret=cls.SECRET,
                admin_key="adm_hooks",
            ),
        )
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def _hook(self, payload, event="push", secret=None, sign=True):
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json", "X-GitHub-Event": event}
        if sign:
            sig = hmac.new(
                (self.SECRET if secret is None else secret).encode(), body, hashlib.sha256
            ).hexdigest()
            headers["X-Hub-Signature-256"] = f"sha256={sig}"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/v1/hooks/github", body=body, headers=headers)
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def _push(self, repo="acme/widgets-api", sha="abc123", **extra):
        payload = {"repository": {"full_name": repo}, "after": sha, "ref": "refs/heads/main"}
        payload.update(extra)
        return self._hook(payload)

    def _wait_job(self, job_id):
        for _ in range(200):
            job = self.registry.get(job_id)
            if job and job["status"] in ("succeeded", "failed", "timeout", "cancelled"):
                return job
            time.sleep(0.05)
        return job

    def test_bad_signature_rejected(self):
        # No signature header at all -> 401
        status, _ = self._hook(
            {"repository": {"full_name": "acme/widgets-api"}, "after": "sig1"},
            sign=False,
        )
        self.assertEqual(status, 401)
        status, _ = self._hook(
            {"repository": {"full_name": "acme/widgets-api"}, "after": "sig2"},
            secret="wrong-secret",
        )
        self.assertEqual(status, 401)

    def test_non_push_event_ignored(self):
        status, body = self._hook({"zen": "hi"}, event="ping")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ignored")

    def test_unknown_repo_ignored(self):
        status, body = self._push(repo="acme/other-repo", sha="unk1")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ignored")

    def test_push_enqueues_drift_job(self):
        status, body = self._push(sha="deadbeef01")
        self.assertEqual(status, 202)
        self.assertEqual(len(body["jobs"]), 1)
        job = self._wait_job(body["jobs"][0])
        self.assertEqual(job["status"], "succeeded", job.get("error"))
        self.assertEqual(job["tenant_id"], "acme")
        out = Path(job["output_dir"])
        report = json.loads((out / "drift_report.json").read_text())
        self.assertTrue(report["has_breaking_changes"])
        self.assertTrue((out / "pr_body.md").exists())
        manifest = json.loads((out / "patches" / "manifest.json").read_text())
        self.assertEqual(len(manifest), 1)
        patch = (out / "patches" / "client.py.patch").read_text()
        self.assertIn('.get("note", None)', patch)
        # Executable contract artifacts emitted for the observed schema.
        contract = json.loads((out / "contract.schema.json").read_text())
        self.assertEqual(contract["type"], "object")
        self.assertIn("name", contract["properties"])
        self.assertNotIn("note", contract["properties"])  # drifted field gone
        self.assertTrue((out / "test_contract.py").exists())
        # Remediation handoff spec for the SelfHeal boundary.
        handoff = json.loads((out / "remediation_handoff.json").read_text())
        self.assertEqual(handoff["kind"], "schema-drift-remediation")
        self.assertEqual(handoff["contract"]["name"], "acme-widgets")
        self.assertEqual(handoff["contract"]["repo"], "acme/widgets-api")
        self.assertTrue(handoff["summary"]["has_breaking_changes"])
        self.assertEqual(handoff["consumers"]["patch_count"], 1)
        self.assertIn("client.py", handoff["consumers"]["affected_files"])

    def test_duplicate_sha_not_reprocessed(self):
        status, body = self._push(sha="dupsha0001")
        self.assertEqual(status, 202)
        self.assertEqual(len(body["jobs"]), 1)
        status, body = self._push(sha="dupsha0001")
        self.assertEqual(status, 202)
        self.assertEqual(body["jobs"], [])

    def _admin(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": "Bearer adm_hooks"}
        if payload:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def test_admin_subscription_crud(self):
        status, body = self._admin("GET", "/v1/admin/subscriptions")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["subscriptions"]), 1)

        status, body = self._admin(
            "PUT",
            "/v1/admin/subscriptions/acme-billing",
            {
                "repo": "acme/billing-api",
                "baseline": "/tmp/b.json",
                "data": "/tmp/b.csv",
                "tenant_id": "acme",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["subscription"]["id"], "acme-billing")
        # Persisted to the subscriptions file.
        reloaded = SubscriptionStore.load(
            Path(self._tmpdir.name) / "subs.json"
        )
        self.assertIsNotNone(reloaded.get("acme-billing"))

        # Unknown tenant rejected.
        status, _ = self._admin(
            "PUT",
            "/v1/admin/subscriptions/bad-tenant",
            {"repo": "a/b", "baseline": "/x", "data": "/y", "tenant_id": "ghost"},
        )
        self.assertEqual(status, 422)
        # Invalid repo rejected.
        status, _ = self._admin(
            "PUT",
            "/v1/admin/subscriptions/bad-repo",
            {"repo": "noslash", "baseline": "/x", "data": "/y"},
        )
        self.assertEqual(status, 422)

        status, body = self._admin("DELETE", "/v1/admin/subscriptions/acme-billing")
        self.assertEqual(status, 200)
        status, _ = self._admin("DELETE", "/v1/admin/subscriptions/acme-billing")
        self.assertEqual(status, 404)

    def test_admin_subscription_upsert_scans_graph(self):
        # Creating a subscription with consumer_dir + baseline triggers a
        # proactive dependency scan — the graph knows the blast radius
        # before the first drift event.
        status, body = self._admin(
            "PUT",
            "/v1/admin/subscriptions/scan-test",
            {
                "repo": "acme/scan-api",
                "baseline": str(self.baseline_path),
                "data": str(self.new_csv),
                "consumer_dir": str(self.consumer_dir),
                "consumer_repo": "acme/scan-api",
            },
        )
        self.assertEqual(status, 200)
        status, body = self._admin(
            "GET", "/v1/admin/intel/graph/impact?contract=scan-test&field=note"
        )
        self.assertEqual(status, 200)
        dependents = body["dependents"]
        self.assertTrue(
            any("client.py" in str(d) for d in dependents),
            f"expected client.py dependent, got {dependents}",
        )
        # Non-source fields produce no edges.
        status, body = self._admin(
            "GET", "/v1/admin/intel/graph/impact?contract=scan-test&field=missing_field"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["dependents"], [])

    def test_admin_subscription_routes_require_admin_key(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/v1/admin/subscriptions")
        res = conn.getresponse()
        res.read()
        conn.close()
        self.assertEqual(res.status, 401)

    def test_admin_gc_requires_retention_config(self):
        # This fixture has an admin key but no artifact TTL configured.
        status, _ = self._admin("POST", "/v1/admin/gc")
        self.assertEqual(status, 409)

    def test_hook_hidden_without_secret(self):
        registry = JobRegistry()
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.jobs_dir, registry, self.auth, subscriptions=self.subs),
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/v1/hooks/github", body=b"{}", headers={"Content-Type": "application/json"})
            res = conn.getresponse()
            res.read()
            conn.close()
            self.assertEqual(res.status, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()


@unittest.skipUnless(shutil.which("openssl"), "openssl required to mint a test cert")
class TestServeTLS(unittest.TestCase):
    """--tls-cert/--tls-key wrap the listening socket; HTTPS works end-to-end."""

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        root = Path(cls._tmpdir.name)
        cls.cert = root / "cert.pem"
        cls.key = root / "key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(cls.key), "-out", str(cls.cert),
                "-days", "1", "-subj", "/CN=localhost",
            ],
            check=True, capture_output=True,
        )
        cls.jobs_dir = root / "jobs"
        cls.jobs_dir.mkdir()
        cls.registry = JobRegistry()
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(cls.jobs_dir, cls.registry)
        )
        _wrap_tls(cls.httpd, str(cls.cert), str(cls.key))
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def test_https_healthz(self):
        import ssl as _ssl

        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=10, context=ctx)
        conn.request("GET", "/healthz")
        res = conn.getresponse()
        body = json.loads(res.read())
        conn.close()
        self.assertEqual(res.status, 200)
        self.assertEqual(body["status"], "healthy")


if __name__ == "__main__":
    unittest.main()
