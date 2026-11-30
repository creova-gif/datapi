# Approach B: Hosted Cloud SaaS Platform — Design

Status: **Design (scaffold shipped)**
Date: 2026-11-30
Parent doc: `apigen-schema-to-api-wedge.md` (SCOPE EXPANSION decision, 2026-11-30)

## Summary

Approach B turns the local `datapi` compiler into a multi-tenant hosted
service: upload a dataset (or point at a bucket), get an instantaneous hosted
HTTPS endpoint with an API key — plus the same `diff`/`patch` drift lifecycle
that differentiates the CLI. The CLI remains the code-generation engine and the
source of truth for everything the platform emits.

## What ships now (this change)

`datapi serve` — a zero-dependency, localhost-bound HTTP control plane
(`datapi/serve.py`) that exercises the real pipeline over HTTP:

- `POST /v1/generate` — `{ "data": "/abs/path.csv", "name"?, "auth"?, "intent"?, "mock"? }`
  → `202 {job_id}`; generation runs on a worker thread
- `GET /v1/jobs`, `GET /v1/jobs/{id}` — job status + emitted artifact paths
- `GET /healthz`

It exists to prove the control-plane loop (submit → infer → plan → generate →
artifacts) without cloud dependencies, and to define the API contract the real
platform's job service will implement.

## Target architecture

```
                      ┌───────────────────────────────┐
   Browser (Studio)   │        Control Plane          │
   CLI (datapi)   ──► │  FastAPI on Cloud Run         │
   Partners           │  /v1/generate  /v1/jobs       │
                      │  /v1/apis/{id}/keys           │
                      └───────┬───────────┬───────────┘
                              │ jobs      │ keys/metering
                    ┌─────────▼──┐   ┌────▼──────────┐
                    │  Cloud     │   │  Postgres     │
                    │  Tasks /   │   │  (tenants,    │
                    │  Build     │   │  jobs, keys,  │
                    │  workers   │   │  usage)       │
                    └─────┬──────┘   └───────────────┘
                          │ generate → docker build → push
                ┌─────────▼────────────────────────────┐
                │  Data plane: generated FastAPI apps  │
                │  per-tenant Cloud Run services,      │
                │  scale-to-zero, --db sqlite on GCS-  │
                │  mounted volume or in-memory         │
                └──────────────────────────────────────┘
```

### Pipeline stages (each maps to an existing module)

1. **Ingest**: multipart upload → GCS staging bucket (replaces the scaffold's
   server-local `data` path). Size cap + content sniffing before inference.
2. **Infer + plan**: `infer_from_file`/`infer_from_directory` → `create_api_plan`.
   Vertex AI is optional here: natural-language `intent` → structured plan
   options (auth, filters, naming), always reviewable — the deterministic path
   stays default.
3. **Generate**: `generate_project` → artifacts to a per-tenant artifact bucket.
4. **Build + deploy**: Cloud Build bakes the generated `Dockerfile`; Cloud Run
   deploys a per-API service. Endpoint URL + generated API key returned to the
   tenant. Cold path ~1–2 min (Build); a **warm path** skips the container and
   runs the generated app in a shared sandbox pool for instant preview.
5. **Operate**: per-tenant API keys (hashed at rest), request metering,
   `datapi diff`-driven redeploy webhooks when upstream data refreshes.

## Tenancy & security model

- **Tenant = API namespace.** Each hosted API gets `https://{slug}.apis.datapi.dev`
  + its own `X-API-Key` (generated per deploy, stored hashed, shown once).
- **Isolation**: one Cloud Run service per hosted API; generated code is the
  only thing that runs — no multi-tenant shared dict.
- **No secrets in artifacts**: platform injects `API_KEY`, `DATABASE_PATH`,
  `CORS_ALLOW_ORIGINS` as env vars; generated code already fails closed.
- **Abuse controls**: upload size/type limits, per-tenant rate limits at the
  control plane, job timeouts, generated services default `--auth` on.

## Open questions

1. Warm-path sandbox pool: shared process pool running generated apps (fast,
   weaker isolation) vs. per-API Cloud Run only (1–2 min, strong isolation)?
2. Billing axis: per-hosted-API seats vs. request metering?
3. Does `diff`-triggered redeploy auto-patch tenant consumers (hosted
   `datapi patch` as a service), or stay a PR artifact?

## Milestones

- **M0 (shipped)**: `datapi serve` scaffold + this contract.
- **M1**: authenticated multipart upload, persistent job store (SQLite→
  Postgres), Studio "Generate" button calling `/v1/generate`.
- **M2**: Cloud Build + per-API Cloud Run deploy, API-key issuance.
- **M3**: metering + drift-webhook redeploys + hosted `patch` artifacts.
