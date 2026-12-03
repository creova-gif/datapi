# Feature Inventory

Verified against the codebase and test suite on `main` (111 tests passing,
commit `b8f1bbc`). Status legend: ✅ shipped and tested · 🟡 scaffold/partial · ⬜ planned.

## CLI surface (`datapi <command>`)

| Command | Status | Notes |
|---|---|---|
| `inspect` | ✅ | Infers schema from a file or `--schema-dir` directory; prints JSON/ANSI. |
| `generate` | ✅ | Full project: OpenAPI 3.1, FastAPI app, pytest suite, Dockerfile, Terraform, README. Flags: `--data`, `--openapi` (spec → CRUD service), `--schema-dir`, `--out`, `--mock`, `--auth [api-key]`, `--db {memory,sqlite,postgres}`, `--intent`, `--name`, `--plugin`. |
| `diff` | ✅ | Detects schema drift between two datasets/specs; flags breaking changes. |
| `contract-check` | ✅ | `datapi/contractcheck.py`: exports a SchemaDef as JSON Schema (draft 2020-12), generates a self-contained stdlib `test_contract.py` (embedded sample records, runnable via `python3 -m unittest`), and optionally validates `.csv`/`.json` records against the contract (`--data`, exit 1 on violations). Drift jobs also emit `contract.schema.json` + `test_contract.py` artifacts for the observed schema. |
| `verify` | ✅ | `datapi/verify.py`: executable SDK validation — stdlib mock server implements the generated REST contract; the generated **Python SDK** runs a real CRUD roundtrip (health/list/get/sentinel-PATCH/create+contract-check/delete) and the generated **TypeScript SDK** (`sdk/client.ts`) runs the same roundtrip via a Node.js driver (native type-stripping; auto-skips without `node`). `validate_records` conformance throughout; degrades gracefully for pk-less schemas. `datapi verify -d <data>` exits non-zero on any failed check. |
| `template` | ✅ | `datapi/templates.py`: reusable contract-template catalog (`audit`, `soft-delete`, `money`, `optimistic-lock`, `external-ref`, `idempotent-create`) — `datapi template list|show` inspects; `datapi generate --template NAME` (repeatable) merges conventional fields into the inferred schema pre-plan. Generated projects emit `integration.json`, a declarative connector spec (auth/pagination/errors/idempotency conventions + per-resource field contracts + applied-template conventions). |
| `benchmark` | ✅ | `datapi/benchmark.py`: M4 self-benchmark on synthetic fixtures — generation time, contract accuracy, Python+TS SDK pass rates, breaking-change detection P/R/F1 + change-type recall (16 cases), consumer-patch rate + syntax validity. `datapi benchmark --runs N --out report.json [--no-ts]`; honest self-metrics, not competitive numbers. |
| `patch` | ✅ | AST-patches consumer `.ts`/`.py` code when schemas drift (`-a`/`-b` schema pair). |
| `heal` | ✅ | SelfHeal human-gated drift check: diff → report → staged consumer patches; exit 2 on breaking drift for CI gating. `--handoff PATH` emits the machine-readable `remediation_handoff.json` spec (SelfHeal boundary) on both healthy and breaking paths. |
| `studio` | ✅ | Single-file local browser Studio: schema preview, request simulator, version diff vs previous generation, ZIP export. |
| `serve` | 🟡 | Local HTTP control-plane scaffold for the hosted-platform path (Approach B). Loopback-default, JSON/multipart POST, mock cap. Optional `--tenants tenants.json` enables API-key auth (`Bearer`, SHA-256 digests, constant-time compare) with per-tenant job isolation and per-tenant artifact dirs; bounded job queue (`--max-jobs`, `--max-jobs-per-tenant`, `--queue-size` → 429, `--job-timeout` cooperative deadline), durable SQLite job store (`<jobs-dir>/jobs.db`), and usage metering (`<jobs-dir>/metering.db`): per-tenant `jobs_per_day` quota → 429, `concurrent` plan override, `GET /v1/usage`. `POST /v1/generate` accepts `multipart/form-data` uploads (`data` file parts → per-tenant `_uploads/`, `--max-upload-mb` cap → 413) via `datapi/multipart.py`. Jobs run in `python -m datapi.jobworker` subprocesses by default (`--job-runner process`) with hard-kill timeouts; `--job-runner thread` keeps cooperative in-process execution. `GET /v1/jobs/{id}/download` serves succeeded jobs' projects as zip; `POST /v1/jobs/{id}/cancel` cancels queued/running jobs (worker subprocess killed in process mode, cooperative abort in thread mode). `--admin-key` (or `DATAPI_ADMIN_KEY`; comma-separated keys allowed for rotation overlap) enables `/v1/admin/*`: `GET /v1/admin/tenants`, `PUT /v1/admin/tenants/{id}` (name/limits upsert), `POST /v1/admin/tenants/{id}/keys` (mints `dapi_…` keys, plaintext returned once, `sha256:` digests persisted to the tenants config), `DELETE /v1/admin/tenants/{id}/keys/{key_id}` (revoke by digest prefix); key entries may carry `label`/`created` metadata. `POST /v1/hooks/github` (`--subscriptions` + `--webhook-secret`/`DATAPI_WEBHOOK_SECRET`) verifies `X-Hub-Signature-256` HMAC and turns `push` events into `kind:"drift"` jobs on the same queue/workers: each subscription diffs a stored baseline `SchemaDef` against the updated data source and emits `drift_report.json`, `pr_body.md`, consumer `.patch` files, and executable contract artifacts (`contract.schema.json` + `test_contract.py` via `datapi/contractcheck.py`); `last_sha` dedupes retries, `update_baseline` is opt-in; watches are manageable via `GET`/`PUT`/`DELETE /v1/admin/subscriptions` (merge-updates preserve `last_sha`; client-supplied `last_sha` is ignored). Subscriptions with `auto_pr` + `consumer_repo` (+ optional `pr_base`) open consumer PRs when `--github-app-id`/`--github-app-key` (or `DATAPI_GITHUB_APP_*`) are set: `datapi/githubapp.py` mints an App JWT (RS256 via `openssl`), exchanges it for a cached installation token, applies patches to a scratch copy of `consumer_dir` (mirror never mutated), commits via the Contents API, and records the outcome in `drift_report.json`. `--retain-days` + `--gc-interval-hours` sweep expired job artifacts (mtime-based, live jobs exempt) and `POST /v1/admin/gc` sweeps on demand. `/v1/admin/*` and `/v1/hooks/*` requests (including auth failures) are appended to `<jobs-dir>/audit.log`; `GET /v1/admin/audit?tail=N` returns recent entries. SIGINT/SIGTERM trigger graceful shutdown: `--shutdown-grace` seconds for in-flight jobs, then workers are cancelled/killed and marked failed so the durable store stays consistent. `--tls-cert`/`--tls-key` serve HTTPS via stdlib `ssl`. Drift jobs feed the contract intelligence registry (`<jobs-dir>/registry.db`, `datapi/registry.py`): each observed schema is stored as a digest-deduplicated version and each run appends an outcome event (breaking-change counts by type, patch count, PR result); `GET /v1/admin/intel/{stats,contracts,events}` and `GET /v1/admin/intel/contracts/{name}/{versions,events}` expose the accumulated history. Drift jobs also build a semantic dependency graph (`datapi/graph.py`, same `registry.db`): consumer sources are scanned for references to drifted fields, recording `consumer_file → field` and `consumer_repo → contract` edges; `GET /v1/admin/intel/graph` and `GET /v1/admin/intel/graph/impact?contract=&field=` answer "which consumer files break if this field changes". `datapi/intelligence.py` adds compatibility scoring over the accumulated data — per-contract stability (drift frequency, breaking rate, PR remediation, dependency edges), per-field risk (break counts joined with dependents), and recurring change-type patterns via `GET /v1/admin/intel/compatibility`. Subscription upserts carrying `consumer_dir` + `baseline` also trigger a proactive baseline scan (`extract_baseline_dependencies`) so dependency edges exist before the first drift event. Drift jobs also emit `remediation_handoff.json` (`datapi/handoff.py`) — a normalized SelfHeal-boundary spec (per-change detail, consumer blast radius, patch/PR outcomes, recommended actions, explicit owns/delegates boundary). Without `--tenants` the scaffold stays unauthenticated. |
| `deploy` | ✅ | Deployment bundles: Cloud Run (`main.tf`), AWS App Runner (`aws_apprunner.tf`, Secrets Manager), Fly.io (`fly.toml`). |
| `--version` | ✅ | Prints `datapi/__init__.py` version. |

## Generated application surface

| Capability | Status | Notes |
|---|---|---|
| OpenAPI 3.1 spec (`openapi.json`) | ✅ | Written to project root. |
| CRUD routes | ✅ | list/get/create(PUT+PATCH)/delete per resource; FK subresource reads `GET /{parents}/{id}/{children}`. |
| Pagination | ✅ | Offset + cursor (`next_cursor`, `has_more`). |
| Filtering / sorting | ✅ | Column filters, `sort`/`order`. |
| Auth | ✅ | `--auth api-key` (bare `--auth` backward compatible); `API_KEY` env, fail-closed, 401 tests generated. |
| Storage backends | ✅ | `memory` (dict, byte-identical output) · `sqlite` (durable, `DATABASE_PATH`, atomic int-PK allocation, seed-once marker, Decimal/bool coercion) · `postgres` (durable, `DATABASE_URL`, vendored stdlib `pgwire` client, same store semantics). |
| Idempotency | ✅ | `Idempotency-Key` header on POST, TTL cache. |
| Error contract | ✅ | Uniform RFC-style error handler (`HTTPException` + `RequestValidationError` handlers). |
| API docs UIs | ✅ | Scalar reference at `/scalar`, Swagger + ReDoc. |
| Health check | ✅ | `GET /healthz`. |
| Tests | ✅ | Generated `pytest` suite (CRUD, auth, health, sqlite + postgres persistence). |
| TypeScript SDK | ✅ | `sdk/client.ts`, zero-dep fetch client, backoff retries. |
| Python SDK | ✅ | `sdk/client.py`, zero-dep, backoff retries. |
| Dockerfile | ✅ | python:3.12-slim, non-root `appuser`, writable `/data` for sqlite. |
| Terraform | ✅ | GCP Cloud Run; multi-target bundles via `deploy`. |
| Analytics | ✅ | `datapi[analytics]`: DuckDB OLAP + Parquet ingest, stdlib SQLite window-function fallback. |

## Engine internals

| Capability | Status | Notes |
|---|---|---|
| Inference | ✅ | CSV/JSON files, directories (`infer_from_directory`), FK inference between tables. |
| Planner | ✅ | `create_api_plan`: intent parsing, auth/backend selection, plan summary. |
| Deterministic codegen | ✅ | ADR-0001; no LLM in the generation path; memory-mode output byte-stable. |
| Patcher | ✅ | `ast.parse()` validation before writing patched source (security invariant). |

## Not built (planned)

| Capability | Status | Notes |
|---|---|---|
| Live DB introspection | 🟢 | `sqlite://` URIs and `.db` files introspect all tables with declared PKs/FKs/NOT NULL and real row counts (`introspect_sqlite`). `postgresql://`/`postgres://` URIs do the same over a stdlib wire-protocol client (`introspect_postgres`, `datapi/pgwire.py`) covering all user schemas, catalog PKs/FKs/NOT NULL, and typed sampling. `mysql://`/`mariadb://` URIs introspect the connected schema via `introspect_mysql` + `datapi/mysqlwire.py` (TCP and Unix sockets, `mysql_native_password`/`caching_sha2_password`). |
| Hosted drift-webhook GitHub App | 🟡 | `serve` ships the receiver (`/v1/hooks/github`), drift jobs, subscription admin CRUD, and auto-PR creation via `datapi/githubapp.py`; remaining: App registration UX and managed hosting. |
| In-browser runtime (Pyodide WASM) | ✅ | Studio simulator can execute requests in real CPython under Pyodide WebAssembly (`datapi/studio/wasm_runtime.py`, stdlib-only): `configure`/`handle_request` bridge, full CRUD + cursor/offset pagination + `q` filter + RFC 7807 errors + analytics summary, JS-mock fallback on CDN failure. Semantic runtime, not the generated FastAPI verbatim. |
| Scoped API keys (`API_KEYS` JSON map, read/write scopes) | ✅ | `API_KEY` legacy var grants both scopes; unknown key → 401, missing scope → 403. |
| Contract testing vs OpenAPI | ✅ | Generated `tests/test_contract.py` asserts spec-declared routes, response envelopes, RFC-7807 problem+json errors, and hostile inputs. |
| OpenAPI-import mode | ✅ | `datapi generate --openapi spec.{json,yaml}` derives resources from path items + `components/schemas` `$ref`s (`datapi/openapi_import.py`), maps types/formats/enums/required, prefers write-operation schemas, carries PK fields across read/write splits, infers FKs; feeds the standard generation pipeline. YAML needs optional PyYAML; custom non-CRUD operations are not reproduced. |
| Plugin system | ✅ | `datapi generate --plugin PATH.py|module` (repeatable) plus auto-discovery via the `datapi.plugins` entry-point group (`datapi/plugins.py`). Plugins expose `plan_hook(plan)` and `generate_hook(plan, output_dir)`; entry-point failures warn+skip, explicit failures are fatal. |
| Hosted multi-tenant platform | 🟡 | Design doc + `serve` scaffold; tenant auth, job isolation, bounded queue, durable job store, and scaffold-grade metering/entitlements (`jobs_per_day` quota, `concurrent` override, `/v1/usage`) shipped. |
