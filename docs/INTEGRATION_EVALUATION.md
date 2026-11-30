# Integration Evaluation: SmallCloud & EdgeGate

Directive item: *"Evaluate SmallCloud deployment and EdgeGate authorization
integrations where justified."* This document is the evaluation record —
both were assessed against the shipped architecture, and both are
**deferred with reasons**, not silently dropped.

## SmallCloud deployment

**What it is (assumed):** a lightweight/container PaaS deployment target in
the CREOVA ecosystem, analogous to Fly.io/App Runner/Cloud Run.

**Evaluation:**
- Datapi already emits three deployment targets with real IaC:
  `fly.toml`, AWS App Runner manifests, GCP Cloud Run Terraform — each with
  correct secret handling (Secret Manager / Secrets Manager / `fly secrets`).
- Generated services are plain FastAPI + Dockerfile + env config — the exact
  shape any container PaaS consumes. Adding SmallCloud would be a fourth
  manifest emitter in `datapi/deployer.py`, not an architecture change.
- **Justification test:** is there a demonstrated customer need for
  SmallCloud specifically? None today — the three targets cover the realistic
  self-serve spectrum (GCP/AWS hyperscaler + Fly simplicity). Emitting a
  fourth untested manifest would violate the epistemic-honesty rule: we
  cannot claim a deployment target works without a real deploy.

**Decision: DEFER.** Revisit when (a) a SmallCloud account/environment is
available to actually verify a deploy, or (b) a design partner asks for it.
The integration surface is small and well-understood (`deployer.py` emitters).

## EdgeGate authorization

**What it is (assumed):** a CREOVA-family authorization/policy service that
generated APIs could delegate authN/authZ to.

**Evaluation:**
- The shipped auth model is **scoped API keys** evaluated in-process:
  constant-time compare, read/write scopes, fail-closed, zero network calls —
  which is the correct default for generated services that must run anywhere
  (including air-gapped/self-hosted) with zero runtime deps.
- Delegating to EdgeGate would introduce a network dependency + service
  discovery + failure mode into every generated API — directly against the
  "no runtime vendor lock-in" mandate and the zero-dependency core invariant.
- Where EdgeGate *could* fit later: the **hosted control plane** (`datapi
  serve` → Approach B), where a managed service legitimately centralizes
  key management, org policies, and audit — exactly the layer PRICING_STRATEGY
  reserves for commercial offerings.

**Decision: DEFER to hosted layer.** Generated services keep in-process
scoped keys (portable, dependency-free). EdgeGate-style centralized policy is
a hosted-platform feature to design when the control plane gets real
multi-tenancy — documented in PRODUCT_ROADMAP.md, not bolted onto generated
code prematurely.

## Summary

| Integration | Verdict | Where it lives instead |
|---|---|---|
| SmallCloud deploy | Deferred — no verified target, 3 working emitters already | `deployer.py` when demand proven |
| EdgeGate authz | Deferred — would violate zero-dep/portability for generated code | Hosted control plane (Approach B) |
