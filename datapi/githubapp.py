"""
Minimal GitHub App client for the ``datapi serve`` drift pipeline.

Stdlib-only (``urllib``, ``subprocess``, ``hashlib``, ``hmac``, ``json``,
``base64``, ``time``). App JWTs are RS256-signed by shelling out to the
``openssl`` binary (``openssl dgst -sha256 -sign``) — the Python standard
library has no RSA implementation and the core must stay dependency-free.

Flow: ``app JWT`` -> ``POST /app/installations/{id}/access_tokens`` ->
short-lived installation token -> Contents/Refs/Pulls REST calls.
"""

import base64
import json
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

_API_BASE = "https://api.github.com"
_UA = "datapi-githubapp"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class GitHubError(Exception):
    """Raised for non-2xx GitHub API responses."""

    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


class GitHubAppClient:
    """Authenticates as a GitHub App and opens pull requests.

    ``private_key_path`` is a PEM-encoded RSA key registered on the App.
    ``api_base`` is overridable for tests.
    """

    def __init__(
        self,
        app_id: str,
        private_key_path: str,
        api_base: str = _API_BASE,
    ):
        self.app_id = str(app_id)
        self._key_path = str(private_key_path)
        self._api_base = api_base.rstrip("/")
        self._tokens: Dict[str, tuple] = {}  # repo -> (token, expires_epoch)

    # -- auth ---------------------------------------------------------

    def _app_jwt(self) -> str:
        now = int(time.time())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        payload = _b64url(
            json.dumps({"iat": now - 60, "exp": now + 540, "iss": self.app_id}).encode()
        )
        signing_input = f"{header}.{payload}".encode("ascii")
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", self._key_path],
            input=signing_input,
            capture_output=True,
        )
        if proc.returncode != 0:
            raise GitHubError(0, f"openssl signing failed: {proc.stderr.decode(errors='replace')[:300]}")
        return f"{header}.{payload}.{_b64url(proc.stdout)}"

    def _request(
        self,
        method: str,
        path: str,
        token: str,
        body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        url = f"{self._api_base}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", _UA)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                raw = res.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise GitHubError(exc.code, detail) from exc

    def _installation_token(self, repo: str) -> str:
        """Returns a cached-or-fresh installation token for ``owner/name``."""
        cached = self._tokens.get(repo)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        installation = self._request(
            "GET", f"/repos/{repo}/installation", self._app_jwt()
        )
        minted = self._request(
            "POST",
            f"/app/installations/{installation['id']}/access_tokens",
            self._app_jwt(),
            {},
        )
        expires = minted.get("expires_at")
        try:
            expiry = datetime.fromisoformat(str(expires).replace("Z", "+00:00")).timestamp()
        except (AttributeError, ValueError):
            expiry = time.time() + 3600
        self._tokens[repo] = (minted["token"], expiry)
        return minted["token"]

    # -- pull requests -------------------------------------------------

    def create_pull_request(
        self,
        repo: str,
        files: Dict[str, str],
        title: str,
        body: str,
        base: Optional[str] = None,
        head: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Commits ``files`` (repo-relative posix path -> UTF-8 content) to a
        new ``datapi/drift-*`` branch and opens a PR. Returns the PR object.

        Idempotent-ish: an existing open PR from the same head branch is
        returned instead of erroring on the 422 'already exists' response.
        """
        token = self._installation_token(repo)
        if base is None:
            repo_info = self._request("GET", f"/repos/{repo}", token)
            base = repo_info.get("default_branch") or "main"
        head = head or f"datapi/drift-{uuid.uuid4().hex[:10]}"

        ref = self._request("GET", f"/repos/{repo}/git/ref/heads/{base}", token)
        base_sha = ref["object"]["sha"]
        try:
            self._request(
                "POST",
                f"/repos/{repo}/git/refs",
                token,
                {"ref": f"refs/heads/{head}", "sha": base_sha},
            )
        except GitHubError as exc:
            if exc.status != 422:
                raise  # ref already exists is fine; anything else is real

        for path, content in files.items():
            existing = None
            try:
                existing = self._request(
                    "GET",
                    f"/repos/{repo}/contents/{path}?ref={head}",
                    token,
                )
            except GitHubError as exc:
                if exc.status != 404:
                    raise
            payload: Dict[str, Any] = {
                "message": f"datapi drift: update {path}",
                "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                "branch": head,
            }
            if existing and existing.get("sha"):
                payload["sha"] = existing["sha"]
            self._request("PUT", f"/repos/{repo}/contents/{path}", token, payload)

        try:
            return self._request(
                "POST",
                f"/repos/{repo}/pulls",
                token,
                {"title": title, "head": head, "base": base, "body": body},
            )
        except GitHubError as exc:
            if exc.status == 422:
                pulls = self._request(
                    "GET",
                    f"/repos/{repo}/pulls?head={repo.split('/')[0]}:{head}&state=open",
                    token,
                )
                if pulls:
                    return pulls[0]
            raise
