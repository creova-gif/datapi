# Changelog

All notable changes to **Datapi** (formerly **APIGen**, backwards-compatible via `apigen`) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Fixed
- **Foreign keys checked on write**: generated services accepted a create or
  update whose foreign key pointed at a parent that does not exist (for
  example an order for `customer_id: 999`). `POST` and `PATCH` now return 422
  `application/problem+json` and nothing is written.
- **`/healthz` in multi-resource services**: generated services built from a
  directory or multi-table database reported only the first resource's row
  count. `records_count` is now the total across all resources, and a new
  `resources` map gives the count per resource.

### Added
- **Self-benchmark harness (`datapi benchmark`)**: new stdlib
  `datapi/benchmark.py` measures the full pipeline on synthetic
  in-process fixtures — generation time (infer+plan+project emit),
  contract accuracy, executable Python + TypeScript SDK pass rates,
  breaking-change detection precision/recall/F1 and change-type
  recall across scenario×mutation cases, and consumer-patch rate +
  post-patch syntax validity. `--runs` repeats timing, `--out` writes
  the JSON report, `--no-ts` skips the Node leg. Results are labeled
  honest self-metrics, not competitive benchmarks.
- **TypeScript SDK validation (`datapi verify`)**: `verify_typescript`
  in `datapi/verify.py` drives the generated `sdk/client.ts` through
  the same mock-server CRUD roundtrip as the Python SDK — a Node.js
  driver script (native TS type-stripping, Node >= 22.6) exercises
  health/list/get/sentinel-PATCH/create+contract-check/delete.
  Auto-skips cleanly when `node` is not on PATH. Executable validation
  caught and fixed a real generator bug: the TS SDK emitted a
  self-referential `export const XClient = XClient;` alias that made
  every generated client a SyntaxError under Node.
- **SelfHeal remediation handoff (`remediation_handoff.json`)**: new
  stdlib `datapi/handoff.py` builds a normalized remediation spec
  (`spec_version: 1.0`, kind `schema-drift-remediation`) from any
  `SchemaDiff` — per-change field/type/severity/description, consumer
  blast radius from the dependency graph, patch/PR outcomes,
  recommended actions, and an explicit `boundary` block declaring
  what datapi owns (detection, contracts, patch staging) vs delegates
  (runtime remediation). Drift jobs (`datapi serve`) emit the spec as
  a job artifact; `datapi heal --handoff PATH` emits it on the CLI
  path on both healthy and breaking exits.
- **Contract templates & connector specs**: new stdlib
  `datapi/templates.py` — a catalog of reusable field conventions
  (`audit`, `soft-delete`, `money`, `optimistic-lock`, `external-ref`,
  `idempotent-create`) applied via repeatable `datapi generate
  --template NAME` (merged into the inferred schema pre-plan,
  deduplicated, original untouched). `datapi template list|show`
  browses the catalog. Every generated project now also emits
  `integration.json` — a declarative connector spec covering auth
  scheme, pagination/error/idempotency conventions, per-resource field
  contracts, and applied-template conventions.
- **Executable SDK validation (`datapi verify`)**: new stdlib
  `datapi/verify.py` stands up a local mock server implementing the
  generated REST contract (list/get/create/update/delete over
  in-memory records, `q`/pagination/`/healthz`), compiles the generated
  **Python SDK** from `generate_python_sdk`, and drives a real CRUD
  roundtrip — health check, list, get-by-id, sentinel-value PATCH,
  create (with created-record contract validation), delete. Record
  conformance is checked via `contractcheck.validate_records`;
  schemas without a primary key degrade gracefully (id-based checks
  skipped, create still verified). `datapi verify -d data.csv|.json|
  .sqlite` prints per-check results and exits non-zero on failure.
- **Executable contract artifacts (`datapi contract-check`)**: new
  stdlib `datapi/contractcheck.py` exports any `SchemaDef` as JSON
  Schema (draft 2020-12, `contract.schema.json`) and generates a
  self-contained stdlib `unittest` module (`test_contract.py`) with
  embedded sample records — runnable anywhere via
  `python3 -m unittest` with zero dependencies. `--data file.csv|.json`
  validates records against the contract in-process (required /
  nullable / type / enum rules; CSV cells coerced to inferred types)
  and exits non-zero on violations. Drift jobs now emit both artifacts
  for the observed schema alongside `drift_report.json`.
- **Proactive dependency scans for `datapi serve`**: creating or updating
  a subscription via `PUT /v1/admin/subscriptions/{id}` with
  `consumer_dir` + `baseline` now scans consumer sources for references
  to every baseline field (`extract_baseline_dependencies` in
  `datapi/graph.py`, sharing the drift-scan core) and records
  `consumer_file → field` edges (evidence `change_type: BASELINE`) plus
  the `consumer_repo → contract` edge in `registry.db`. The dependency
  graph and `/v1/admin/intel/graph/impact` blast-radius answers are
  populated at watch-creation time, before the first drift event. The
  scan is best-effort and never fails the subscription write.
- **Compatibility intelligence for `datapi serve`**: new stdlib
  `datapi/intelligence.py` scores contracts and fields from the
  accumulated registry + dependency graph — per-contract stability
  (drift frequency, breaking rate, PR remediation, dependency edges),
  per-field risk (break counts joined with dependent consumer files),
  and global recurring-pattern summaries. Drift event summaries now
  record per-field change detail to feed field-level scoring. Admin
  read API: `GET /v1/admin/intel/compatibility[?contract=]`.
- **Semantic dependency graph for `datapi serve`**: drift jobs now scan
  consumer sources for references to drifted schema fields (new stdlib
  `datapi/graph.py`) and record `consumer_file --depends_on--> field`
  plus `consumer_repo --consumes--> contract` edges in the shared
  `registry.db`. Admin read API: `GET /v1/admin/intel/graph?contract=&field=`
  and the impact query `GET /v1/admin/intel/graph/impact?contract=&field=`
  returns the consumer files that break when a field changes. Field
  detection mirrors the access patterns `datapi.patcher` rewrites;
  extraction is best-effort and capped (500 files / 512 KiB each).
- **Contract intelligence registry for `datapi serve`**: drift jobs now
  accumulate API semantics in `<jobs-dir>/registry.db` (new stdlib
  `datapi/registry.py`) — every observed schema is stored as a
  digest-deduplicated contract version and every run appends an outcome
  event (breaking-change counts by type, consumer patch count,
  pull-request result). Read API under the admin key:
  `GET /v1/admin/intel/stats`, `GET /v1/admin/intel/contracts`,
  `GET /v1/admin/intel/events?limit=`, and
  `GET /v1/admin/intel/contracts/{name}/{versions,events}`. Recording is
  best-effort and never fails a job. First slice of the M4
  intelligence-layer roadmap.
- **TLS for `datapi serve`**: `--tls-cert`/`--tls-key` (PEM pair, both or
  neither) wrap the listening socket via stdlib `ssl` — `https://` URL
  printed on startup. A reverse proxy is still recommended for real
  exposure; this covers simple deployments.
- **Admin key rotation for `datapi serve`**: `--admin-key` /
  `DATAPI_ADMIN_KEY` now accept a comma-separated list (or an iterable via
  the API) — multiple keys stay valid simultaneously so operators can add
  a new key, roll clients over, and drop the old one without downtime.
- **Auto-PR creation for drift jobs**: subscriptions gain `auto_pr` +
  `consumer_repo` (+ optional `pr_base`); with `--github-app-id` /
  `--github-app-key` (or `DATAPI_GITHUB_APP_ID`/`DATAPI_GITHUB_APP_KEY`)
  configured, a drift job with consumer patches applies them to a scratch
  copy of `consumer_dir` and opens a PR on the consumer repo via the new
  stdlib `datapi/githubapp.py` client (App JWT RS256-signed via the
  `openssl` binary → installation token → Contents/Refs/Pulls API).
  Outcome is recorded in `drift_report.json` (`pull_request`:
  opened/skipped/error) and never fails the drift job; the consumer_dir
  mirror is never mutated.
- **Graceful shutdown for `datapi serve`**: SIGINT/SIGTERM now stop the
  HTTP server and drain the job scheduler — `--shutdown-grace` seconds
  (default 10) for in-flight jobs to finish, then surviving workers are
  cancelled/killed and marked `failed` ("server shutdown") so the durable
  store never leaves jobs stuck in `queued`/`running` across restarts.
  `JobScheduler.shutdown()` + `ProcessJobRunner.shutdown()` (SIGTERM →
  grace → SIGKILL) back it; `--shutdown-grace 0` kills immediately.
- **Admin audit log for `datapi serve`**: every `/v1/admin/*` and
  `/v1/hooks/*` request — including rejected auth attempts — is appended
  as JSONL to `<jobs-dir>/audit.log` (timestamp, client IP, method, path,
  status; audit failures never break request handling). `GET
  /v1/admin/audit?tail=N` (N ≤ 500) returns the most recent entries.
- **Artifact retention for `datapi serve`**: `--retain-days` sweeps job
  output dirs, `_uploads` staging dirs, and `_results` files older than
  the cutoff (mtime-based — artifact dirs are immutable once written) at
  startup and every `--gc-interval-hours` (default 6). Live
  queued/running jobs are never collected. `POST /v1/admin/gc` runs a
  sweep on demand (409 when retention isn't configured).
- **Subscription admin API for `datapi serve` drift watches**:
  `GET`/`PUT`/`DELETE /v1/admin/subscriptions[/{id}]` under the existing
  admin key — list, merge-upsert (preserves server-managed `last_sha`,
  rejects unknown `tenant_id` and malformed entries → 422), and delete,
  persisted atomically to the subscriptions file. `SubscriptionStore`
  gained `all`/`get`/`upsert`/`remove` plus id-format validation.
- **Drift-watch webhook receiver for `datapi serve`**: `POST
  /v1/hooks/github` verifies `X-Hub-Signature-256` HMAC
  (`--webhook-secret`/`DATAPI_WEBHOOK_SECRET`) and turns `push` events
  into `kind:"drift"` jobs on the same bounded queue and isolated
  workers. `--subscriptions SUBSCRIPTIONS_JSON` registers watches
  (`repo`, `baseline` SchemaDef JSON, `data` source, optional
  `tenant_id`/`consumer_dir`/`update_baseline`); each job writes
  `drift_report.json`, `pr_body.md`, and consumer `.patch` files, with
  `last_sha` dedup for webhook retries. `datapi/subscriptions.py` adds
  the store plus `schema_to_dict`/`schema_from_dict` baseline serde.
- **Admin API for `datapi serve` tenant management**: `--admin-key` (or
  `DATAPI_ADMIN_KEY`) enables `/v1/admin/*` behind a separate bearer token
  — `GET /v1/admin/tenants`, `PUT /v1/admin/tenants/{id}` (name/limits
  upsert with the same positive-int validation), `POST
  /v1/admin/tenants/{id}/keys` (mints `dapi_…` keys; plaintext returned
  once, `sha256:` digests persisted back to the tenants config with
  optional `label`/`created` metadata), and `DELETE
  /v1/admin/tenants/{id}/keys/{key_id}` (revoke by digest prefix). Admin
  mutations require a `--tenants` config loaded from disk (503 otherwise)
  and share the loopback Origin gate.
- **Job cancellation for `datapi serve`**: `POST /v1/jobs/{id}/cancel`
  marks a queued/running job `cancelled` (409 otherwise, tenant-scoped,
  same Origin gate). Queued jobs are skipped at invoke time;
  `ProcessJobRunner.cancel()` kills the live worker subprocess;
  thread-mode jobs abort cooperatively at pipeline-stage boundaries via a
  new `should_abort` hook in `serve.build_project()`. Cancellation state
  is in-memory (`JobRegistry._cancelled`) — it does not persist across
  restarts.
- **Artifact download for `datapi serve` jobs**: `GET
  /v1/jobs/{id}/download` streams the generated project as a zip
  (`application/zip`, `datapi-<job_id>.zip`) for succeeded jobs — remote
  tenants no longer need filesystem access to retrieve artifacts.
  Tenant-scoped like job reads (404 cross-tenant), 409 before success,
  410 when artifacts are gone from disk.
- **Process-isolated build workers for `datapi serve`**: `serve()` now
  defaults to `--job-runner process`, which executes each generation job
  in a `python -m datapi.jobworker` subprocess (`datapi/jobworker.py`).
  Job timeouts become hard kills (`proc.kill()` on expiry) instead of
  cooperative between-stage checks; the worker still gets the deadline as
  an orphan backstop. Results return via `<jobs-dir>/_results/<id>.json`.
  The infer→plan→generate pipeline was extracted into
  `serve.build_project()` shared by both runners; `--job-runner thread`
  preserves the old in-process behavior.
- **Authenticated multipart upload for `datapi serve`**: `POST
  /v1/generate` now accepts `multipart/form-data` alongside JSON. File
  parts named `data` are stored per-tenant under
  `<jobs-dir>/<tenant>/_uploads/<id>/` with sanitized filenames (single
  file → file path, multiple → directory inference); text parts map to
  spec fields (`auth` coerces to bool). `--max-upload-mb` (default 50)
  caps request size → HTTP 413. Backed by `datapi/multipart.py`, a
  stdlib parser (the `cgi` module is gone in Python 3.13).
- **Usage metering + plan limits for `datapi serve`**: `datapi/metering.py`
  `UsageMeter` counts accepted generation jobs per tenant per UTC day in
  `<jobs-dir>/metering.db` (SQLite, stdlib). Tenants config accepts an
  optional `"limits"` object per tenant — `jobs_per_day` (HTTP 429 once
  exceeded) and `concurrent` (per-tenant scheduler override) — validated
  as positive integers at load. `GET /v1/usage` reports the caller's
  `jobs_today`, day, and limits. Quota is checked at submit time and
  counts only accepted jobs (queue-full 429s don't consume it).
- **Bounded job queue + durable job store for `datapi serve`**: generation
  jobs now run through `datapi/jobqueue.py` `JobScheduler` — a global
  concurrency cap (`--max-jobs`, default 4), per-tenant cap
  (`--max-jobs-per-tenant`, default 2), bounded queue depth
  (`--queue-size`, default 100 → HTTP 429 when full), and a cooperative
  per-job timeout (`--job-timeout`, default 300s, checked between
  pipeline stages; stdlib cannot kill a running thread). `JobRegistry`
  persists every job to `<jobs-dir>/jobs.db` (SQLite, stdlib) so job
  history survives control-plane restarts.
- **Multi-tenant control plane slice (`datapi serve --tenants`)**: opt-in
  API-key authentication and per-tenant job isolation for the hosted
  platform scaffold. `--tenants tenants.json` accepts
  `{"tenants": {"<id>": {"keys": ["dapi_..."]}}}` (plaintext or
  `sha256:<hex>` digests, constant-time compare); authenticated requests
  carry `Authorization: Bearer <key>`, jobs record `tenant_id`, job
  lists and lookups are tenant-scoped, and artifacts land under
  `<jobs-dir>/<tenant>/<job_id>/`. Without `--tenants` the scaffold
  remains unauthenticated and loopback-only.
- **Pyodide WASM in-browser runtime in Studio**: the simulator's new
  `JS Mock / WASM: Pyodide` runtime toggle executes requests in real
  CPython under WebAssembly. `datapi/studio/wasm_runtime.py` is a
  stdlib-only implementation of the generated service contract —
  `configure(spec)` + `handle_request(method, path, body)` bridged via
  JSON strings — covering `/healthz`, `/records`, collection routes with
  cursor/offset pagination and `q` filtering, item GET/PATCH/DELETE,
  POST create with PK allocation, `/{plural}/analytics/summary`, and
  RFC 7807 `problem+json` errors. Loads Pyodide from the jsDelivr CDN on
  first use and falls back to the JS mock if unreachable. Semantic
  runtime, not the generated FastAPI app verbatim.
- **Plugin system (`datapi generate --plugin`)**: extend generation with
  plain Python modules exposing optional `plan_hook(plan)` (mutate the
  APIPlan before emission) and `generate_hook(plan, output_dir)` (write
  extra artifacts, return emitted paths) hooks, plus `name`/`version`
  metadata. Plugins load from `.py` file paths or dotted module names
  (repeatable `--plugin`), or auto-discover via the `datapi.plugins`
  entry-point group for installed packages (`datapi/plugins.py`).
  Entry-point load failures warn and skip; explicit `--plugin` failures
  are fatal.
- **OpenAPI-import mode (`datapi generate --openapi`)**: reverse direction —
  feed an OpenAPI 3.x spec (`.json`, or `.yaml`/`.yml` with PyYAML) and
  Datapi derives one resource per path item, resolves `$ref`s to
  `components/schemas`, maps property types/formats/enums/required to
  `FieldDef`s (camelCase → snake_case), prefers write-operation schemas,
  carries the identifier field across read/write model splits so `/{id}`
  routes stay usable, and infers cross-resource foreign keys. The result
  feeds the standard pipeline: full CRUD FastAPI project, tests, SDKs,
  Terraform. Custom non-CRUD operations are not reproduced.
- **PostgreSQL storage backend (`--db postgres`)**: generated services can
  now persist to PostgreSQL instead of memory or SQLite. `datapi generate`
  vendors a zero-dependency stdlib wire client (`app/pgwire.py`, extended
  query protocol with bind parameters) and emits a dict-compatible
  `PostgresStore` mirroring the SQLite backend — seeded persistence,
  seed-once marker, atomic int-PK allocation via `INSERT ... SELECT
  MAX(pk)+1 ... RETURNING`, JSON-prefix encoding, and `ON CONFLICT`
  upserts. Configured via `DATABASE_URL`; Terraform emits a sensitive
  `database_url` variable wired to a Secret Manager env var. Works for
  single- and multi-resource projects.
- **`datapi docs` command**: emits a standalone static API reference
  (`docs/api-reference.html`) directly from a dataset or directory — the
  same branded document generated projects ship — without running full
  project generation. Supports `--intent`, `--out`, and `--open`.
- **Generated data-quality report**: every project now emits
  `docs/data-quality.md` — per-resource tables of field type/format,
  completeness over ingested rows, PK/enum/filter flags, examples, FK
  relationships, and null-rate warnings. Inference now carries
  `row_count`/`non_null_count` stats (`FieldDef`, `SchemaDef`).
- **Studio version diff**: the code editor gains a Diff toggle that
  renders a line-level comparison of the active generated file against
  the previous generation, with `+adds`/`-dels` stats in the toolbar.
  Regenerating (new dataset, resource name, or auth flags) snapshots the
  prior workspace automatically; a "regenerate to compare" hint appears
  until a baseline exists.
- **Live SQLite introspection**: `--data` now accepts `sqlite://` URIs and
  treats `.db`/`.sqlite` files as full databases — every user table becomes
  a resource with declared primary keys (`PRAGMA table_info`), real foreign
  keys (`PRAGMA foreign_key_list`), NOT NULL nullability, and `COUNT(*)`
  row counts, replacing first-table-only name-guessing. Works across
  `inspect`, `generate`, and `docs`.
- **Live PostgreSQL introspection**: `--data` now accepts
  `postgresql://`/`postgres://` URIs — every user table across non-system
  schemas becomes a resource with catalog-declared types, primary keys,
  foreign keys, and NOT NULL constraints, `COUNT(*)` row counts, and
  typed sampling (≤1000 rows/table). Implemented via `datapi/pgwire.py`,
  a zero-dependency stdlib wire-protocol client supporting Unix sockets,
  TCP, TLS negotiation, and trust/cleartext/MD5/SCRAM-SHA-256 auth.
  Works across `inspect`, `generate`, and `docs`.
- **Live MySQL/MariaDB introspection**: `--data` now accepts
  `mysql://`/`mariadb://` URIs — every BASE TABLE in the connected schema
  becomes a resource with catalog-declared types (`tinyint(1)` → bool,
  `decimal` → number, `date`/`datetime` formats), primary keys, foreign
  keys, and NOT NULL constraints from `information_schema`, `COUNT(*)`
  row counts, and typed sampling (≤1000 rows/table). Implemented via
  `datapi/mysqlwire.py`, a zero-dependency stdlib wire-protocol client
  supporting TCP and Unix sockets with `mysql_native_password` and
  `caching_sha2_password` fast-path auth. Works across `inspect`,
  `generate`, and `docs`.

## [0.2.0] - 2026-11-30

### Added
- **Repository rename to `creova-gif/datapi`**: the `apigen` console script,
  `bin/apigen`, and `apigen.py` remain as backwards-compatible aliases.
  See `docs/MIGRATION_FROM_API_GEN.md`.
- **Durable SQLite backend (`--db sqlite`)**: generated services persist to a
  local SQLite file instead of in-memory storage.
- **Directory input**: `datapi inspect` and `datapi generate` accept a
  directory of dataset files for multi-table inference.
- **Foreign-key subresource routes**: generated APIs expose nested
  `/<parent>/{id}/<children>` endpoints for inferred relationships.
- **`--auth api-key` flag form**: explicit auth selection on `generate`.
- **Contract test generation**: every generated project ships
  `tests/test_contract.py` — OpenAPI-conformance checks plus hostile-input
  cases (SQLi, path traversal, NUL bytes, oversized params) with RFC 7807
  error-shape assertions.
- **Branded static API reference**: generated projects include
  `docs/api-reference.html`, a self-contained endpoint/schema reference.
- **`datapi heal` (SelfHeal)**: schema-drift detection with a human-gated
  report (`--report`), staged consumer patches (`--apply` via `datapi patch`),
  and an exit-code-2 CI gate on breaking changes.
- **Scoped API-key authorization**: `API_KEYS` env JSON maps keys to
  `read`/`write` scopes; GET routes require `read`, mutations require
  `write`; legacy single `API_KEY` env remains as full-access fallback.
  401/403/503 semantics preserved, constant-time comparison.
- **Datapi Studio (`datapi studio`)**: single-file browser workbench for
  schema inspection, API design, generated-code review, endpoint testing,
  and version management — served locally, zero backend dependencies.
- **PyPI + Homebrew distribution**: `datapi-cli` on PyPI via Trusted
  Publishing; `creova-gif/tap/datapi` Homebrew formula; `datapi --version`.
- **Multi-Table Relational Foreign-Key Inference (`datapi/infer.py`)**:
  - `infer_from_directory()` and `infer_multi_table_relationships()` automatically resolve cross-table foreign keys (`<resource>_id` / `<resource>Id` -> target primary key) across CSV, JSON, SQLite, and Parquet files.
  - Optional `.parquet` dataset ingestion via the `datapi[analytics]` (`duckdb>=1.0.0`) extra while keeping core `dependencies = []`.
- **Vectorized DuckDB & SQLite Window Analytics (`datapi/analytics.py`)**:
  - Synthesizes `/<plural>/analytics/summary` (`COUNT`, `AVG`, `MIN`, `MAX`, `SUM`, `GROUP BY`) and `/<plural>/analytics/timeseries` (cumulative sums and 7-period moving averages) using embedded DuckDB when available with automatic fallback to stdlib SQLite window functions.
- **Zero-Dependency Python & TypeScript Client SDKs (`datapi/python_sdk_generator.py`, `datapi/sdk_generator.py`)**:
  - Emits `sdk/client.py` (`urllib.request`) and `sdk/client.ts` (`fetch`) with typed models, cursor pagination helpers, `AbortSignal` / socket timeouts, exponential backoff retries on `HTTP 429` and `503`, and RFC 7807 `DatapiAPIError` exceptions.
- **Consumer AST Code Patcher (`datapi/patcher.py`, `datapi patch`)**:
  - Rewrites downstream `.py`, `.ts`, `.tsx`, `.js`, and `.jsx` consumer files on schema renames/removals with dry-run unified diffs by default and `ast.parse()` syntax validation before disk writes.
- **Multi-Cloud Deployment Bundles (`datapi/deployer.py`, `datapi deploy`)**:
  - Generates production manifests for **Google Cloud Run v2** (`terraform/main.tf`), **AWS App Runner** (`terraform/aws_apprunner.tf`), and **Fly.io** (`fly.toml`).
- **Governance & Architectural Documentation**:
  - Added `SECURITY.md`, `AGENTS.md`, `CODE_OF_CONDUCT.md`, `.github/CODEOWNERS`, `.github/dependabot.yml`, and `docs/adr/0001-deterministic-codegen-and-zero-dep-core.md`.
- **Product & engineering documentation suite** (`docs/`): product spec,
  roadmap, competitive analysis, design system, UX audit, feature
  inventory, architecture, threat model, data privacy, AI evaluation,
  test/performance reports, deployment + operations runbooks,
  commercialization/pricing strategy, launch checklist, known
  limitations, release evidence, and `examples/demo.sh`.

### Security
- **AWS App Runner Secret Hygiene**: Replaced plaintext placeholder environment variables in `terraform/aws_apprunner.tf` with a `sensitive = true` `api_key` Terraform variable (no default value) backed by `aws_secretsmanager_secret`, `runtime_environment_secrets`, and a least-privilege `secretsmanager:GetSecretValue` App Runner instance IAM role—matching GCP Cloud Run Secret Manager parity.
- **Strict CORS Defaults**: Generated FastAPI apps and Studio templates read `CORS_ALLOW_ORIGINS` and never combine `allow_origins=["*"]` with `allow_credentials=True`.
- **Analytics SQL Identifier Allowlisting & Auth Parity**: `synthesize_summary_sql()`, `synthesize_timeseries_sql()`, and generated `/analytics/*` endpoints validate column/interval identifiers against inferred schema allowlists and enforce scoped auth when `--auth` is enabled.
- **Scoped auth fails closed**: unset `API_KEYS`/`API_KEY` yields `503`; unknown keys `401`; valid key missing scope `403`.
- **`serve` hardening**: loopback bind by default, path-traversal guards, CSRF protection, mock-data caps.
- **CI Action Pinning**: Pinned GitHub Actions in `.github/workflows/ci.yml` and `.github/actions/datapi-action/action.yml` to immutable 40-character commit SHAs.
- **Accessibility**: Studio and generated `api-reference.html` pass axe-core
  in a real browser (0 violations) — labelled controls, landmark structure,
  keyboard-focusable scroll regions, WCAG contrast ratios.

### Fixed
- SQLite backend: JSON-prefix ambiguity, seed-data resurrection, invalid-PK
  500s, decimal sort order, blank-cell handling, PK race, N+1 queries.
- `API_KEYS` and legacy `API_KEY` are merged (previously setting `API_KEYS`
  silently dropped `API_KEY` consumers).
- `heal --report` writes the drift report even on the healthy path.
- Generated contract tests gate POST-422 checks on `allow_create` and use a
  universally invalid body.
- Studio a11y: unlabeled buttons/inputs/selects, nested-landmark misuse,
  heading order, sub-contrast muted text.

---

## [0.1.0] - 2026-10-29

### Added
- **Zero-Dependency Inference Engine**:
  - Ingests CSV, JSON, and SQLite data sources.
  - Automatically classifies types (`int`, `float`, `bool`, `date`, `datetime`, `str`, `uuid`, `email`).
  - Detects primary keys (`id`, `{resource}_id`, UUIDs) and enum candidates.
- **Production FastAPI Code Generator**:
  - Emits Pydantic v2 schemas (`Create`, `Update`, `Response`, `ListResponse`).
  - Implements complete REST CRUD (`GET /resources`, `GET /resources/{id}`, `POST`, `PATCH`, `DELETE`).
  - Built-in pagination (`limit`, `offset`) and free-text search (`?q=`).
  - `/healthz` liveness probes for container platforms.
- **Turnkey API Key Authentication**:
  - Injects `X-API-Key` FastAPI security dependencies (`--auth`).
  - Automatically provisions Google Secret Manager resources and Cloud Run IAM bindings.
- **Synthetic Mock Data Synthesizer**:
  - Generates realistic, schema-valid mock records (`--mock <count>`) for client demos.
- **Automated Pytest Contract Suite**:
  - Generates `tests/test_api.py` validating OpenAPI compliance and CRUD status codes.
- **Infrastructure as Code (Terraform)**:
  - Provisions Google Cloud Run v2 services with automatic scaling and zero-downtime rollback probes.
  - Google Artifact Registry container integration.
- **CLI Interface**:
  - `datapi inspect` (`apigen inspect`): Visual terminal table of inferred schema, types, and primary keys.
  - `datapi generate` (`apigen generate`): Generates production microservice codebase in < 50ms.
  - `datapi studio` (`apigen studio`): Serves the bundled in-browser Studio (`datapi/studio/index.html`), bound to `127.0.0.1` by default (`--host`, `--port`, `--no-open`).
- **Datapi Studio (Interactive Web UI)**:
  - Zero-setup in-browser schema inference, live request simulator, code previews (FastAPI, TypeScript SDK, Terraform), cURL copy, and ZIP export.
- **Typed TypeScript Client SDK (`sdk/client.ts`)** and **Scalar API reference** (`/scalar`) in generated services.
- **Self-Maintaining API Diff & Drift Detection Engine (`datapi/diff.py`)**:
  - Diffs two schema snapshots or datasets to detect breaking vs. non-breaking changes.
  - Detects added/removed fields, type modifications, nullability changes, PK alterations, and enum drift.
- **Autonomous Pull Request Markdown Generator (`datapi/patcher.py`)**:
  - Automatically synthesizes GitHub PR descriptions with actionable impact summaries and migration steps.

### Security
- Generated `--auth` services fail closed: `503` when `API_KEY` is unset, constant-time key comparison, `401` on missing/invalid keys. No default API key is embedded.
- Generated Terraform takes the API key from a `sensitive` `api_key` variable instead of a hardcoded value.
- Generated Dockerfile runs as a non-root user; test-only dependencies moved to `requirements-dev.txt`.

### Fixed
- `--mock` seed data is emitted as Python literals (previously `true`/`false` broke the generated app's import).
- Email and UUID string formats are preserved during inference.
- `bin/datapi`, `bin/apigen`, `datapi.py`, and `apigen.py` work from any working directory; Studio is included in the installed package.
