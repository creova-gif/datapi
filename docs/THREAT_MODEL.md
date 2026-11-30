# Threat Model

Scope: the `datapi` compiler CLI, the generated FastAPI services, the
`datapi serve` control-plane scaffold, and generated deployment artifacts
(Dockerfile, Terraform, SDKs). Methodology: STRIDE over trust boundaries.

## Assets

| Asset | Sensitivity |
|---|---|
| Source datasets (CSV/JSON/SQLite/Parquet) | Often proprietary; may contain PII |
| Generated API_KEY / API_KEYS credentials | High — controls all access |
| Consumer code patched by `datapi patch` | Integrity-critical |
| Generated Terraform secrets wiring | High — misconfig leaks keys |
| OpenAPI contracts | Integrity (spoofed contract → client breakage) |

## Trust boundaries

1. **CLI ↔ filesystem** — dataset files, output dirs, consumer code trees.
2. **Generated service ↔ API clients** — HTTP surface: CRUD, analytics, docs.
3. **Generated service ↔ environment** — `API_KEYS`, `CORS_ALLOW_ORIGINS`,
   `DATABASE_PATH` configuration.
4. **`datapi serve` ↔ local callers** — job submission + artifact download.
5. **CI/CD ↔ PyPI/Homebrew** — release supply chain.

## STRIDE analysis & mitigations

### T1 — Tampering: hostile dataset input
- **Threat:** crafted CSV/JSON designed to inject code, break inference, or
  poison generated identifiers.
- **Mitigations:** inference never `eval`s data; generated field names are
  Pydantic-typed; all storage values parameterized; SQL identifiers validated
  against schema allowlist + `^[A-Za-z_][A-Za-z0-9_]*$`; generated contract
  suite includes hostile path/query/body tests (SQLi strings, `../`, NUL
  bytes, 8KB params) asserting no 5xx.
- **Residual:** pathological field names may still produce awkward (but safe)
  generated code; see KNOWN_LIMITATIONS.md.

### T2 — Spoofing: forged API keys
- **Threat:** brute-force or timing-side-channel key guessing.
- **Mitigations:** `hmac.compare_digest` constant-time comparison on every
  candidate; no partial-match early exit; keys sourced only from env config —
  never logged, never in generated source, never in Terraform defaults.
- **Residual:** no rate limiting in generated code — deploy behind a gateway
  or proxy that rate-limits (documented in DEPLOYMENT.md).

### T3 — Elevation: scope escalation
- **Threat:** read-only key used for writes; key confusion during migration.
- **Mitigations:** scope check *after* authentication, per-endpoint
  `require_scope("read"|"write")`; 403 for authenticated-but-insufficient;
  `API_KEY` merges (not replaces) during `API_KEYS` migration so existing
  consumers aren't stranded into retry-storms.

### T4 — DoS: resource exhaustion
- **Threat:** giant `limit`, deep offset scans, oversized bodies.
- **Mitigations:** `limit` bounds enforced → 422 via RFC 7807; cursor
  pagination prevents offset scans; `datapi serve` caps mock rows at 1000;
  SQLite backend bounds query results.
- **Residual:** no request-body size cap or global rate limit in generated
  services — infrastructure-level control expected (Cloud Run max-request,
  API gateway).

### T5 — Tampering: consumer-code patching
- **Threat:** `patch`/`heal` writes corrupted or malicious code to consumer
  trees.
- **Mitigations:** `ast.parse()` validation before every write (invalid output
  → `ValueError`, file untouched); dry-run by default; `--apply` explicit;
  skip-list for `.git`, `node_modules`, `venv`, etc.; human gate per brand
  policy — SelfHeal *stages*, humans merge.

### T6 — CSRF/abuse: `datapi serve` control plane
- **Threat:** browser-based CSRF against the local job API; path traversal
  via job parameters.
- **Mitigations:** `Content-Type: application/json` required (blocks form
  posts); loopback-Origin enforcement; loopback default bind with warning on
  non-loopback host; resolved-absolute output paths; no arbitrary file reads —
  artifacts only under the job's generated dir.

### T7 — Info disclosure: secrets & errors
- **Mitigations:** RFC 7807 errors expose type/title/status/instance — no
  stack traces, no internals; Terraform `variable "api_key"` is `sensitive =
  true` with no default; secrets wire to GCP Secret Manager / AWS Secrets
  Manager; generated Dockerfile runs as non-root UID 10001; CORS never mixes
  `*` with `allow_credentials=True`.

### T8 — Supply chain
- **Mitigations:** zero runtime dependencies in the compiler core (stdlib
  only); generated projects pin `python:3.12-slim` and non-root execution;
  release workflow uses PyPI Trusted Publisher (OIDC, no stored token);
  GitHub Actions pinned to verified SHAs; `datapi[analytics]` is the only
  optional dep (duckdb).

## Out of scope

- Cross-tenant isolation (generated services are single-tenant by design;
  `serve` is a local scaffold, not multi-tenant production).
- mTLS/OIDC/federation on generated APIs — scoped API keys are the shipped
  policy; richer auth is roadmap (PRODUCT_ROADMAP.md).
- SOC 2 / ISO 27001 / GDPR certification claims — none are made anywhere in
  the repository or docs.
