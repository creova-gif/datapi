# Competitive Analysis

Sources: public docs/pricing pages reviewed 2026-11-30, the wedge plan
(`docs/designs/apigen-schema-to-api-wedge.md`), and vendor comparisons
(StackBriefly 2026-09, FaucetDB 2026-10). Not hands-on benchmarked.

## Direct competitors (data/database → API)

| Product | Model | Input | Output | Access control | Price model | Key weakness vs datapi |
|---|---|---|---|---|---|---|
| **PostgREST** | Runtime proxy | Live PostgreSQL (roles/RLS) | REST from live schema | DB roles + RLS + JWT | MIT, self-host only | Requires a managed Postgres + SQL/RLS expertise; no codegen ownership, no SDK, no IaC |
| **Hasura (v2 / DDN)** | Runtime engine + cloud | Postgres, SQL Server, BigQuery, Mongo, Oracle… | GraphQL (+ RESTified endpoints) | Metadata RBAC | Apache-2.0 core; DDN per-active-model cloud pricing | Vendor platform runtime in the request path; heavy metadata model; no owned source tree |
| **DreamFactory** | Self-hosted server | SQL/NoSQL connectors (paid tiers for Oracle/Snowflake/DB2) | REST + OpenAPI | RBAC per table/verb in API layer | Apache-2.0 core + annual subscription | Server to operate; enterprise connector paywall; no generated code to own |
| **Directus** | Data platform + admin UI | SQL databases | REST + GraphQL | Config-based | BSL-style license tiers | Couples API to its admin product; BSL license; runtime dependency |
| **Xano** | Managed backend SaaS | Hosted DB + visual logic | Managed APIs | In-platform | Subscription | Zero code ownership; lock-in by design |

## Indirect / file-source competitors

| Product | Model | Notes |
|---|---|---|
| **Datasette** (+csvs-to-sqlite) | Runtime explorer on SQLite | Python, read-focused; no UPDATE/INSERT traffic, no typed codegen, no IaC, no drift tooling. |
| **csvapi** (etalab) | CSV→SQLite JSON API | **Archived** upstream; preview-grade, no auth model, no codegen. |
| **pREST** | Go instant-API | Postgres/MySQL only; config-based access rules; no owned source. |
| **Manual FastAPI boilerplate** | Hand-written | 2–4 days per dataset per the wedge plan's field observation; drifts immediately after handoff. |

## The wedge (why datapi is different)

Every incumbent is a **runtime you must keep operating** (proxy, engine, or
SaaS). Datapi is a **compiler**: it emits standard FastAPI + OpenAPI + Terraform
that the customer owns outright and can delete datapi from entirely. The second
differentiator is the **drift lifecycle**: `diff` detects breaking schema change
and `patch` rewrites downstream consumers with human-gated, AST-verified edits —
no competitor owns the post-generation lifecycle.

| Axis | Incumbents | datapi |
|---|---|---|
| What you run in prod | Their runtime | Your generated FastAPI service |
| Input | Live DB connection | Files, directories, (planned) DB URIs |
| Output ownership | Config/metadata | Inspectable, diffable source + IaC |
| Schema drift | Manual / undocumented | `diff` + `patch` consumer updates |
| Lock-in | High | Zero (stdlib + FastAPI out) |
| Time-to-first-API | Hours–days | < 1 s generation, minutes to deploy |

## Unmet needs this exploits

1. **Forward-deployed onboarding**: messy CSV/JSON dumps → working secured API in
   minutes, without provisioning a database.
2. **Code ownership mandates**: regulated/consulting buyers must own and audit
   the serving code — proxies fail procurement.
3. **Drift fear**: schema changes break consumers silently; datapi is the only
   tool that ships the detection *and* the repair.
4. **Zero-dep posture**: no runtime deps in the generator keeps it installable in
   air-gapped/locked-down environments.

## Risks to the wedge

- Hasura DDN's free tier is enough for prototypes; must win on ownership + drift,
  not price.
- PostgREST is free and "good enough" for Postgres shops — datapi must win where
  input is files/messy exports, not clean Postgres.
- A hosted SaaS offering (Approach B) re-introduces the runtime-lock-in trade;
  keep the OSS core's ownership story primary.
