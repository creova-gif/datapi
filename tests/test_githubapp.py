"""Tests for the GitHub App client and drift-job auto-PR creation."""

import base64
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from datapi.githubapp import GitHubAppClient, GitHubError
from datapi.infer import infer_from_file
from datapi.serve import run_drift
from datapi.subscriptions import schema_to_dict


class _FakeGitHub(BaseHTTPRequestHandler):
    """Minimal GitHub REST fake: installation, refs, contents, pulls."""

    state = {}

    def log_message(self, *args):
        pass

    def _json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self, kind, payload):
        type(self).state.setdefault("calls", []).append((kind, payload))

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        st = type(self).state
        if path.endswith("/installation"):
            self._json(200, {"id": 42})
        elif "/git/ref/heads/" in path:
            self._json(200, {"object": {"sha": "base-sha-1"}})
        elif "/contents/" in path:
            rel = path.split("/contents/", 1)[1]
            files = st.get("files", {})
            if rel in files:
                self._json(200, {"sha": f"sha-{rel}", "content": "eA=="})
            else:
                self._json(404, {"message": "Not Found"})
        elif path.endswith("/pulls") and "head=" in urllib.parse.urlparse(self.path).query:
            self._json(200, st.get("existing_pulls", []))
        elif path.count("/") == 3:  # /repos/{o}/{r}
            self._json(200, {"default_branch": "main"})
        else:
            self._json(404, {"message": f"unhandled GET {path}"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        st = type(self).state
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if "access_tokens" in path:
            st["token_calls"] = st.get("token_calls", 0) + 1
            self._json(200, {"token": "ghs_test_token", "expires_at": "2999-01-01T00:00:00Z"})
        elif path.endswith("/git/refs"):
            self._record("create_ref", body)
            self._json(201, {"ref": body.get("ref")})
        elif path.endswith("/pulls"):
            self._record("create_pr", body)
            if st.get("pulls_422"):
                self._json(422, {"message": "Validation Failed"})
            else:
                self._json(201, {"html_url": "https://github.com/acme/widgets/pull/7", "number": 7})
        else:
            self._json(404, {"message": f"unhandled POST {path}"})

    def do_PUT(self):
        path = urllib.parse.urlparse(self.path).path
        st = type(self).state
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if "/contents/" in path:
            rel = urllib.parse.unquote(path.split("/contents/", 1)[1].split("?")[0])
            content = base64.b64decode(body.get("content", "")).decode("utf-8")
            self._record("put_file", {"path": rel, "branch": body.get("branch"), "content": content})
            st.setdefault("files", {})[rel] = content
            self._json(200, {"content": {"path": rel}})
        else:
            self._json(404, {"message": f"unhandled PUT {path}"})


@unittest.skipUnless(shutil.which("openssl"), "openssl binary required for JWT signing")
class TestGitHubAppClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.key_path = Path(cls._tmpdir.name) / "app.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(cls.key_path), "2048"],
            check=True, capture_output=True,
        )
        _FakeGitHub.state = {"calls": [], "token_calls": 0}
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeGitHub)
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()
        cls.client = GitHubAppClient(
            "12345", str(cls.key_path), api_base=f"http://127.0.0.1:{cls.port}"
        )

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    def test_app_jwt_is_three_part_b64url(self):
        jwt = self.client._app_jwt()
        parts = jwt.split(".")
        self.assertEqual(len(parts), 3)
        header = json.loads(base64.urlsafe_b64decode(parts[0] + "=="))
        self.assertEqual(header["alg"], "RS256")
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
        self.assertEqual(payload["iss"], "12345")
        self.assertGreater(payload["exp"], payload["iat"])

    def test_bad_key_path_raises(self):
        client = GitHubAppClient("1", "/nonexistent/key.pem", api_base="http://127.0.0.1:1")
        with self.assertRaises(GitHubError):
            client._app_jwt()

    def test_create_pull_request_commits_files_and_opens_pr(self):
        _FakeGitHub.state = {"calls": [], "token_calls": 0}
        pr = self.client.create_pull_request(
            "acme/widgets",
            {"src/client.py": "print('hi')\n", "src/util.ts": "export const x = 1;\n"},
            title="datapi drift",
            body="see report",
        )
        self.assertEqual(pr["number"], 7)
        calls = _FakeGitHub.state["calls"]
        ref = next(c for k, c in calls if k == "create_ref")
        self.assertTrue(ref["ref"].startswith("refs/heads/datapi/drift-"))
        puts = [c for k, c in calls if k == "put_file"]
        self.assertEqual(len(puts), 2)
        self.assertTrue(all(p["branch"].startswith("datapi/drift-") for p in puts))
        pr_call = next(c for k, c in calls if k == "create_pr")
        self.assertEqual(pr_call["base"], "main")
        self.assertIn("datapi drift", pr_call["title"])
        # Installation token minted once and cached.
        self.assertEqual(_FakeGitHub.state["token_calls"], 1)

    def test_pr_422_returns_existing_open_pr(self):
        _FakeGitHub.state = {
            "calls": [], "token_calls": 0, "pulls_422": True,
            "existing_pulls": [{"html_url": "https://github.com/acme/widgets/pull/3", "number": 3}],
        }
        pr = self.client.create_pull_request(
            "acme/widgets", {"a.py": "x = 1\n"}, title="t", body="b"
        )
        self.assertEqual(pr["number"], 3)


class TestDriftAutoPR(unittest.TestCase):
    """run_drift with auto_pr opens a PR on the consumer repo."""

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        root = Path(cls._tmpdir.name)
        cls.jobs_dir = root / "jobs"
        cls.jobs_dir.mkdir()

        old_csv = root / "widgets_old.csv"
        old_csv.write_text("id,name,note\n1,Widget,hello\n")
        cls.baseline = root / "baseline.json"
        cls.baseline.write_text(json.dumps(schema_to_dict(infer_from_file(old_csv))))
        cls.new_csv = root / "widgets_new.csv"
        cls.new_csv.write_text("id,name\n1,Widget\n")  # 'note' removed

        cls.consumer = root / "consumer"
        cls.consumer.mkdir()
        (cls.consumer / "client.py").write_text('value = row["note"]\n')

        cls.key_path = root / "app.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(cls.key_path), "2048"],
            check=True, capture_output=True,
        )
        _FakeGitHub.state = {"calls": [], "token_calls": 0}
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeGitHub)
        cls.port = cls.httpd.server_address[1]
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmpdir.cleanup()

    @unittest.skipUnless(shutil.which("openssl"), "openssl binary required")
    def test_drift_job_opens_consumer_pr(self):
        spec = {
            "kind": "drift",
            "baseline": str(self.baseline),
            "data": str(self.new_csv),
            "name": "widget",
            "repo": "acme/widgets-api",
            "head_sha": "abc123",
            "consumer_dir": str(self.consumer),
            "consumer_repo": "acme/widgets-web",
            "auto_pr": True,
            "pr_base": "develop",
            "github": {
                "app_id": "12345",
                "key_path": str(self.key_path),
                "api_base": f"http://127.0.0.1:{self.port}",
            },
        }
        out_dir, files = run_drift(spec, self.jobs_dir, "acme", "jobpr1")
        report = json.loads((Path(out_dir) / "drift_report.json").read_text())
        pr = report["pull_request"]
        self.assertEqual(pr["status"], "opened")
        self.assertEqual(pr["url"], "https://github.com/acme/widgets/pull/7")
        self.assertEqual(pr["repo"], "acme/widgets-web")
        self.assertEqual(pr["files"], ["client.py"])
        # The committed content is the PATCHED source, not the original.
        put = next(c for k, c in _FakeGitHub.state["calls"] if k == "put_file")
        self.assertIn('.get("note"', put["content"])
        # consumer_dir mirror is untouched so future diffs still work.
        self.assertEqual(
            (self.consumer / "client.py").read_text(), 'value = row["note"]\n'
        )
        # pr_base honored on the PR.
        pr_call = next(c for k, c in _FakeGitHub.state["calls"] if k == "create_pr")
        self.assertEqual(pr_call["base"], "develop")
        self.assertIn("pr_body.md", files)

    def test_auto_pr_skipped_without_github_creds(self):
        spec = {
            "kind": "drift",
            "baseline": str(self.baseline),
            "data": str(self.new_csv),
            "consumer_dir": str(self.consumer),
            "consumer_repo": "acme/widgets-web",
            "auto_pr": True,
            # no "github" block -> no PR attempt, no error
        }
        out_dir, _ = run_drift(spec, self.jobs_dir, "acme", "jobpr2")
        report = json.loads((Path(out_dir) / "drift_report.json").read_text())
        self.assertNotIn("pull_request", report)

    def test_auto_pr_error_recorded_not_raised(self):
        spec = {
            "kind": "drift",
            "baseline": str(self.baseline),
            "data": str(self.new_csv),
            "consumer_dir": str(self.consumer),
            "consumer_repo": "acme/widgets-web",
            "auto_pr": True,
            "github": {"app_id": "1", "key_path": "/nonexistent.pem",
                       "api_base": "http://127.0.0.1:1"},
        }
        out_dir, _ = run_drift(spec, self.jobs_dir, "acme", "jobpr3")
        report = json.loads((Path(out_dir) / "drift_report.json").read_text())
        self.assertEqual(report["pull_request"]["status"], "error")
        self.assertTrue(report["pull_request"]["error"])


if __name__ == "__main__":
    unittest.main()
