# Architecture

Datapi is a deterministic schema-to-API compiler. Point it at a dataset and it
emits a complete, readable, production-shaped FastAPI project — OpenAPI 3.1
contract, Pydantic v2 models, storage layer, tests, branded docs, SDKs, Docker,
and Terraform — with zero runtime vendor lock-in. The compiler itself is pure
Python standard library (`dependencies = []` in `pyproject.toml`); `duckdb` is
an isolated optional extra (`datapi[analytics]`).

## Compiler pipeline

```
data source (.csv / .json / .sqlite / .parquet*)
        │
        ▼
datapi/infer.py        SchemaDef inference: field names, types, PK detection,
                       nullability, FK relationships, sample records
        │
        ▼
datapi/planner.py      APIPlan: intent parsing ("read-only", auth flag,
                       db backend), resource naming, feature toggles
                       (allow_create, auth_enabled, db_backend)
        │
        ▼
datapi/generator.py    Emits the project tree:
                       ├── app/main.py            FastAPI service
                       ├── openapi.json/.yaml     OpenAPI 3.1 contract
                       ├── tests/test_api.py      generated functional suite
                       ├── tests/test_contract.py spec-conformance + hostile-input suite
                       ├── docs/api-reference.html branded static API reference
                       ├── Dockerfile             non-root python:3.12-slim image
                       ├── sdk/python + sdk/typescript  generated client SDKs
                       └── terraform/             Cloud Run / App Runner / Fly.io
        │
        ▼
datapi/deployer.py     Deployment bundles: fly.toml, AWS App Runner manifests,
                       GCP Cloud Run Terraform with secrets wired to
                       Secret Manager / Secrets Manager.
```

`datapi/analytics.py` emits optional `/analytics/summary` and
`/analytics/timeseries` endpoints backed by DuckDB when installed, with a
SQLite window-function fallback — all identifiers validated against the
inferred schema allowlist, all values parameterized.

## Drift lifecycle (SelfHeal)

```
old dataset ─┐
             ├─► datapi/diff.py     SchemaDiff: FIELD_ADDED/REMOVED/
new dataset ─┘                       TYPE_CHANGED, BREAKING vs NON_BREAKING
                     │
                     ▼
        datapi/patcher.py   consumer-code patches (.ts/.tsx/.py),
                            AST-verified before write, dry-run default
                     │
                     ▼
        `datapi heal`       composes both: drift report (--report),
                            staged patches (--consumer-dir), exit 2 on
                            breaking drift → CI release gate.
                            Human-gated: nothing merges or applies itself.
```

## Generated service architecture

- **RFC 7807 errors** — every failure is `application/problem+json`.
- **Cursor pagination** — opaque base64 cursors with `next_cursor`/`has_more`.
- **Idempotency-Key** — POST replay safety with cached responses.
- **Scoped auth** (`--auth api-key`) — `API_KEYS` JSON map of key→scopes;
  `read` guards GETs, `write` guards mutations. `API_KEY` merged as full
  access. Constant-time comparison, fail-closed on missing config.
- **Storage backends** — `memory` (dict, default) or `sqlite` (durable file,
  atomic int-PK allocation, once-only seeding, Decimal-aware columns).
- **Decimal discipline** — `Decimal` fields serialize as strings end-to-end;
  no float rounding of money.

## Hosted control plane (Approach B)

`datapi serve` is the local scaffold of the hosted generation service: a
loopback-default HTTP job API (`POST /v1/generate` JSON or multipart,
`GET /v1/jobs`, `GET /v1/jobs/<id>`, `GET /v1/jobs/<id>/download`,
`POST /v1/jobs/<id>/cancel`, `GET /v1/usage`) with content-type
enforcement, loopback Origin requirements, tenant-scoped API keys, and
an `/v1/admin/*` tenant/key-management surface behind a separate admin
bearer token. It also hosts the drift pipeline: HMAC-verified
`POST /v1/hooks/github` push events enqueue `kind:"drift"` jobs that diff
a stored baseline `SchemaDef` against an updated data source and emit
`drift_report.json`, `pr_body.md`, and consumer `.patch` files;
subscriptions (`datapi/subscriptions.py`) can set `auto_pr` +
`consumer_repo` to open consumer PRs via `datapi/githubapp.py` (App JWT
signed by `openssl`, installation tokens, Contents/Refs/Pulls API).
Design:
`docs/designs/2026-11-30-approach-b-hosted-platform.md`.

## Studio

`datapi studio` serves a self-contained in-browser workspace
(`datapi/studio/index.html`, no build step, no backend) that mirrors the
compiler pipeline client-side for inspection, preview, and API design
exploration.

## Invariants (see `AGENTS.md`, `docs/adr/`)

1. Zero-dependency compiler core — no runtime deps outside stdlib.
2. Deterministic codegen — identical input → identical output; verified by
   byte-comparison tests.
3. Fail-closed security — no placeholder keys, no wildcard credentialed CORS,
   no unvalidated SQL identifiers.
4. Human-gated remediation — SelfHeal stages verified patches; merges and
   applies stay explicit.

*Parquet ingestion requires the optional `duckdb` extra.*
