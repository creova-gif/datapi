# Launch Checklist

Release gates for `datapi-cli` v0.2.0 (the current OSS release candidate).
Hosted-service gates are listed separately and are NOT yet met.

## OSS release gates — status

| Gate | Status | Evidence |
|---|---|---|
| Core workflows implemented + tested | ✅ | generate/inspect/diff/patch/heal/studio/serve/deploy all shipped & tested |
| Test suite green | ✅ | 124 repo tests, 15 generated-project tests — TEST_REPORT.md |
| Generated contract tests | ✅ | emitted `tests/test_contract.py`, verified all 4 auth×db combos |
| No unresolved critical security defects | ✅ | THREAT_MODEL.md; scoped auth verified; fail-closed defaults |
| Claims match functionality | ✅ | README/docs audited; "self-heal" = human-gated loop only |
| Deterministic codegen | ✅ | byte-identical memory-mode check (PR #24), AST-gated emissions |
| Zero-dep core preserved | ✅ | `dependencies = []`; duckdb optional-extra only |
| Distribution works | 🟡 | PyPI workflow shipped + sdist verified; **manual**: register Trusted Publisher + tag v0.2.0 (docs/RELEASING.md) |
| Homebrew formula | 🟡 | `homebrew/datapi.rb` shipped; needs @VERSION@ substitution at release |
| Docs complete | ✅ | this doc-set + generated api-reference.html |
| Rollback verified | ✅ | stateless compiler; container redeploy; PyPI immutable versions |
| Accessibility evaluated | ✅ | axe-core 4.10 (jsdom): Studio + generated api-reference both **0 violations** after fixes; browser pass noted as nice-to-have |
| Data export/offboarding | ✅ | everything is local files; delete dir = offboarded (DATA_PRIVACY.md) |
| Remaining limitations documented | ✅ | KNOWN_LIMITATIONS.md |

## Verdict for v0.2.0 OSS launch

**Ready pending three manual steps:** Trusted Publisher registration, `v0.2.0`
tag push, Homebrew formula version bump. No code blockers.

## Hosted-service gates — NOT MET (do not label production-ready)

- ❌ Multi-tenant control plane (serve is a local scaffold)
- ❌ Billing/entitlements/metering (PRICING_STRATEGY is proposal-stage)
- ❌ Registration/auth/account-recovery UX
- ❌ Tenant isolation + cross-tenant tests
- ❌ Onboarding funnel measurement
- ❌ Status page / incident comms
- ❌ Terms/privacy for legal review
- ❌ SOC 2 or any certification (none claimed, none held)

The hosted layer must not be marketed as available until every item above is
✅ with evidence.
