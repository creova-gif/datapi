"""Tests for usage metering and plan-limit enforcement in datapi serve."""

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from datapi.metering import UsageMeter
from datapi.serve import JobRegistry, TenantAuth, make_handler
from http.server import ThreadingHTTPServer


class TestUsageMeter(unittest.TestCase):
    def test_record_and_count_per_tenant(self):
        with tempfile.TemporaryDirectory() as td:
            meter = UsageMeter(Path(td) / "metering.db")
            meter.record_job("acme")
            meter.record_job("acme")
            meter.record_job("globex")
            self.assertEqual(meter.jobs_on("acme"), 2)
            self.assertEqual(meter.jobs_on("globex"), 1)
            self.assertEqual(meter.jobs_on("initech"), 0)

    def test_counts_survive_restart(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "metering.db"
            UsageMeter(db).record_job("acme")
            self.assertEqual(UsageMeter(db).jobs_on("acme"), 1)

    def test_default_bucket_for_unauthenticated(self):
        with tempfile.TemporaryDirectory() as td:
            meter = UsageMeter(Path(td) / "metering.db")
            meter.record_job(None)
            self.assertEqual(meter.jobs_on(None), 1)
            self.assertEqual(meter.jobs_on("acme"), 0)

    def test_summary_shape(self):
        with tempfile.TemporaryDirectory() as td:
            meter = UsageMeter(Path(td) / "metering.db")
            meter.record_job("acme")
            summary = meter.summary("acme", {"jobs_per_day": 10})
            self.assertEqual(summary["tenant_id"], "acme")
            self.assertEqual(summary["jobs_today"], 1)
            self.assertEqual(summary["limits"], {"jobs_per_day": 10})
            self.assertTrue(summary["day"])


class TestServeMetering(unittest.TestCase):
    """Plan limits enforced at submit time + /v1/usage reporting."""

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.jobs_dir = Path(cls._tmpdir.name) / "jobs"
        cls.jobs_dir.mkdir()
        cls.registry = JobRegistry()
        cls.meter = UsageMeter(cls.jobs_dir / "metering.db")
        tenants = {
            "tenants": {
                "acme": {
                    "name": "Acme",
                    "keys": ["dapi_acme_secret"],
                    "limits": {"jobs_per_day": 1, "concurrent": 1},
                },
                "globex": {"name": "Globex", "keys": ["dapi_globex_secret"]},
            }
        }
        cls.auth = TenantAuth(tenants["tenants"])
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(cls.jobs_dir, cls.registry, cls.auth, None, cls.meter),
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

    def _write_csv(self, name="metered.csv"):
        p = Path(self._tmpdir.name) / name
        p.write_text("id,name\n1,Widget\n")
        return str(p)

    def test_usage_requires_key(self):
        status, _ = self._request("GET", "/v1/usage")
        self.assertEqual(status, 401)

    def test_daily_quota_enforced(self):
        csv = self._write_csv("quota1.csv")
        status, body = self._request(
            "POST", "/v1/generate", {"data": csv, "name": "w1"}, token="dapi_acme_secret"
        )
        self.assertEqual(status, 202)

        # Second submission same day exceeds jobs_per_day=1.
        status, body = self._request(
            "POST", "/v1/generate",
            {"data": self._write_csv("quota2.csv"), "name": "w2"},
            token="dapi_acme_secret",
        )
        self.assertEqual(status, 429)
        self.assertIn("quota", body["detail"])

        # Unlimited tenant unaffected.
        status, _ = self._request(
            "POST", "/v1/generate",
            {"data": self._write_csv("quota3.csv"), "name": "w3"},
            token="dapi_globex_secret",
        )
        self.assertEqual(status, 202)

    def test_usage_endpoint_reports_counts_and_limits(self):
        status, body = self._request("GET", "/v1/usage", token="dapi_acme_secret")
        self.assertEqual(status, 200)
        self.assertEqual(body["tenant_id"], "acme")
        self.assertGreaterEqual(body["jobs_today"], 1)
        self.assertEqual(body["limits"]["jobs_per_day"], 1)

        status, globex = self._request("GET", "/v1/usage", token="dapi_globex_secret")
        self.assertEqual(status, 200)
        self.assertEqual(globex["tenant_id"], "globex")
        self.assertEqual(globex["limits"], {})

    def test_invalid_limits_rejected_at_load(self):
        with self.assertRaises(ValueError):
            TenantAuth({"t": {"keys": ["k"], "limits": {"jobs_per_day": 0}}})
        with self.assertRaises(ValueError):
            TenantAuth({"t": {"keys": ["k"], "limits": {"concurrent": "many"}}})


if __name__ == "__main__":
    unittest.main()
