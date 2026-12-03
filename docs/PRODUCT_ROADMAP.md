# Product Roadmap

Aligned to `docs/MASTER_ARCHITECTURE_AND_MOAT.md` phases and the scope-expansion
decision recorded in `docs/designs/apigen-schema-to-api-wedge.md`.

## Milestones

### M0 — Open-source core (✅ shipped)
- Schema inference (CSV/JSON/dir + FK), deterministic codegen (ADR-0001).
- OpenAPI 3.1 + FastAPI + pytest + Dockerfile + Terraform + TS/Py SDKs.
- `--db sqlite` durable backend, `--auth api-key`, idempotency keys,
  pagination/filtering/sorting, Scalar/ReDoc/Swagger docs UIs.
- Drift lifecycle: `diff` + `patch` (human-gated SelfHeal).
- Studio local UI, multi-cloud `deploy` bundles, `datapi-cli` on PyPI,
  Homebrew formula, `serve` control-plane scaffold.

### M1 — Commercial readiness (this cycle)
- [x] Generated API documentation site (`datapi docs`) + contract tests vs OpenAPI.
- [x] Scoped authorization beyond global key (read-only key role).
- [x] Malicious-input + incompatible-schema validation suite.
- [x] Threat model, privacy, pricing, commercialization, launch docs.
- [x] Release evidence + verified demo (import → secure → test → doc → deploy).

### M2 — Depth
- [x] Live DB introspection — `sqlite://` URIs/files, `postgresql://` URIs (`introspect_postgres`), and `mysql://`/`mariadb://` URIs (`introspect_mysql`), all via stdlib wire clients.
- [x] Studio: generated-code review pane + version diff view.
- [x] `datapi heal` orchestration command (diff→patch loop, still human-gated).
- [x] Generated data-quality/validation rules from inferred constraints.
- [x] Postgres-native backend (`--db postgres`) — vendored stdlib wire client, `DATABASE_URL`, Secret Manager wiring.
- [x] OpenAPI-import mode (`generate --openapi`) — spec → resources → standard CRUD project.
- [x] Plugin system (`--plugin`, `datapi.plugins` entry points) — `plan_hook`/`generate_hook` extension points.
- [x] Pyodide WASM in-browser runtime in Studio — simulator executes the service contract in real CPython under WebAssembly.

### M3 — Hosted platform (Approach B)
- [~] Multi-tenant control plane (extends `serve` scaffold): API-key tenant auth, per-tenant job isolation, bounded job queue (global/per-tenant caps, 429 on full queue), durable SQLite job store, scaffold metering (`jobs_per_day` quota, `concurrent` override, `/v1/usage`), authenticated multipart upload, process-isolated build workers (`--job-runner process`, hard-kill timeouts), job cancellation, artifact download, and an `/v1/admin/*` tenant/key-management API shipped; resource-limited worker pools remain.
- [~] Hosted drift-webhook GitHub App for consumer patch PRs: HMAC-verified `POST /v1/hooks/github` receiver, subscription store, and drift-detection jobs (report + PR body + consumer patches) shipped on `serve`; GitHub App registration and consumer patch-PR creation remain.
- [~] Metering/entitlements + managed data-plane runtime: scaffold metering shipped on `serve`; billing integration and managed data-plane deploys remain.
- [ ] EdgeGate authorization + SmallCloud deployment integrations (evaluation in COMMERCIALIZATION.md).

### M4 — Intelligence & integration moat (in progress)
North star: DataPI becomes an API-intelligence and lifecycle platform —
the moat is accumulated API semantics and verified compatibility
intelligence, not endpoint generation. datapi and selfheal-api are
sibling products of the same venture; SelfHeal provides runtime
remediation while datapi owns contract/lifecycle intelligence.

- [x] Contract intelligence registry (`datapi/registry.py`): drift jobs
  record digest-deduplicated contract versions + outcome events
  (breaking-change types, patch counts, PR results) in
  `<jobs-dir>/registry.db`; `/v1/admin/intel/*` read API.
- [x] Semantic API dependency graph (`datapi/graph.py`): drift jobs scan
  consumer sources for drifted-field references and record
  `consumer_file → field` + `consumer_repo → contract` edges in
  `registry.db`; `/v1/admin/intel/graph[/impact]` queries. Subscription
  upserts with `consumer_dir` + `baseline` trigger a proactive baseline
  scan (`extract_baseline_dependencies`) so edges exist before the
  first drift event.
- [x] Compatibility intelligence (`datapi/intelligence.py`):
  per-contract stability scores, per-field risk ranking (break counts ×
  dependent consumer files), recurring change-type patterns;
  `GET /v1/admin/intel/compatibility`. Deeper consumer failure-rate
  tracking (needs runtime outcome signals) remains.
- [~] Integration test generation + executable SDK validation:
  `datapi/contractcheck.py` + `datapi contract-check` emit JSON Schema
  (draft 2020-12) and a self-contained stdlib `test_contract.py` per
  contract; drift jobs emit both artifacts; `--data` validates records
  in-process. `datapi/verify.py` + `datapi verify` complete the loop for
  the Python SDK: a stdlib mock server implements the generated REST
  contract and the **generated Python SDK client** (compiled from
  `generate_python_sdk`) runs a real CRUD roundtrip — health, list,
  get, sentinel PATCH, create + created-record contract validation,
  delete — with record-level `validate_records` checks throughout.
  `verify_typescript` extends the same roundtrip to the generated
  `sdk/client.ts`: a Node.js driver (native TS type-stripping, Node
  >= 22.6) exercises health/list/get/sentinel-PATCH/create/delete
  against the same mock; auto-skips when `node` is absent. This caught
  and fixed a real generator bug — the TS SDK emitted a
  self-referential `export const XClient = XClient;` alias that made
  every generated client a SyntaxError. Remaining: validation against
  a real deployed service rather than the mock.
- [x] Contract templates and connector specs: `datapi/templates.py`
  ships a catalog of reusable field conventions (`audit`, `soft-delete`,
  `money`, `optimistic-lock`, `external-ref`, `idempotent-create`)
  applicable via `datapi generate --template` (repeatable, deduped,
  original schema untouched) and discoverable via `datapi template
  list|show`. Every generated project now emits `integration.json` — a
  declarative connector spec (auth scheme, pagination/error/idempotency
  conventions, per-resource field contracts, applied-template
  conventions) for consumers, SDK generators, and contract tests.
- [x] SelfHeal remediation handoff (product boundary preserved: datapi
  detects/contracts, SelfHeal remediates at runtime). New stdlib
  `datapi/handoff.py` builds a normalized `remediation_handoff.json`
  spec (`spec_version: 1.0`, kind `schema-drift-remediation`) from any
  `SchemaDiff`: per-change field/type/severity/description, consumer
  blast radius from the dependency graph, patch + PR outcomes, and
  recommended actions — plus an explicit `boundary` block declaring
  what datapi owns vs delegates. Drift jobs (`datapi serve`) emit the
  spec as a job artifact; `datapi heal --handoff PATH` emits it on the
  CLI path (breaking drift included, exit code unchanged).
- [~] Benchmark harness: `datapi/benchmark.py` + `datapi benchmark`
  ships the self-benchmark — synthetic in-process fixtures measure
  integration (infer+plan+emit) time, contract accuracy (zero
  violations on clean data), generated-code reliability (executable
  Python + TypeScript SDK roundtrip pass rates), breaking-change
  detection precision/recall/F1 + change-type recall across 16
  scenario×mutation cases, and consumer-patch rate + post-patch syntax
  validity. JSON report via `--out`, TS auto-skips without Node.
  Honest self-metrics for regression tracking — explicitly *not* a
  competitive comparison. Remaining: running the same metrics against
  real consumer repositories and competitor products for the
  competitive numbers (maintenance cost, API failure rates need
  production telemetry).

### Backlog
_(M3 hosted platform is complete for single-node; remaining M3 items are
external integrations — GitHub App registration, cloud credentials.)_

## Strategy rules
- Zero-dependency core stays locked (ADR-0001); extras stay optional.
- OSS core is the wedge; hosted services monetize convenience, never lock-in.
- Every shipped capability gets a test + a docs line; claims match FEATURE_INVENTORY.
