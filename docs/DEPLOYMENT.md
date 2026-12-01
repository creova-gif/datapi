# Deployment

## What gets deployed

Datapi produces deployable artifacts; the compiler itself is a CLI (installed
via `pip install datapi-cli` or Homebrew `datapi`). The deployable unit is the
**generated project**: FastAPI service + Dockerfile + Terraform/manifests.

## Local run

```bash
cd generated-project/
pip install -r requirements.txt
export API_KEYS='{"prod-key": "read,write"}'   # or API_KEY=<single-key>
uvicorn app.main:app --port 8000
```

Interactive docs at `/docs`, `/redoc`, `/scalar`; static reference at
`docs/api-reference.html`.

## Docker

Every generated project includes a `Dockerfile`: `python:3.12-slim`,
non-root `appuser` (UID 10001), `${PORT}`-parameterized. With `--db sqlite`
it also provisions a writable `/data` dir and sets `DATABASE_PATH`. With
`--db postgres` it emits a `DATABASE_URL` placeholder — pass the real
`postgresql://` string at runtime (e.g. `-e DATABASE_URL=...` or a secret
manager env var); Terraform wires it to a sensitive `database_url` variable
backed by GCP Secret Manager.

```bash
docker build -t myapi .
docker run -p 8080:8080 -e PORT=8080 -e API_KEYS='{"k":"read,write"}' myapi
```

## Cloud targets (`datapi deploy`)

`datapi deploy` emits bundles for **all** of:

- **GCP Cloud Run** — `terraform/` with `variable "api_key" sensitive=true`
  wired into Cloud Secret Manager (never a default, never plaintext env).
- **AWS App Runner** — Secrets Manager `runtime_environment_secrets` +
  least-privilege `GetSecretValue` IAM role.
- **Fly.io** — `fly.toml`; secrets via `fly secrets set`.

Cloud Run note: its filesystem is ephemeral — `--db sqlite` there is for dev
and persistent-volume deployments; prefer `memory` (ephemeral) or
`--db postgres` with `DATABASE_URL` (Cloud SQL, Neon, RDS, etc.) for
stateful Cloud Run services.

## Infrastructure hardening checklist for a deployed generated service

- Terminate TLS at the platform/gateway (generated services speak HTTP).
- Put a **rate limiter** in front — generated code has no built-in rate limit.
- Set `CORS_ALLOW_ORIGINS` to explicit origins when serving browsers with
  credentials; wildcard+credentials is structurally impossible to configure.
- Rotate `API_KEYS` by editing the env map; no downtime needed (loaded per
  request).
- Health check: `GET /healthz` (unauthenticated by design — keep it).

## Compiler release pipeline (this repo)

`.github/workflows/release.yml` publishes `datapi-cli` to PyPI on `v*.*.*`
tags via **Trusted Publisher OIDC** (no stored token). Homebrew formula at
`homebrew/datapi.rb`. Prerequisite: register the Trusted Publisher for repo
`creova-gif/datapi`, workflow `release.yml`, environment `pypi` — steps in
`docs/RELEASING.md`.

## Rollback

- Generated service: it's a container — redeploy the previous image tag; no
  state migrations exist (schemas are fixed at generation time).
- Datapi release: PyPI versions are immutable; rollback = `pip install
  datapi-cli==<previous>` + GitHub release notes pointing at the tag.
