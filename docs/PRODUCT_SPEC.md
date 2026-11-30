# Product Spec — Datapi

**Tagline:** Build APIs. Keep them reliable.
**One-liner:** A deterministic schema-to-API compiler that turns datasets into
secure, inspectable FastAPI services with OpenAPI 3.1 contracts, SDKs, IaC, and a
human-gated drift-repair lifecycle.

## Problem

Legacy and partner data lives in CSV dumps, JSON exports, and un-modeled
databases. Turning it into a maintainable API costs days of boilerplate, and the
moment the source schema drifts, downstream consumers break silently. Incumbent
"instant API" tools solve generation but not ownership or drift: they require
their runtime in production and leave consumer repair to the user.

## Product

A zero-dependency Python CLI that compiles datasets into production assets:

- **Generation**: `datapi generate` → OpenAPI 3.1 + FastAPI app + pytest + Dockerfile + Terraform + TS/Python SDKs.
- **Inspection**: `datapi inspect`, Studio UI for interactive schema/API design.
- **Reliability (SelfHeal loop)**: `datapi diff` detects breaking schema drift; `datapi patch` rewrites consumers with AST-verified, human-gated edits. Never autonomous — merges stay human per the brand contract.
- **Deployment**: `datapi deploy` → Cloud Run / App Runner / Fly.io bundles.

## Personas

| Persona | Job to be done | Key flow |
|---|---|---|
| Forward-deployed / solutions engineer | Client data onboarding in minutes | CSV → `generate --auth api-key --db sqlite` → `deploy` |
| Platform/backend engineer | Own auditable API source, no proxy | `generate` → review diff → commit generated tree |
| API consumer maintainer | Survive upstream schema drift | `diff` in CI → `patch` consumer SDK calls |
| Open-source evaluator | Try before buying | `pip install datapi-cli` → `studio` |

## In scope (this spec)

Dataset import (CSV/JSON/dir), schema inspection, evolution (diff/patch), FK
relationships, endpoint generation, API-key auth, generated tests + docs,
SDK distribution, multi-cloud IaC, Studio workspace, local `serve` scaffold,
licensing/pricing/onboarding docs, SelfHeal reliability positioning.

## Out of scope

- Fully autonomous schema healing (brand constraint: human-gated only).
- Multi-tenant hosted control plane (scaffold + design doc only, M3).
- Live DB wire-protocol introspection (planned, Phase 3).
- Real billing/metering infrastructure (strategy docs only, this cycle).

## Success measures

- Time-to-first-API < 5 min for a new user from `pip install`.
- Generated suite passes on representative + malicious + incompatible inputs.
- Zero-dependency core invariant holds (`dependencies = []`).
- Memory-mode generated output byte-identical across releases.
- Every advertised feature verified by a test (see FEATURE_INVENTORY).

## Baseline evidence (Phase A)

- `main` @ `b8f1bbc`: 111 tests green; ruff E9/F clean; compileall clean.
- 6 PRs merged in the scope-expansion cycle (#23–#28).
- Zero runtime dependencies; console scripts `datapi` + `apigen` via `datapi-cli` PyPI dist.
