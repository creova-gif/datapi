# Release Evidence

Program: CREOVA master execution directive — "Datapi: datasets to production
API services." Baseline `main` @ `b8f1bbc` → final `443e51a` (+ docs PR).

## What shipped (merged PRs)

| PR | Content | State |
|---|---|---|
| #23 | Docs port + scope-expansion ADR | merged |
| #24 | `--db sqlite` durable backend (store, atomic PK, decimal kind, once-only seed) | merged |
| #25 | `--auth api-key` + FK subresource routes | merged |
| #26 | PyPI/Homebrew distribution groundwork (`datapi-cli` name) | merged |
| #27 | Drift-lifecycle README positioning | merged |
| #28 | Approach B design + `datapi serve` control-plane scaffold | merged |
| #29 | PRODUCT_SPEC, COMPETITIVE_ANALYSIS, DESIGN_SYSTEM, UX_AUDIT, FEATURE_INVENTORY, PRODUCT_ROADMAP | merged |
| #32 | Generated `tests/test_contract.py` (OpenAPI-conformance + hostile-input) | merged |
| #33 | Generated `docs/api-reference.html` branded static reference | merged |
| #34 | `datapi heal` SelfHeal (human-gated drift repair + CI gate) | merged |
| #35 | Scoped API-key authorization (read/write scopes, `API_KEYS` JSON) | merged |
| #36 | This doc-set: ARCHITECTURE, THREAT_MODEL, DATA_PRIVACY, AI_EVALUATION, TEST_REPORT, PERFORMANCE_REPORT, DEPLOYMENT, OPERATIONS_RUNBOOK, COMMERCIALIZATION, PRICING_STRATEGY, LAUNCH_CHECKLIST, KNOWN_LIMITATIONS, RELEASE_EVIDENCE + `examples/demo.sh` | pending |

## Features implemented this program

- **Dataset imports**: CSV/JSON/SQLite/Parquet(duckdb) inference — already
  shipped, hardened by #24 review fixes.
- **Schema inspection**: `datapi inspect` (pre-existing, verified).
- **Schema evolution**: `datapi diff` + `datapi patch` (pre-existing,
  re-verified) + **`datapi heal`** (#34): report + staged patches + CI gate.
- **Relationship management**: FK detection + subresource routes (#25).
- **Endpoint generation**: CRUD + pagination + sort + search + idempotency +
  RFC 7807 + analytics (#25 context, #35 auth).
- **Authorization policies**: **scoped API keys** (#35) — `API_KEYS` JSON,
  read/write scopes, 401/403/503 semantics, constant-time compare.
- **Contract testing**: emitted `tests/test_contract.py` (#32) — spec
  conformance, hostile inputs, auth contract, gated on `allow_create`.
- **Documentation generation**: emitted `docs/api-reference.html` (#33).
- **SDK distribution**: Python + TS SDKs generated per project; PyPI
  distribution for the CLI itself (#26).
- **Deployment workflows**: Cloud Run/AWS App Runner/Fly bundles + release
  pipeline (#26, DEPLOYMENT.md).
- **Developer workspace**: `datapi studio` single-file browser workspace +
  `datapi serve` hosted-platform scaffold (#28).

## Defects resolved during review

- SQLite store: JSON-prefix ambiguity, seed resurrection, invalid-PK 500s,
  lexical Decimal sort, blank CSV cells, int-PK create race, N+1 queries.
- serve: path traversal, CSRF-via-form, non-loopback exposure, mock cap.
- Contract tests: `allow_create` gating, universally-invalid body, report
  written on healthy path (stale-drift-report hazard).
- Scoped auth: legacy `API_KEY` silently ignored when `API_KEYS` set —
  fixed by merging both sources.
- PyPI collision: `datapi`/`apigen` taken → distributed as `datapi-cli`.

## Verification executed (not claimed — run)

- Repo gates: `ruff --select E9,F` clean · `compileall` clean ·
  `unittest discover` = **124 tests OK**.
- Generated project: `pytest tests/` = **15–16 tests OK** across
  memory/sqlite × auth on/off combos (4 combos E2E-verified during #32).
- Scoped auth live-verified: reader→GET 200/POST 403 · writer→201 · bogus→401
  · legacy API_KEY→200/201.
- `heal` live-verified: healthy→exit 0 · breaking→exit 2 + report JSON ·
  dry-run/apply consumer patching.
- Performance: 10k-row generate 0.28 s; generated service ~1.1–2.0 ms/op
  in-process (PERFORMANCE_REPORT.md).
- Demo: `examples/demo.sh` executed end-to-end — all 7 steps produce real
  artifacts in `/tmp/datapi-demo.*`.

## Deployment status

- Compiler: PyPI `datapi-cli` workflow + Homebrew formula shipped; **manual
  step pending**: Trusted Publisher registration + v0.2.0 tag.
- Generated services: Dockerfile + Terraform verified; no hosted deployment
  exists (Approach B is scaffold-stage).

## Commercial readiness

- Open-core docs complete: COMMERCIALIZATION (MIT core, hosted layer
  proposed), PRICING_STRATEGY (proposal-stage, explicitly not validated).
- **No billing/accounts/hosted service exist** — LAUNCH_CHECKLIST.md marks
  hosted gates unmet; v0.2.0 OSS is the launchable unit.

## Outstanding dependencies

1. Trusted Publisher registration (PyPI) — manual, documented.
2. First external release tag + Homebrew version bump.
3. Hosted platform (Approach B): auth, tenancy, metering — unbuilt.
4. Optional: coverage tooling, Playwright suite for Studio, a11y audit run.
5. SmallCloud/EdgeGate: formally evaluated in
   `docs/INTEGRATION_EVALUATION.md` — **deferred** (unverified deploy target;
   would break zero-dep portability). Scoped API keys + existing bundles
   cover current needs.

## Recommended next release decision

Tag `v0.2.0` as the public OSS launch **after** registering the PyPI Trusted
Publisher and bumping the Homebrew formula version. Hold hosted-service
announcements until the LAUNCH_CHECKLIST hosted gates are met.
