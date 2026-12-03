"""Contract intelligence registry: versioned contracts + drift outcomes."""

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from datapi.infer import infer_from_file
from datapi.registry import ContractRegistry
from datapi.serve import JobRegistry, TenantAuth, make_handler, run_drift
from datapi.subscriptions import schema_to_dict


class TestContractRegistry(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.reg = ContractRegistry(self.root / "registry.db")

    def test_record_contract_dedupes_unchanged(self):
        payload = {"resource": "widget", "fields": [{"name": "id", "type": "int"}]}
        self.assertTrue(
            self.reg.record_contract("sub-1", "schema", payload, source="acme/widgets")
        )
        # Same payload -> same digest -> no new version.
        self.assertFalse(self.reg.record_contract("sub-1", "schema", payload))
        versions = self.reg.contract_versions("sub-1")
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["source"], "acme/widgets")
        self.assertEqual(len(versions[0]["digest"]), 64)

    def test_new_digest_appends_version(self):
        self.reg.record_contract("sub-1", "schema", {"v": 1})
        self.reg.record_contract("sub-1", "schema", {"v": 2})
        self.assertEqual(len(self.reg.contract_versions("sub-1")), 2)
        # Key order must not affect the digest.
        self.reg.record_contract("sub-2", "schema", {"b": 1, "a": 2})
        self.assertFalse(self.reg.record_contract("sub-2", "schema", {"a": 2, "b": 1}))

    def test_latest_contract_parses_payload(self):
        self.reg.record_contract("sub-1", "schema", {"fields": ["id"]})
        latest = self.reg.latest_contract("sub-1")
        self.assertEqual(latest["payload"], {"fields": ["id"]})
        self.assertIsNone(self.reg.latest_contract("nope"))

    def test_events_and_stats(self):
        self.reg.record_contract("sub-1", "schema", {"v": 1})
        self.reg.record_event(
            "sub-1",
            "drift",
            {"has_breaking_changes": True, "pull_request": {"status": "opened"}},
            job_id="j1",
        )
        self.reg.record_event("sub-2", "drift", {"has_breaking_changes": False})
        stats = self.reg.stats()
        self.assertEqual(stats["contracts"], 1)
        self.assertEqual(stats["versions"], 1)
        self.assertEqual(stats["events"], 2)
        self.assertEqual(stats["drift_events_with_breaking_changes"], 1)
        self.assertEqual(stats["pull_requests_opened"], 1)
        events = self.reg.events(name="sub-1")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["summary"]["has_breaking_changes"], True)
        self.assertEqual(events[0]["job_id"], "j1")
        self.assertEqual(len(self.reg.events(limit=1)), 1)

    def test_list_contracts(self):
        self.reg.record_contract("b-sub", "schema", {"v": 1})
        self.reg.record_contract("a-sub", "schema", {"v": 1})
        self.reg.record_contract("a-sub", "schema", {"v": 2})
        listing = self.reg.list_contracts()
        self.assertEqual([c["name"] for c in listing], ["a-sub", "b-sub"])
        self.assertEqual(listing[0]["versions"], 2)


class TestRunDriftRecordsIntelligence(unittest.TestCase):
    def test_drift_job_records_contract_and_event(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs_dir = root / "jobs"
            old_csv = root / "widgets_old.csv"
            old_csv.write_text("id,name,note\n1,Widget,hello\n")
            baseline = root / "baseline.json"
            baseline.write_text(json.dumps(schema_to_dict(infer_from_file(old_csv))))
            new_csv = root / "widgets_new.csv"
            new_csv.write_text("id,name\n1,Widget\n")  # 'note' removed -> BREAKING

            spec = {
                "kind": "drift",
                "subscription": "acme-widgets",
                "baseline": str(baseline),
                "data": str(new_csv),
                "name": "widget",
                "repo": "acme/widgets-api",
                "head_sha": "abc123",
            }
            out_dir, _ = run_drift(spec, jobs_dir, "acme", "job-intel-1")
            self.assertTrue((out_dir / "drift_report.json").exists())

            intel = ContractRegistry(jobs_dir / "registry.db")
            latest = intel.latest_contract("acme-widgets")
            self.assertIsNotNone(latest)
            self.assertEqual(latest["source"], "acme/widgets-api")
            self.assertEqual(latest["payload"]["resource_name"], "widget")

            events = intel.events(name="acme-widgets")
            self.assertEqual(len(events), 1)
            summary = events[0]["summary"]
            self.assertEqual(summary["repo"], "acme/widgets-api")
            self.assertEqual(summary["head_sha"], "abc123")
            self.assertTrue(summary["has_breaking_changes"])
            self.assertEqual(summary["breaking"], 1)
            self.assertIn("FIELD_REMOVED", summary["change_types"])
            self.assertEqual(events[0]["job_id"], "job-intel-1")

            # A second identical drift run dedupes the contract version
            # but still appends an event (each observation is history).
            run_drift(spec, jobs_dir, "acme", "job-intel-2")
            intel2 = ContractRegistry(jobs_dir / "registry.db")
            self.assertEqual(len(intel2.contract_versions("acme-widgets")), 1)
            self.assertEqual(len(intel2.events(name="acme-widgets")), 2)


class TestAdminIntelEndpoints(unittest.TestCase):
    ADMIN = "adm_intel"

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.jobs_dir = Path(cls._tmpdir.name) / "jobs"
        cls.jobs_dir.mkdir()
        intel = ContractRegistry(cls.jobs_dir / "registry.db")
        intel.record_contract("sub-1", "schema", {"v": 1}, source="acme/widgets")
        intel.record_contract("sub-1", "schema", {"v": 2}, source="acme/widgets")
        intel.record_event(
            "sub-1", "drift", {"has_breaking_changes": True}, job_id="j9"
        )
        tenants_path = Path(cls._tmpdir.name) / "tenants.json"
        tenants_path.write_text(json.dumps({"tenants": {"acme": {"keys": ["dapi_acme"]}}}))
        auth = TenantAuth.load(tenants_path)
        cls.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(cls.jobs_dir, JobRegistry(), auth, admin_key=cls.ADMIN),
        )
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def _get(self, path, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        conn.request("GET", path, headers=headers)
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def test_intel_endpoints_require_admin(self):
        self.assertEqual(self._get("/v1/admin/intel/stats")[0], 401)
        self.assertEqual(self._get("/v1/admin/intel/stats", token="nope")[0], 401)
        self.assertEqual(self._get("/v1/admin/intel/contracts", token=self.ADMIN)[0], 200)

    def test_intel_stats(self):
        status, body = self._get("/v1/admin/intel/stats", token=self.ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(body["stats"]["contracts"], 1)
        self.assertEqual(body["stats"]["versions"], 2)
        self.assertEqual(body["stats"]["drift_events_with_breaking_changes"], 1)

    def test_intel_contract_routes(self):
        status, body = self._get("/v1/admin/intel/contracts", token=self.ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(body["contracts"][0]["name"], "sub-1")
        self.assertEqual(body["contracts"][0]["versions"], 2)

        status, body = self._get(
            "/v1/admin/intel/contracts/sub-1/versions", token=self.ADMIN
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(body["versions"]), 2)

        status, body = self._get(
            "/v1/admin/intel/contracts/sub-1/events", token=self.ADMIN
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["events"][0]["job_id"], "j9")

        status, _ = self._get(
            "/v1/admin/intel/contracts/sub-1/bogus", token=self.ADMIN
        )
        self.assertEqual(status, 404)

    def test_intel_global_events(self):
        status, body = self._get("/v1/admin/intel/events?limit=5", token=self.ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(len(body["events"]), 1)


if __name__ == "__main__":
    unittest.main()
