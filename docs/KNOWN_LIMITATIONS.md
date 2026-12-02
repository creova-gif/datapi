# Known Limitations

Honest boundaries of what Datapi does today. Items marked (roadmap) are in
PRODUCT_ROADMAP.md.

## Compiler

- **Field-name edge cases:** datasets with headers that collide with Python
  keywords or contain heavy punctuation produce sanitized-but-awkward field
  names; inference won't fail, but generated ergonomics suffer.
- **Flat-tabular bias:** deeply nested JSON is normalized conservatively;
  nested objects become JSON-typed columns rather than separate resources.
- **FK detection is heuristic:** relationships are inferred from naming
  patterns (`*_id`) and value overlap — false positives/negatives are
  possible; `--name` overrides help.
- **Deterministic, not clever:** no statistical type refinement; a "mostly
  int with a stray string" column becomes str.
- **Live DB introspection covers SQLite + PostgreSQL + MySQL/MariaDB:**
  `postgresql://` URIs connect via a stdlib wire client (trust/cleartext/
  MD5/SCRAM-SHA-256, TLS optional) and `mysql://`/`mariadb://` URIs via a
  second stdlib wire client (TCP/Unix socket, `mysql_native_password` and
  `caching_sha2_password` fast path). Both read `information_schema`
  catalogs — they assume a standard catalog layout, sample ≤1000
  rows/table, and do not support prepared-statement parameters,
  multi-host URIs, or caching_sha2_password full RSA exchange.
- **OpenAPI import covers CRUD resources only:** `generate --openapi`
  derives one resource per path item and emits the standard Datapi CRUD
  surface — custom operations, webhooks, auth schemes, and non-JSON media
  types in the source spec are not reproduced. Write-operation schemas are
  preferred for fields; the identifier is carried over from read models
  when the write model omits it. YAML specs need optional PyYAML (`.json`
  needs nothing extra).
- **Plugins run with full user privileges:** `--plugin` and
  `datapi.plugins` entry points execute arbitrary Python during
  `generate` — only load plugins you trust. Hooks apply to `generate`
  only (not `inspect`, `docs`, `deploy`).
- **Studio WASM runtime is semantic, not verbatim:** the in-browser
  Pyodide runtime (`wasm_runtime.py`) re-implements the generated REST
  contract in stdlib Python — FastAPI/Pydantic cannot execute under
  Pyodide. It covers the single-resource CRUD surface Studio models
  (no auth scopes, idempotency keys, or multi-resource plans), requires
  network access to the jsDelivr Pyodide CDN on first use, and falls
  back to the JS mock if the CDN is unreachable.

## Generated services

- **No rate limiting / request-size caps** — deploy behind a gateway.
- **No OIDC/JWT/RBAC** — shipped auth is scoped API keys only (roadmap:
  `--auth` schemes beyond api-key).
- **`API_KEYS` is parsed per request** — fine for dozens of keys; a very
  large key map adds linear per-request cost (cache if needed at scale).
- **memory backend is ephemeral and single-process** — no multi-worker
  sharing; use `--db sqlite` for durability.
- **sqlite backend on Cloud Run is ephemeral** (container fs); fine for
  stateful hosts/PVs, wrong for serverless state.
- **postgres backend opens a fresh connection per operation** (no pool)
  via the vendored stdlib wire client — fine for low/moderate traffic;
  put PgBouncer or a pooling proxy in front for high concurrency. It
  speaks cleartext or `sslmode=require` only (no client-cert auth), and
  `DATABASE_URL` must be set or the app refuses to start.
- **Single-tenant** — no row-level tenancy in generated code.
- **Seed data embeds up to ~5 real dataset rows** in generated source — treat
  output as containing sample data before publishing it.

## SelfHeal / patching

- **`datapi patch` rewrites identifiers by name** — it patches field-name
  occurrences in consumer .ts/.py, not semantic refactors; complex renames
  need human review (which is the designed gate anyway).
- **`heal` exit 2 blocks CI** — intended behavior, but means the command
  always "fails" pipelines when drift is breaking; pair with `--report`.

## Studio & serve

- **Studio is a single-file static preview** — it mirrors generation in the
  browser for exploration; it's not the full compiler (no DuckDB, no FS).
- **`datapi serve` is a scaffold** — single-process control plane; queued
  jobs persist in `jobs.db` but a job interrupted mid-run stays `running`,
  and workers are one OS process per job (no cgroups/CPU-RAM limits, no
  worker pools — spawn overhead per job). Default `--job-runner process`
  gives hard-kill timeouts; `thread` mode is cooperative only (a hung
  `generate_project` cannot be killed). `POST /v1/jobs/{id}/cancel`
  kills process-mode workers immediately but is cooperative in thread
  mode, and the cancel flag is in-memory only (a restarted control plane
  forgets pending cancellations). `--tenants` adds API-key auth,
  per-tenant isolation, and scaffold metering (per-UTC-day `jobs_per_day`
  quota — the check-then-record is not atomic under concurrent submits —
  a `concurrent` plan override, and `/v1/usage`). Multipart uploads are
  buffered fully in memory (bounded by `--max-upload-mb`), staged on local
  disk under `_uploads/` (no object storage, no content sniffing/AV
  scanning), and retained after the job. `--admin-key` is a single shared
  bearer token(s) — comma-separated keys allow rotation overlap but there
  is no expiry or per-key identity in the audit log — and admin mutations
  rewrite the tenants JSON file in place — concurrent external edits can
  be lost. Admin and webhook requests are audit-logged to
  `<jobs-dir>/audit.log` (JSONL; `GET /v1/admin/audit` tails it) but the
  log itself is append-only and unbounded — rotate it externally. Drift watches are manageable via `/v1/admin/subscriptions`
  but baselines and data paths are server-local, drift jobs support
  single-source data only (no multi-table dirs), `last_sha` dedup covers
  retries but not out-of-order pushes. With `auto_pr` + `consumer_repo`
  on a subscription and `--github-app-id`/`--github-app-key` configured,
  drift jobs open consumer PRs via `datapi/githubapp.py` — the App JWT is
  RS256-signed by shelling out to `openssl` (required on PATH), tokens
  are cached per repo, PR creation is best-effort (errors land in
  `drift_report.json`, never fail the job), and each PR commits files
  individually via the Contents API (no atomic multi-file commit). Artifact retention is opt-in
  (`--retain-days`, mtime-based — a clock skew or manual `touch` can
  extend artifact life) and the jobs/metering databases grow unbounded.
  It is not the hosted platform;
  don't expose it beyond localhost without a real auth/mTLS layer —
  `--tls-cert`/`--tls-key` encrypts transport but adds no authn/authz of
  its own.
  Shutdown drains for `--shutdown-grace` seconds then kills workers —
  jobs mid-flight are marked failed, not resumed on restart.

## Commercial layer

- **No billing, accounts, or hosted service exist.** `serve` metering counts
  jobs per tenant per day for quota enforcement; it is not a billing system.
  PRICING and COMMERCIALIZATION docs describe proposals, not functionality.
